#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""quickrelay 的共享基础：路径、环境配置、日志、发送状态和 HTTP 小工具。

qr_runtime、qr_auth、qr_diagnostics 都从这里导入，避免运行时与凭据/探针模块
互相 import。这里不放业务逻辑，只放跨模块共享的常量和状态。
"""

import base64
import hashlib
import json
import logging
import logging.handlers
import os
import re
import shutil
import ssl
import sys
import tempfile
import threading
import time
import uuid
import urllib.error
import urllib.request
from urllib.parse import quote, unquote, urlsplit


APP_NAME = 'OmniRelay'
APP_VERSION = '0.0.21'


# --------------------------------------------------------------------------
# paths / env
# --------------------------------------------------------------------------

def _base_dir():
    if getattr(sys, 'frozen', False):
        return os.path.dirname(os.path.abspath(sys.executable))
    return os.path.dirname(os.path.abspath(__file__))


BASE = _base_dir()

# 运行期产物（日志、令牌缓存、会话 id、统计、请求记录……）统一放进 state/，
# 程序目录只保留源码、exe 和用户提供的凭据。老版本散在根目录的同名文件会在
# 第一次访问时自动迁移进来（只做单向迁移，不读旧位置）。
STATE_DIR = os.environ.get('QUICK_STATE_DIR') or os.path.join(BASE, 'state')


def state_path(name):
    try:
        os.makedirs(STATE_DIR, exist_ok=True)
    except Exception:
        return os.path.join(BASE, name)
    p = os.path.join(STATE_DIR, name)
    old = os.path.join(BASE, name)
    if os.path.exists(old) and old != p:
        try:
            if os.path.exists(p):
                os.remove(old)
            else:
                shutil.move(old, p)
        except Exception:
            pass
    return p


def _search_dirs():
    """Look next to the exe/script, then up to three levels up, including the
    capture folder (the credentials may be written there) and dist (the exe)."""
    dirs = []
    d = BASE
    for _ in range(4):
        dirs.append(d)
        dirs.append(os.path.join(d, 'capture'))
        dirs.append(os.path.join(d, 'dist'))
        parent = os.path.dirname(d)
        if not parent or parent == d:
            break
        d = parent
    return dirs


def _find_file(name):
    for folder in _search_dirs():
        cand = os.path.join(folder, name)
        if os.path.exists(cand):
            return cand
    return ''


CAPTURE = _find_file('captured-session.json')
AUTH_FILE = _find_file('quick-auth.json')
# 日志落回 state/，不再跟着凭据文件走，程序目录保持干净。
LOG = state_path('quick-proxy.log')

HOST = (os.environ.get('QUICK_WS_HOST') or '127.0.0.1').strip() or '127.0.0.1'
PORT = int(os.environ.get('QUICK_WS_PORT') or 8767)
MODEL = os.environ.get('QUICK_WS_MODEL') or 'quick-client'
TIMEOUT_MS = int(os.environ.get('QUICK_WS_TIMEOUT') or 300000)
WORKSPACE = os.environ.get('QUICK_WORKSPACE') or ''
MAX_PROMPT = int(os.environ.get('QUICK_MAX_PROMPT') or 64000)
# 实测硬上限：Quick 服务端对单条 user_message 有 64 KB 的限制，超了直接回
# {"code":"FrameTooLarge","message":"This message is over the 64 KB size limit"}，
# 消息根本没进模型。所以按 UTF-8 字节算，留 4 KB 给 JSON 外壳和元数据。
MAX_BYTES = int(os.environ.get('QUICK_MAX_BYTES') or 60000)
CTX_CHARS = int(os.environ.get('QUICK_CTX_CHARS') or 48000)
# App.tsx is 32k chars / 1057 lines. At 12000 it went in at 37%, so the model
# saw lines 133+ only and asked for "the missing beginning" twice per answer.
FILE_CHARS = int(os.environ.get('QUICK_FILE_CHARS') or 36000)
MAX_FILES = int(os.environ.get('QUICK_MAX_FILES') or 3)

# ---- context compression: never truncate, let the model summarise ----
# 64 KB 是消息硬上限，超了服务端直接退回，所以超限时唯一的正解是把内容压小，
# 而不是砍掉一半。压缩走 Quick 自己：分段摘要 -> 必要时对摘要再摘要。
COMPRESS_ON = os.environ.get('QUICK_COMPRESS') != '0'
# 单次摘要请求最多带多少字节。留足空间给指令，且必须小于 MAX_BYTES。
COMPRESS_CHUNK = int(os.environ.get('QUICK_COMPRESS_CHUNK') or 40000)
# 摘要轮数：一轮不够（摘要还是太长）就对摘要再摘要。每轮大约压到 1/5，
# 3 轮 ≈ 1/125，对付“整个文件塞进历史”这类情况够了。
COMPRESS_ROUNDS = int(os.environ.get('QUICK_COMPRESS_ROUNDS') or 3)
# 一段内容最多被压到多少字节，再小就只剩标题了，没有意义。
COMPRESS_MIN_ROOM = int(os.environ.get('QUICK_COMPRESS_MIN_ROOM') or 6000)
# ---- 增量发送：把 64 KB 从「整个对话」变成「这一轮新增的部分」----
# 以前每轮都把完整历史重新发一遍。可服务端那条 thread 里本来就存着前几轮，
# 于是同一段内容在模型的上下文里出现两三次 —— 它开始复读，而且每轮都要重传
# 几万字节。现在只发上一轮之后新增的部分，让服务端自己往后接，和真客户端
# 一致：一条连接、一次 session_connect、多轮 user_message。
# 已发送前缀的长度和 sha1 落盘（quick-send-state.json），重启后仍能对上，
# 不会把历史重复灌一次。
# 触发压缩的软上限。这个值以前是 200000，实测偏低到离谱：turn_usage 里服务端
# 自己报的是 context_window=1000000，一次正常回合就写了 cache_write 134708
# tokens。也就是说历史到 200 KB 时根本没到上下文边界，却被我们判成「太长」，
# 结果每十几轮就摘要一次、换一条新 thread、把缓存的 prompt 全丢掉，还要重传
# 附件。现在按真实上限留足余量：1.2 MB 文本 ≈ 30-40 万 tokens。
HIST_CHARS = int(os.environ.get('QUICK_HIST_CHARS') or 1200000)
HIST_KEEP = int(os.environ.get('QUICK_HIST_KEEP') or 24000)      # 压缩后大致留多少字节
# 服务端自报的上下文窗口（来自 turn_usage，实测 1000000）。只用来看板和 /v1/models。
LAST_CTX = {'v': 0}
# 增量发送的总开关。它依赖「服务端确实保存了这条 thread 的历史」这个前提 ——
# 先跑一次 deltaprobe.bat 确认（20 秒），不对就设 QUICK_DELTA=0 回到旧行为。
DELTA_ON = os.environ.get('QUICK_DELTA') != '0'

# 同一个 thread 复用一条 WebSocket：省掉每轮的 TLS + 握手（0.3-0.7 秒），
# 热连接还会跳过每轮 session_sync 历史回放（长会话能省 16-35 秒），更接近真客户端。
# 任何异常都会关掉它并重连重试一次，所以默认开启；QUICK_KEEPALIVE=0 可关闭。
KEEPALIVE = (os.environ.get('QUICK_KEEPALIVE') or '1').strip().lower() not in (
    '0', 'false', 'off', 'no')

# One Quick conversation per proxy process. A fresh uuid per request made the
# Quick client open a brand-new conversation for every Kilo turn, so the
# sidebar filled up with "New Conversation". Pin it with QUICK_SESSION_ID, or
# set QUICK_NEW_SESSION=1 to get the old one-thread-per-turn behaviour back.
def _load_session_id(name='quick-session.txt', env_key='QUICK_SESSION_ID'):
    """Stable across restarts too: keeping the id on disk means the Quick
    sidebar holds one conversation instead of one per launch."""
    env = (os.environ.get(env_key) or '').strip()
    if env:
        return env
    path = state_path(name)
    try:
        with open(path, 'r', encoding='utf-8') as f:
            saved = f.read().strip()
        if len(saved) >= 8:
            return saved
    except Exception:
        pass
    fresh = str(uuid.uuid4())
    try:
        with open(path, 'w', encoding='utf-8') as f:
            f.write(fresh)
    except Exception:
        pass
    return fresh


SESSION_ID = _load_session_id()
# 压缩任务单独占一条 Quick 会话。用主会话的话，服务端那条 thread 的历史里会
# 攒一堆「把下面这段压成要点」，真正的对话反而被这些工具话术稀释；分开之后
# 主会话干干净净，而且压缩会话也能跨轮复用（摘要缓存 + 历史都在里面）。
COMPRESS_SESSION_ID = _load_session_id('quick-compress-session.txt',
                                       'QUICK_COMPRESS_SESSION_ID')
NEW_SESSION_EACH = os.environ.get('QUICK_NEW_SESSION') == '1'


def new_session_id():
    return str(uuid.uuid4()) if NEW_SESSION_EACH else SESSION_ID


# One conversation means one live stream. Two overlapping requests would open
# two sockets on the same thread and the backend drops both, so turns are
# queued instead of interleaved.
ASK_GATE = threading.Lock()


def ask_serial(fn, *args, **kwargs):
    with ASK_GATE:
        return fn(*args, **kwargs)

_log_lock = threading.Lock()
_log_handler = None


def _get_log_handler():
    global _log_handler
    if _log_handler is None:
        parent = os.path.dirname(os.path.abspath(LOG))
        if parent:
            os.makedirs(parent, exist_ok=True)
        _log_handler = logging.handlers.RotatingFileHandler(
            LOG, maxBytes=2 * 1024 * 1024, backupCount=3, encoding='utf-8', delay=True)
    return _log_handler


def log(msg):
    line = time.strftime('%Y-%m-%dT%H:%M:%S', time.gmtime()) + '.' + \
        ('%03d' % (int(time.time() * 1000) % 1000)) + 'Z ' + str(msg)
    with _log_lock:
        try:
            h = _get_log_handler()
            if h.stream is None:
                h.stream = h._open()
            if h.shouldRollover(logging.LogRecord('qr', logging.INFO, '', 0, line, (), None)):
                h.doRollover()
            h.stream.write(line + '\n')
            h.flush()
        except Exception:
            pass


def atomic_write_json(path, obj, indent=None):
    """在目标同目录创建唯一临时文件并原子替换，避免跨盘失败和并发写冲突。"""
    target = os.path.abspath(path)
    parent = os.path.dirname(target)
    if parent:
        os.makedirs(parent, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=parent, suffix='.tmp')
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as f:
            json.dump(obj, f, ensure_ascii=False, indent=indent)
        os.replace(tmp, target)
    except Exception:
        try:
            os.unlink(tmp)
        except Exception:
            pass
        raise


def jdump(obj):
    return json.dumps(obj, ensure_ascii=False, separators=(',', ':'))


def nbytes(text):
    return len((text or '').encode('utf-8'))


# --------------------------------------------------------------------------
# 增量发送状态
# --------------------------------------------------------------------------
# 服务端那条 thread 自己会记事，所以我们只需要发「上次之后新增的部分」。
# 两份哈希保证不重复：一份是这条「对话」的 head（消息开头的指纹，用来把
# Kilo 的生成标题这类旁路请求分到自己的 thread 里，不来污染主线），一份是
# 已经发出去的前缀。前缀对不上（Kilo condense、重试改写）就换一条新 thread
# 重发全集，绝不往旧 thread 里塞重复内容。

def _sha1(text):
    return hashlib.sha1((text or '').encode('utf-8', 'ignore')).hexdigest()


def _head_key(hist_text, head_text=''):
    """对话指纹。只看第一条消息（系统提示）：同一段系统提示 = 同一条对话；
    「生成标题」那种短提示自成一条，不会来抢主线的 thread。
    注意不能用整段历史的前缀 —— 历史会变长，指纹就跟着漂了。"""
    src = head_text if head_text else (hist_text or '')[:1500]
    return _sha1(src)[:16]


def _state_path():
    return state_path('quick-send-state.json')


_STATE = {'items': {}, 'last': SESSION_ID}
_STATE_LOCK = threading.Lock()
_STATE_SAVE_LOCK = threading.Lock()
# selftest 会造一份假历史，不能让它把真实进度写进磁盘
_STORE_ON = {'v': True}


def state_load():
    try:
        with open(_state_path(), 'r', encoding='utf-8') as f:
            obj = json.load(f)
    except Exception:
        return
    if not isinstance(obj, dict):
        return
    items = obj.get('items')
    if not isinstance(items, dict):
        return
    clean = {}
    for k, v in items.items():
        if not isinstance(k, str) or not isinstance(v, dict):
            continue
        sid = v.get('sid')
        if not (isinstance(sid, str) and len(sid) >= 8):
            continue
        try:
            n = max(0, int(v.get('len') or 0))
        except Exception:
            n = 0
        rec = {'sid': sid, 'len': n, 'sha': v.get('sha') or ''}
        if isinstance(v.get('base'), str) and v['base']:
            rec['base'] = v['base']
            try:
                rec['cut'] = max(0, int(v.get('cut') or 0))
            except Exception:
                rec['cut'] = 0
        clean[k] = rec
    last = obj.get('last')
    if not (isinstance(last, str) and len(last) >= 8):
        last = list(clean.values())[-1]['sid'] if clean else SESSION_ID
    with _STATE_LOCK:
        _STATE['items'] = clean
        _STATE['last'] = last


def state_save():
    if not _STORE_ON['v']:
        return
    with _STATE_LOCK:
        snap = {'items': dict(_STATE['items']), 'last': _STATE['last']}
    with _STATE_SAVE_LOCK:
        try:
            atomic_write_json(_state_path(), snap)
        except Exception as e:
            log('send-state save failed: ' + str(e)[:120])


def active_sid():
    """最近用过的那条 thread。只在调用方没指定 sid 时兜底。"""
    with _STATE_LOCK:
        return _STATE.get('last') or SESSION_ID


def hist_view(hist_all, head_text=''):
    """把「客户端给的完整历史」映射成「这条 thread 里实际存在的表示」。

    压缩过的那条 thread 只有「摘要 + 摘要之后的原文」，所以这里用记下来的
    base/cut 把前面一段换掉。映射之后文本只增不减，增量发送才能一直对得上。
    返回 (text, already_compacted)。
    """
    key = _head_key(hist_all, head_text)
    with _STATE_LOCK:
        ent = dict(_STATE['items'].get(key) or {})
    base = ent.get('base') or ''
    cut = int(ent.get('cut') or 0)
    text = hist_all or ''
    if base and len(text) >= cut:
        return base + text[cut:], True
    return text, False


def set_base(head_text, summary, cut, sid):
    """记下「前 cut 个字符已经被压成 summary」，这样下一轮不会又压一次。"""
    key = _head_key(summary, head_text)
    with _STATE_LOCK:
        _STATE['items'][key] = {'sid': sid or SESSION_ID, 'len': 0, 'sha': '',
                                'base': summary, 'cut': cut}
        _STATE['last'] = _STATE['items'][key]['sid']
    state_save()


def forget_head(head_text):
    """把这条对话的进度清零，并换一条新 thread。

    什么时候需要：这个 thread 在服务端已经不存在了（换账号、token 重建、
    服务端清理），这时只发增量等于什么都没给模型看 —— 表现是空回答或彻底
    跑题。清零之后下一轮整段重发，base/cut 也一起丢掉。
    """
    key = _head_key('', head_text)
    with _STATE_LOCK:
        rec = dict(_STATE['items'].get(key) or {})
        rec.pop('base', None)
        rec.pop('cut', None)
        rec.update({'sid': str(uuid.uuid4()), 'len': 0, 'sha': ''})
        _STATE['items'][key] = rec
        _STATE['last'] = rec['sid']
    log('send-state reset for this thread; next turn resends the full history')
    state_save()


def plan_send(hist_text, head_text=''):
    """返回 (mode, delta, sid)。

    mode='delta' 只发新增部分；'full' 这条 thread 还是空的，发全集；
    'reset' 前缀对不上，换一条新 thread 发全集（旧 thread 保持原样，不污染）。
    """
    text = hist_text or ''
    key = _head_key(text, head_text)
    with _STATE_LOCK:
        ent = dict(_STATE['items'].get(key) or {})
        empty = not _STATE['items']
    sid = ent.get('sid') or (SESSION_ID if empty else str(uuid.uuid4()))
    if not DELTA_ON:
        return 'full', text, sid
    n = int(ent.get('len') or 0)
    if n <= 0:
        return 'full', text, sid
    if len(text) >= n and _sha1(text[:n]) == ent.get('sha'):
        return 'delta', text[n:], sid
    return 'reset', text, str(uuid.uuid4())


def commit_send(sid, hist_text, head_text=''):
    """请求成功之后才提交：失败的那一轮下次会原样重发，不会凭空跳过一段。

    只更新 sid/len/sha，base/cut 要留着 —— 它们记录的是更早的压缩。
    """
    key = _head_key(hist_text, head_text)
    with _STATE_LOCK:
        rec = dict(_STATE['items'].get(key) or {})
        rec.update({'sid': sid or SESSION_ID,
                    'len': len(hist_text or ''),
                    'sha': _sha1(hist_text)})
        _STATE['items'][key] = rec
        _STATE['last'] = rec['sid']
        while len(_STATE['items']) > 12:
            # dict 保持插入序，砍掉最早的那条，状态文件不会无限长
            _STATE['items'].pop(next(iter(_STATE['items'])), None)
    state_save()


# --------------------------------------------------------------------------
# HTTP helpers
# --------------------------------------------------------------------------

_SSL = ssl.create_default_context()
_OPENER = None


def _opener():
    global _OPENER
    if _OPENER is None:
        import urllib.request
        # Never route through the system proxy (it may be pointing at mitmdump).
        _OPENER = urllib.request.build_opener(
            urllib.request.ProxyHandler({}),
            urllib.request.HTTPSHandler(context=_SSL),
        )
    return _OPENER


def http_post(url, body, headers, cfg, timeout=60):
    import urllib.request
    import urllib.error
    data = body if isinstance(body, bytes) else str(body).encode('utf-8')
    req = urllib.request.Request(url, data=data, method='POST')
    req.add_header('Authorization', 'Bearer ' + (cfg.get('jwt') or cfg.get('token') or ''))
    req.add_header('Content-Length', str(len(data)))
    for k, v in (headers or {}).items():
        req.add_header(k, v)
    try:
        with _opener().open(req, timeout=timeout) as resp:
            return {'status': resp.status, 'body': resp.read().decode('utf-8', 'replace')}
    except urllib.error.HTTPError as e:
        return {'status': e.code, 'body': e.read().decode('utf-8', 'replace')}


def http_get(url, headers, cfg, timeout=30):
    import urllib.request
    import urllib.error
    req = urllib.request.Request(url, method='GET')
    req.add_header('Authorization', 'Bearer ' + (cfg.get('jwt') or cfg.get('token') or ''))
    for k, v in (headers or {}).items():
        req.add_header(k, v)
    try:
        with _opener().open(req, timeout=timeout) as resp:
            return {'status': resp.status, 'body': resp.read().decode('utf-8', 'replace')}
    except urllib.error.HTTPError as e:
        return {'status': e.code, 'body': e.read().decode('utf-8', 'replace')}


def parse_attachment_id(text):
    try:
        obj = json.loads(text)
        for key in ('attachmentId', 'attachment_id', 'id'):
            if isinstance(obj.get(key), str) and obj[key]:
                return obj[key]
    except Exception:
        pass
    m = re.search(r'"attachmentId"\s*:\s*"([^"]+)"', text)
    if m:
        return m.group(1)
    m = re.search(r'\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b', text, re.I)
    return m.group(0) if m else ''


def parse_uploaded_path(text):
    """解析 qbs-event files/upload 返回的云端工作区路径（body.path / body.files[0].path）。"""
    try:
        obj = json.loads(text)
    except Exception:
        return ''
    if not isinstance(obj, dict):
        return ''
    ev = (obj.get('eventResponse') or {}).get('invokeAgentResponse')
    if isinstance(ev, str):
        try:
            ev = json.loads(ev)
        except Exception:
            ev = None
    api = ev
    if isinstance(ev, dict) and ev.get('api_response') is not None:
        api = ev['api_response']
        if isinstance(api, str):
            try:
                api = json.loads(api)
            except Exception:
                api = {}
    if isinstance(api, dict) and isinstance(api.get('status'), int) and not (200 <= api['status'] < 300):
        raise RuntimeError('register attachment api_response status=%s' % api['status'])
    body = None
    for cand in (api, ev, obj):
        if isinstance(cand, dict) and cand.get('body') is not None:
            body = cand['body']
            break
    if isinstance(body, str):
        try:
            body = json.loads(body)
        except Exception:
            body = None
    if isinstance(body, dict):
        if isinstance(body.get('path'), str) and body['path']:
            return body['path']
        files = body.get('files')
        if isinstance(files, list) and files and isinstance(files[0], dict):
            if isinstance(files[0].get('path'), str) and files[0]['path']:
                return files[0]['path']
    if isinstance(obj.get('path'), str) and obj['path']:
        return obj['path']
    return ''


def inline_attachment(image):
    return {
        'type': 'image',
        'name': image['name'],
        'size': len(image['buffer']),
        'mimeType': image['mime'],
        'data': base64.b64encode(image['buffer']).decode('ascii'),
    }


def upload_attachment(image, cfg, session_id, on_401=None):
    if not cfg.get('jwt') and not cfg.get('token'):
        log('skip attachment upload: no jwt and no ws token available')
        return None
    buf = image['buffer']
    att_type = image.get('type') or ('image' if str(image.get('mime') or '').startswith('image/') else 'file')
    base = cfg['tenant'].rstrip('/') + '/integration/quick-work/'
    url = (base + 'upload-attachment?name=' + quote(image['name']) +
           '&contentType=' + quote(image['mime']) + '&contentLength=' + str(len(buf)))
    log('uploading %s %s bytes=%d' % (att_type, image['name'], len(buf)))
    post_headers = {
        'Content-Type': 'application/octet-stream',
        'x-amzn-qs-internal-trace-id': str(uuid.uuid4()),
    }
    up = http_post(url, buf, post_headers, cfg)
    log('upload status=%s body=%s' % (up['status'], up['body'][:300]))
    if up['status'] == 401:
        fresh = ''
        try:
            if callable(on_401):
                fresh = on_401() or ''
            else:
                import qr_auth
                if qr_auth.AUTO_TOKEN:
                    fresh = qr_auth._fresh_token(force=True) or ''
        except Exception as e:
            log('upload 401 token refresh failed: ' + str(e))
        cur_tok = cfg.get('jwt') or cfg.get('token') or ''
        if fresh and fresh != cur_tok:
            log('upload got 401; retrying with refreshed token')
            cfg['jwt'] = fresh
            cfg['token'] = fresh
            if on_401 is None:
                try:
                    import qr_auth
                    if qr_auth.LAST_GOOD_CFG.get('tenant'):
                        qr_auth.LAST_GOOD_CFG['jwt'] = fresh
                        qr_auth.LAST_GOOD_CFG['jwtFromCred'] = True
                except Exception:
                    pass
            up = http_post(url, buf, {
                'Content-Type': 'application/octet-stream',
                'x-amzn-qs-internal-trace-id': str(uuid.uuid4()),
            }, cfg)
            log('upload retry status=%s body=%s' % (up['status'], up['body'][:300]))
    if not (200 <= up['status'] < 300):
        raise RuntimeError('upload-attachment HTTP %s: %s' % (up['status'], up['body'][:300]))
    attachment_id = parse_attachment_id(up['body'])
    if not attachment_id:
        raise RuntimeError('upload-attachment returned no attachmentId: ' + up['body'][:300])

    # Step 2: 轮询 DLP 扫描状态，避免附件尚未就绪就被 user_message 引用
    dlp_url = base + 'attachment-dlp-status?attachmentId=' + quote(attachment_id, safe='')
    dlp_deadline = time.time() + 20.0
    while time.time() < dlp_deadline:
        dlp = http_get(dlp_url, {'x-amzn-qs-internal-trace-id': str(uuid.uuid4())}, cfg, timeout=15)
        if dlp['status'] in (404, 405, 501):
            log('attachment dlp-status unavailable (%s), continuing' % dlp['status'])
            break
        if 200 <= dlp['status'] < 300:
            try:
                dobj = json.loads(dlp['body'])
            except Exception:
                dobj = {}
            job = str(dobj.get('dlpJobStatus') or dobj.get('status') or '').upper()
            action = str(dobj.get('policyAction') or '').upper()
            if job in ('COMPLETED', 'SKIPPED', 'NOT_APPLICABLE'):
                if action and action != 'ALLOW':
                    raise RuntimeError('attachment DLP blocked: ' + action)
                log('attachment dlp ok status=%s action=%s' % (job, action or '-'))
                break
            if job in ('FAILED', 'ERROR'):
                raise RuntimeError('attachment DLP failed: ' + dlp['body'][:200])
        time.sleep(0.4)

    # Step 3: 注册到会话工作区并取回服务端识别的云端 path
    outpost_id = ''
    for pair in urlsplit(cfg.get('url') or '').query.split('&'):
        if pair.startswith('outpostId='):
            outpost_id = unquote(pair[10:])
            break
    if not outpost_id:
        outpost_id = str(uuid.uuid4())
    envelope = {
        'eventType': 'invokeAgent',
        'eventBody': {
            'invokeAgent': {
                'path': 'files/upload/' + session_id,
                'queryParams': {'_method': 'POST'},
                'body': {'attachmentId': attachment_id},
                'workingSessionId': str(uuid.uuid4()),
                'outpostId': outpost_id,
            },
        },
    }
    reg = http_post(base + 'qbs-event', jdump(envelope), {
        'Content-Type': 'application/json',
        'x-amzn-qs-internal-trace-id': str(uuid.uuid4()),
    }, cfg)
    if not (200 <= reg['status'] < 300):
        raise RuntimeError('register attachment HTTP %s: %s' % (reg['status'], reg['body'][:300]))
    cloud_path = parse_uploaded_path(reg['body'])
    log('register attachment status=%s path=%s' % (reg['status'], cloud_path or '-'))
    if not cloud_path:
        raise RuntimeError('register attachment returned no path: ' + reg['body'][:300])

    return {
        'type': att_type,
        'name': image['name'],
        'size': len(buf),
        'mimeType': image['mime'],
        'path': cloud_path,
        'attachmentId': attachment_id,
        'contentSha256': hashlib.sha256(buf).hexdigest(),
    }


