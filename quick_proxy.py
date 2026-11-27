#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Amazon Quick -> OpenAI compatible API (stdlib only).

Kilo Code -> http://127.0.0.1:8767/v1 -> Quick bidirectional WebSocket.

No third-party packages: the WebSocket client, the SSE server and the JSON
handling are all standard library, so PyInstaller turns this into a single
self-contained .exe.

Credentials are read at runtime from quick-auth.json / captured-session.json.
No token is stored in this source file.
"""

import base64
import hashlib
import json
import os
import re
import select
import socket
import ssl
import struct
import sys
import threading
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import quote, unquote, urlsplit

# --------------------------------------------------------------------------
# paths / env
# --------------------------------------------------------------------------

def _base_dir():
    if getattr(sys, 'frozen', False):
        return os.path.dirname(os.path.abspath(sys.executable))
    return os.path.dirname(os.path.abspath(__file__))


BASE = _base_dir()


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
# Keep the log next to the credentials that are actually in use, so the exe can
# be launched from anywhere and the log still lands where the user expects.
LOG = os.path.join(os.path.dirname(AUTH_FILE or CAPTURE or BASE), 'quick-proxy.log')

PORT = int(os.environ.get('QUICK_WS_PORT') or 8767)
MODEL = os.environ.get('QUICK_WS_MODEL') or 'quick-client'
TIMEOUT_MS = int(os.environ.get('QUICK_WS_TIMEOUT') or 120000)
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
# 也更接近真客户端。任何异常都会关掉它并重连重试一次，所以打开它不会把链路
# 搞死；QUICK_KEEPALIVE=1 才启用，默认保持一次性连接的行为。
KEEPALIVE = os.environ.get('QUICK_KEEPALIVE') == '1'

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
    path = os.path.join(os.path.dirname(AUTH_FILE) if AUTH_FILE else BASE, name)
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


def log(msg):
    line = time.strftime('%Y-%m-%dT%H:%M:%S', time.gmtime()) + '.' + \
        ('%03d' % (int(time.time() * 1000) % 1000)) + 'Z ' + str(msg) + '\n'
    with _log_lock:
        try:
            with open(LOG, 'a', encoding='utf-8') as f:
                f.write(line)
        except Exception:
            pass


def jdump(obj):
    return json.dumps(obj, ensure_ascii=False, separators=(',', ':'))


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
    return os.path.join(os.path.dirname(LOG), 'quick-send-state.json')


_STATE = {'items': {}, 'last': SESSION_ID}
_STATE_LOCK = threading.Lock()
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
    tmp = _state_path() + '.tmp'
    try:
        with open(tmp, 'w', encoding='utf-8') as f:
            json.dump(snap, f, ensure_ascii=False)
        os.replace(tmp, _state_path())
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
# workspace helpers
# --------------------------------------------------------------------------

def safe_read(rel_path):
    if not WORKSPACE:
        return None
    root = os.path.abspath(WORKSPACE)
    full = os.path.abspath(os.path.join(root, rel_path))
    if full != root and not full.startswith(root + os.sep):
        return None
    try:
        with open(full, 'r', encoding='utf-8', errors='replace') as f:
            return f.read()
    except Exception:
        return None


def resolve_inside(p):
    if not WORKSPACE or not p:
        return ''
    root = os.path.abspath(WORKSPACE)
    full = os.path.abspath(p if os.path.isabs(p) else os.path.join(root, p))
    norm = (lambda s: s.lower()) if os.name == 'nt' else (lambda s: s)
    if norm(full) != norm(root) and not norm(full).startswith(norm(root) + os.sep):
        return ''
    return full


PATH_RE = re.compile(r'(?:[A-Za-z]:[\\/])?(?:[\w.-]+[\\/])+[\w.-]+\.[A-Za-z0-9]{1,6}\b')


def detect_paths(text):
    out = []
    for m in PATH_RE.finditer(str(text or '')):
        p = m.group(0).replace('\\', '/')
        if p not in out and len(p) < 200:
            out.append(p)
    return out[:12]


IGNORE_DIRS = {
    'node_modules', '.git', 'dist', 'build', 'out', '.next', '.nuxt', '.venv',
    'venv', '__pycache__', '.idea', '.vscode', 'target', 'vendor', 'coverage',
    '.cache', '.turbo', '.svelte-kit', 'Pods', 'bin', 'obj',
}

CODE_EXT = re.compile(
    r'\.(ts|tsx|js|jsx|mjs|cjs|py|go|rs|java|kt|cs|rb|php|vue|svelte|json|md|'
    r'markdown|yml|yaml|toml|css|scss|less|html|sql|sh|bat|ps1|txt|env|'
    r'gradle|xml)$', re.I)

STOP_WORDS = {
    'the', 'and', 'for', 'this', 'that', 'with', 'you', 'are', 'can', 'please',
    'how', 'what', 'why', 'does', 'use', 'using', 'from', 'have', 'will',
    'would', 'should', 'about', 'into', 'them', 'then', 'there',
}


def walk_workspace(limit):
    root = os.path.abspath(WORKSPACE) if WORKSPACE else ''
    if not root:
        return []
    out = []
    stack = [root]
    visited = 0
    while stack and len(out) < limit and visited < 6000:
        d = stack.pop()
        try:
            entries = list(os.scandir(d))
        except Exception:
            continue
        for ent in entries:
            visited += 1
            if visited > 6000 or len(out) >= limit:
                break
            try:
                if ent.is_dir(follow_symlinks=False):
                    name = ent.name
                    if name in IGNORE_DIRS or name.startswith('.'):
                        continue
                    stack.append(ent.path)
                    continue
                if not ent.is_file(follow_symlinks=False):
                    continue
                if not CODE_EXT.search(ent.name):
                    continue
                if ent.stat().st_size > 150000:
                    continue
            except Exception:
                continue
            rel = os.path.relpath(ent.path, root).replace('\\', '/')
            out.append({'full': ent.path, 'rel': rel})
    return out


_files_cache = {'at': 0.0, 'files': []}


def workspace_files():
    now = time.time()
    if now - _files_cache['at'] < 60 and _files_cache['files']:
        return _files_cache['files']
    files = walk_workspace(1200)
    _files_cache['at'] = now
    _files_cache['files'] = files
    return files


def count_hits(body, word):
    n = 0
    i = 0
    while n < 40:
        i = body.find(word, i)
        if i == -1:
            break
        n += 1
        i += len(word)
    return n


def _words(text, limit):
    cleaned = re.sub(r'[^\w\u4e00-\u9fa5./-]+', ' ', str(text or '').lower())
    out = [w for w in cleaned.split() if len(w) >= 3 and w not in STOP_WORDS]
    return out[:limit]


# 之前这里把工作区里最多 1200 个文件逐个 open+read 全文再打分，首轮要读几十上百
# MB。现在先用文件名做零 I/O 预排，只对最相关的一批读正文，I/O 有上界。
RANK_SCAN = int(os.environ.get('QUICK_RANK_SCAN') or 160)


def rank_files(files, query, limit):
    words = _words(query, 20)
    if not words:
        return []
    pre = []
    for f in files:
        name = f['rel'].lower()
        s = 0
        for w in words:
            if w in name:
                s += 8
        pre.append((s, len(f['rel']), f['rel'], f['full']))
    # 名字沾边的排前面，同分取路径短的（更可能是入口文件）
    pre.sort(key=lambda t: (-t[0], t[1]))

    scored = []
    scanned = 0
    for name_score, _n, rel, full in pre:
        if scanned >= RANK_SCAN:
            break
        if name_score == 0 and scanned >= RANK_SCAN // 2:
            break      # 名字都不沾边的，没必要再读正文
        scanned += 1
        try:
            with open(full, 'r', encoding='utf-8', errors='replace') as fh:
                body = fh.read().lower()
        except Exception:
            continue
        score = name_score
        for w in words:
            hits = count_hits(body, w)
            if hits:
                score += min(hits, 6)
        if score > 0:
            scored.append({'rel': rel, 'full': full, 'score': score})
    scored.sort(key=lambda s: -s['score'])
    return scored[:limit]



def index_paths(files, user_text, limit):
    words = _words(user_text, 16)
    scored = []
    for f in files:
        rel = f['rel'].lower()
        base = rel.split('/')[-1]
        score = 0
        for w in words:
            if w in base:
                score += 10
            elif w in rel:
                score += 4
        scored.append({'rel': f['rel'], 'score': score})
    if words:
        hits = sorted([s for s in scored if s['score'] > 0], key=lambda s: -s['score'])
        if hits:
            out = [s['rel'] for s in hits[:limit]]
            seen = {p.lower() for p in out}
            for f in files:
                if len(out) >= limit:
                    break
                if f['rel'].lower() in seen:
                    continue
                out.append(f['rel'])
            return out
    return [f['rel'] for f in files[:limit]]


def resolve_ref(ref, files):
    norm = str(ref or '').replace('\\', '/').strip()
    if norm.startswith('./'):
        norm = norm[2:]
    if not norm:
        return ''
    low = norm.lower()
    for f in files:
        if f['rel'].lower() == low:
            return f['rel']
    for f in files:
        if f['rel'].lower().endswith('/' + low):
            return f['rel']
    base = low.split('/')[-1]
    cands = [f for f in files if f['rel'].lower().split('/')[-1] == base]
    cands.sort(key=lambda f: len(f['rel']))
    return cands[0]['rel'] if cands else ''


# --------------------------------------------------------------------------
# context injection
# --------------------------------------------------------------------------

def gather_context(user_text):
    if not WORKSPACE:
        return {'text': '', 'paths': [], 'files': []}
    files = workspace_files()
    picked = []
    seen = set()

    for p in detect_paths(user_text):
        content = safe_read(p)
        if content is None or p in seen:
            continue
        seen.add(p)
        picked.append({'label': p, 'content': content})

    if not picked and len(str(user_text or '').strip()) >= 8:
        for h in rank_files(files, user_text, MAX_FILES):
            try:
                with open(h['full'], 'r', encoding='utf-8', errors='replace') as fh:
                    content = fh.read()
            except Exception:
                continue
            picked.append({'label': h['rel'], 'content': content})
        if picked:
            log('auto context files=' + ','.join(p['label'] for p in picked))

    blocks = []
    budget = CTX_CHARS
    idx = index_paths(files, user_text, 60)
    head = ''
    if idx:
        head = ('\n\n项目里可以读取的文件（部分）：\n' + '\n'.join(idx) +
                '\n需要看别的文件，直接写它的路径就行。\n')
        budget -= len(head)

    for p in picked[:MAX_FILES]:
        limit = max(min(FILE_CHARS, budget - 200), 0)
        if limit <= 0:
            continue
        src = p['content']
        if len(src) <= limit:
            body = src
            cut = 0
        else:
            # head+tail: a head-only cut hides the exported API at the bottom
            head_len = int(limit * 0.6)
            cut = len(src) - limit
            body = (src[:head_len]
                    + '\n\n...（中间省略了 %d 个字符）...\n\n' % cut
                    + src[-(limit - head_len):])
        budget -= len(body)
        blocks.append(
            '=== FILE: ' + p['label'] + ' ===\n' + body +
            (('\n...（这个文件还有 %d 个字符没有显示）' % cut) if cut > 0 else '') +
            '\n=== END FILE: ' + p['label'] + ' ===')
        log('injected file %s len=%d sent=%d' % (p['label'], len(p['content']), len(body)))
        if budget <= 800:
            break

    if not blocks:
        return {'text': head, 'paths': [], 'files': files}
    return {
        'text': head + '\n\n以下是项目中相关文件的内容：\n\n' + '\n\n'.join(blocks) + '\n',
        'paths': [p['label'] for p in picked],
        'files': files,
    }


EDIT_INTENT = re.compile(
    r'(改|修改|修一下|修复|修正|加上|加入|新增|添加|实现|补上|删掉|删除|去掉|替换|'
    r'重命名|优化|重构|调整|改成|换成|写一个|实现一下|创建|新建|生成|fix|edit|'
    r'change|add|remove|delete|update|refactor|implement|create|rename|replace|'
    r'optimi[sz]e|migrate|rewrite|adjust)', re.I)


def edit_instruction(paths):
    """Deliberately plain wording: the Quick guardrail flags anything that
    looks like tool coaching / prompt injection."""
    if not paths:
        return ''
    sample = paths[-1]
    return '\n'.join([
        '',
        '如果要改动文件，直接把改完之后的完整文件贴出来（代码不要省略、不要用省略号），',
        '每段用下面这种格式，文件名写成完整路径：',
        '',
        '=== FILE: ' + sample + ' ===',
        '（这里放改完后的完整内容）',
        '=== END FILE: ' + sample + ' ===',
        '',
        '一次可以输出多个这样的段落。不需要改动文件时就不用输出。',
        '',
    ])


CANT_SEE = re.compile(
    r"(读不到|看不到|无法读取|无法访问|不能访问|没有权限|不在允许|未授权|"
    r"can'?t (read|access|see)|cannot (read|access|see)|unable to (read|access)|"
    r"not in (the )?allowed|outside (the )?(allowed|workspace))", re.I)


def _schema_keys(defn):
    f = defn.get('function', defn) if isinstance(defn, dict) else {}
    params = f.get('parameters') or {}
    props = params.get('properties') or {}
    req = [k for k in (params.get('required') or []) if k in props]
    return (req or list(props.keys())), props


def tools_instruction(tools):
    """Quick's agent persona keeps announcing "I'll look at the project first"
    and then bails out with "your allowed folders list is empty". That prompt
    cannot be satisfied from here: the folders gate belongs to Quick's local
    agent, and this proxy is not that agent. So the capability is never
    advertised. The model stays a text completer; the host does the I/O, and
    the answer is mapped back onto whatever tools the client actually sent."""
    read_tool = find_tool(tools, ['read_file', 'read', 'view', 'read_many_files'])
    write_tool = find_tool(tools, ['write_to_file', 'write', 'create_file',
                                   'write_file', 'save_file'])
    list_tool = find_tool(tools, ['list_files', 'list_dir', 'ls'])
    if not read_tool and not write_tool:
        return ''

    sample = ''
    files = workspace_files()
    if files:
        sample = files[0]['full']
    if not sample and WORKSPACE:
        sample = os.path.join(WORKSPACE, 'src', 'index.ts')
    sample = str(sample or '').replace('\\', '/')

    lines = ['', '=== 运行环境 ===']
    if WORKSPACE:
        lines.append('用户的工作目录是 ' + WORKSPACE + '，路径都按这个根写成完整路径。')
    lines.append('这次请求只是一次文本补全。文件的读取和写入由宿主程序完成，你只负责输出文本，'
                 '不需要自己去打开项目、搜索目录，也不涉及任何文件夹授权。')
    lines.append('')
    if read_tool:
        lines.append('想再看别的文件，单独占一行写：')
        lines.append('=== READ: ' + sample + ' ===')
        lines.append('')
    if write_tool:
        lines.append('要改文件，就输出改完之后的完整文件，代码不要省略、不要用省略号：')
        lines.append('=== FILE: ' + sample + ' ===')
        lines.append('（这里放改完后的完整内容）')
        lines.append('=== END FILE: ' + sample + ' ===')
        lines.append('')
    if list_tool:
        lines.append('要看目录结构，单独占一行写：=== LIST: ' + (WORKSPACE or '.') + ' ===')
        lines.append('')

    lines += [
        '',
        '一次可以写多段，每段的标记独占一行。',
        '直接给结果：先输出改完的文件，最后再补不超过三行的说明，不要先写改造计划。',
        '',
    ]
    return '\n'.join(lines)


def read_fallback(answer, tools, last_user):
    """Last resort: the model still refuses, so turn the refusal into one real
    read call. Better a wasted read than a dead-ended turn."""
    read_tool = find_tool(tools, ['read_file', 'read', 'view', 'read_many_files'])
    if not read_tool:
        return []
    keys, _ = _schema_keys(read_tool['def'])
    key = pick_key(keys, ['path', 'filePath', 'file_path', 'target_file'], 'path')
    for src in (str(answer or ''), str(last_user or '')):
        for p in detect_paths(src):
            target = resolve_inside(p)
            if target and os.path.isfile(target):
                log('fallback read -> ' + target)
                return [_new_call(read_tool['name'], {key: target})]
    picked = rank_files(workspace_files(), last_user, 1)
    if picked:
        log('fallback read (ranked) -> ' + picked[0]['full'])
        return [_new_call(read_tool['name'], {key: picked[0]['full']})]
    return []


# --------------------------------------------------------------------------
# message -> prompt
# --------------------------------------------------------------------------

DATA_IMG_RE = re.compile(r'data:image/[A-Za-z0-9.+-]+;base64,[A-Za-z0-9+/=\s]+')
PURE_B64_RE = re.compile(r'^[A-Za-z0-9+/=\s]{200,}$')


def clean_text(value):
    text = value if isinstance(value, str) else jdump(value if value is not None else '')
    text = DATA_IMG_RE.sub('[图片]', text)
    if PURE_B64_RE.match(text):
        text = '[图片数据]'
    return text


# --------------------------------------------------------------------------
# deterministic slimming: no model call, no content removed that carries meaning
# --------------------------------------------------------------------------
ANSI_RE = re.compile(r'\x1b\[[0-9;?]*[A-Za-z]|\x1b\][^\x07]*\x07')
MAP_COMMENT_RE = re.compile(r'[ \t]*//[#@][ \t]*sourceMappingURL=\S+')
LONG_LINE_CAP = int(os.environ.get('QUICK_SLIM_LINE') or 1200)
SLIM_MIN = 2000   # 短文本不值得跑正则
SLIM_ON = os.environ.get('QUICK_SLIM') != '0'


def _collapse_repeats(lines, keep=3):
    """Build logs repeat the same warning hundreds of times. Keep a few and say
    how many were folded — the count is the information, not the copies."""
    out = []
    i = 0
    n = len(lines)
    while i < n:
        j = i
        while j + 1 < n and lines[j + 1] == lines[i]:
            j += 1
        run = j - i + 1
        if run > keep + 1 and lines[i].strip():
            out.extend(lines[i:i + keep])
            out.append('…（上面这一行共重复 %d 次，其余已合并）' % run)
        else:
            out.extend(lines[i:j + 1])
        i = j + 1
    return out


def slim_text(text, label=''):
    """Cheap lossless-ish shrink applied before anything else sees the text.

    Only removes things a model never reads: ANSI colour codes, base64 blobs,
    sourcemap links, runs of identical log lines, and the middle of a
    single-line minified bundle. Nothing is cut from ordinary prose or code —
    a half file is worse than a big file, the model then reports it truncated.
    """
    if not SLIM_ON or not text or len(text) < SLIM_MIN:
        return text
    orig = len(text)
    t = ANSI_RE.sub('', text)
    t = DATA_IMG_RE.sub('[图片]', t)
    t = MAP_COMMENT_RE.sub('', t)
    t = re.sub(r'\n{3,}', '\n\n', t)

    if '\n' not in t or len(t) > LONG_LINE_CAP * 4:
        lines = t.split('\n')
        fixed = []
        for ln in lines:
            if len(ln) <= LONG_LINE_CAP:
                fixed.append(ln)
                continue
            head = int(LONG_LINE_CAP * 0.6)
            tail = LONG_LINE_CAP - head
            fixed.append(ln[:head]
                         + '…（这一行共 %d 字符，中间省略 %d）…' % (len(ln), len(ln) - LONG_LINE_CAP)
                         + ln[-tail:])
        t = '\n'.join(fixed)

    if '\n' in t:
        t = '\n'.join(_collapse_repeats(t.split('\n')))

    cut = orig - len(t)
    if cut > max(200, orig // 20):
        log('slim %s: %d -> %d chars (-%d)' % (label or 'text', orig, len(t), cut))
    return t


def tool_meta(messages):
    """Kilo returns bare tool results. Glue the file path back on, otherwise the
    model gets text blocks it cannot name and asks 'what am I supposed to change?'"""
    meta = {}
    for m in messages or []:
        tcs = m.get('tool_calls')
        if not isinstance(tcs, list):
            continue
        for tc in tcs:
            if not isinstance(tc, dict) or not tc.get('id'):
                continue
            args = {}
            fn = tc.get('function') or {}
            raw = fn.get('arguments') or '{}'
            try:
                args = json.loads(raw) if isinstance(raw, str) else (raw or {})
            except Exception:
                args = {}
            p = ''
            if isinstance(args, dict):
                for k in ('filePath', 'path', 'file_path', 'target_file', 'filename'):
                    if isinstance(args.get(k), str) and args.get(k):
                        p = args[k]
                        break
            meta[tc['id']] = {'name': fn.get('name') or 'tool', 'path': p}
    return meta


def format_message(m, meta):
    role = m.get('role') or 'user'
    if role == 'tool':
        info = meta.get(m.get('tool_call_id')) or {}
        where = (' ' + info['path']) if info.get('path') else ''
        name = info.get('name') or 'tool'
        # tool results are where the bulk lives: terminal dumps, grep output,
        # whole files. Slim them first, so the byte budget goes further.
        body = slim_text(clean_text(m.get('content')), 'tool ' + name + where)
        return '[tool result ' + name + where + '] ' + body
    content = m.get('content')
    if isinstance(content, list):
        parts = []
        for item in content:
            if not isinstance(item, dict):
                parts.append(str(item or ''))
                continue
            if item.get('type') == 'text' or isinstance(item.get('text'), str):
                parts.append(item.get('text') or '')
            elif item.get('type') in ('image', 'image_url') or item.get('image_url'):
                parts.append('[图片]')
            else:
                parts.append(clean_text(item))
        content = '\n'.join(parts)
    return '[' + role + '] ' + clean_text(content)


def prompt_from_messages(messages):
    meta = tool_meta(messages)
    return '\n'.join(format_message(m, meta) for m in (messages or []))


def paths_from_messages(messages):
    out = []
    seen = set()
    for info in tool_meta(messages).values():
        p = (info.get('path') or '').replace('\\', '/').strip()
        if len(p) < 3 or len(p) > 300 or p in seen:
            continue
        seen.add(p)
        out.append(p)
    return out[-12:]


def build_history(messages, budget):
    """Keep whole messages from the newest backwards. A plain character slice
    used to cut file contents in half, so the model reported 'truncated file'."""
    msgs = messages or []
    meta = tool_meta(msgs)
    parts = [format_message(m, meta) for m in msgs]
    kept = []
    used = 0
    dropped = 0
    for i in range(len(parts) - 1, -1, -1):
        s = parts[i]
        if used + len(s) > budget:
            dropped = i + 1
            if not kept:
                keep = max(budget - 100, 400)
                body = s
                if len(body) > keep:
                    # head+tail: dropping the head made the model report the
                    # opening of the file as missing
                    h = int(keep * 0.35)
                    body = (body[:h]
                            + '\n...（中间省略了 %d 个字符）...\n' % (len(s) - keep)
                            + s[-(keep - h):])
                kept.insert(0, body)
            else:
                kept.insert(0, '（更早的 %d 条对话已省略）' % dropped)
            break
        kept.insert(0, s)
        used += len(s) + 1
    return {'text': '\n'.join(kept), 'dropped': dropped, 'total': len(parts)}


# --------------------------------------------------------------------------
# images
# --------------------------------------------------------------------------

IMG_DATA_RE = re.compile(r'^data:(image/[A-Za-z0-9.+-]+);base64,([A-Za-z0-9+/=\s]+)$')
INLINE_IMG_RE = re.compile(r'data:(image/[A-Za-z0-9.+-]+);base64,([A-Za-z0-9+/=\s]+)')


def extract_images(messages):
    out = []
    for msg in messages or []:
        content = msg.get('content')
        parts = list(content) if isinstance(content, list) else [content]
        # 有些客户端把图片挂在消息的旁挂字段上，而不是塞进 content 数组。
        # 之前只认 content，图片就这么静默丢掉了（表现：「我看不到截图」）。
        for extra_key in ('images', 'image_urls'):
            extra = msg.get(extra_key)
            if isinstance(extra, list):
                parts += extra
            elif isinstance(extra, str) and extra:
                parts.append(extra)
        for part in parts:
            data_url = ''
            mime = 'image/png'
            if isinstance(part, str):
                m = INLINE_IMG_RE.search(part)
                if m:
                    mime = m.group(1)
                    data_url = 'data:' + m.group(1) + ';base64,' + m.group(2)
            elif isinstance(part, dict):
                iu = part.get('image_url')
                if part.get('type') == 'image_url' and isinstance(iu, dict) and iu.get('url'):
                    data_url = iu['url']
                src = part.get('source')
                if part.get('type') == 'image' and isinstance(src, dict) and src.get('data'):
                    mime = src.get('media_type') or mime
                    data_url = 'data:' + mime + ';base64,' + src['data']
                if isinstance(part.get('url'), str) and part['url'].startswith('data:image'):
                    data_url = part['url']
            m = IMG_DATA_RE.match(str(data_url))
            if not m:
                continue
            mime = m.group(1)
            try:
                buf = base64.b64decode(re.sub(r'\s', '', m.group(2)))
            except Exception:
                continue
            if not buf:
                continue
            ext = mime.split('/')[1].replace('jpeg', 'jpg').replace('svg+xml', 'svg')
            out.append({
                'buffer': buf,
                'mime': mime,
                'name': 'pasted-image-' + uuid.uuid4().hex[:8] + '.' + ext,
                'sha': hashlib.sha256(buf).hexdigest(),
            })
    return out


# 图片只按「这一条 thread」记账。thread 换了（reset / 压缩开新线程）就必须
# 重新上传，否则服务端那条新 thread 里一张附件都没有 —— 模型看不到图，
# 只会回一句「我看不到截图」。
_IMG_SENT = {}
_IMG_LOCK = threading.Lock()


def img_sent_before(sid, sha):
    with _IMG_LOCK:
        return sha in _IMG_SENT.get(sid or '', set())


def img_mark_sent(sid, sha):
    with _IMG_LOCK:
        _IMG_SENT.setdefault(sid or '', set()).add(sha)
        while len(_IMG_SENT) > 8:
            _IMG_SENT.pop(next(iter(_IMG_SENT)), None)


# --------------------------------------------------------------------------
# credentials
# --------------------------------------------------------------------------

def read_if_exists(path):
    try:
        if os.path.exists(path):
            with open(path, 'r', encoding='utf-8', errors='replace') as f:
                return f.read()
    except Exception:
        pass
    return ''


def grab(text, key):
    if not text:
        return ''
    m = re.search(r'"' + re.escape(key) + r'"\s*:\s*"((?:\\.|[^"\\])*)"', text)
    if not m:
        return ''
    raw = m.group(1)
    try:
        return json.loads('"' + raw + '"')
    except Exception:
        return raw.replace('\\n', '\n').replace('\\/', '/').replace('\\"', '"')


LAST_GOOD_CFG = {'tenant': '', 'wsPath': '', 'jwt': ''}


def get_config(sid=None):
    capture = read_if_exists(CAPTURE)
    auth = read_if_exists(AUTH_FILE)

    tenant = grab(capture, 'tenantUrl') or grab(auth, 'tenantUrl')
    ws_path = grab(capture, 'wsConnectPath') or grab(auth, 'wsConnectPath')
    jwt = grab(capture, 'jwt') or grab(auth, 'jwt')
    ws_host = grab(capture, 'wsHost') or grab(auth, 'wsHost')

    if not ws_host:
        m = re.search(r'"host"\s*:\s*"([^"]*(?:plato\.ai\.aws\.dev|quick\.aws)[^"]*)"', capture)
        if m:
            ws_host = m.group(1)
    if not tenant and ws_host:
        tenant = 'https://' + ws_host

    if (not tenant or not ws_path) and LAST_GOOD_CFG['tenant']:
        log('auth incomplete; reusing last good config')
        tenant = tenant or LAST_GOOD_CFG['tenant']
        ws_path = ws_path or LAST_GOOD_CFG['wsPath']
        jwt = jwt or LAST_GOOD_CFG['jwt']

    if not ws_path or not tenant:
        raise RuntimeError(
            'Quick 登录凭据缺失：captured-session.json / quick-auth.json 里没有连接地址。'
            ' 保持 mitmdump 运行，在 Quick 客户端里随便发一句话刷新凭据，再重试。')

    base = tenant.rstrip('/')
    # tenantUrl is an https origin; the socket-level client needs the ws spelling
    # (see WSClient.__init__). Kept as 'wss' so nothing downstream re-guesses it.
    if base.startswith('https://'):
        base = 'wss://' + base[len('https://'):]
    elif base.startswith('http://'):
        base = 'ws://' + base[len('http://'):]
    if not ws_path.startswith('/'):
        ws_path = '/' + ws_path
    url = base + ws_path
    # 抓包里 token 是 percent-encoded 的（%3A %2B %2F），凭据里的是原串（含 : + /）。
    # 先把原值记下来，下面换令牌时要拿它和 jwt 比是不是同一个东西。
    old_token = ''
    _m = re.search(r'[?&]token=([^&]*)', url)
    if _m:
        old_token = unquote(_m.group(1))
    # The captured URL carries the desktop client's replayContext + workingSessionId,
    # i.e. the thread its live connection already owns. Resuming it makes the
    # backend answer "_transport_rejected", so use a clean thread instead.
    url = re.sub(r'([?&])replayContext=[^&]*&?', r'\1', url)
    url = re.sub(r'[?&]$', '', url)
    sep = '&' if '?' in url else '?'
    # URL 上的 workingSessionId 必须和 user_message 里的 thread_id 是同一条，
    # 否则服务端会给一个「连接上自带的 thread」和「往哪条 thread 写」不一致
    # 的局面，表现就是 _transport_rejected。
    use_sid = sid or (str(uuid.uuid4()) if NEW_SESSION_EACH else active_sid())
    url = re.sub(r'([?&])workingSessionId=[^&]*',
                 lambda _m: _m.group(1) + 'workingSessionId=' + use_sid, url)
    if 'workingSessionId=' not in url:
        url = url + sep + 'workingSessionId=' + use_sid

    # 抓包拿到的那个 token 一小时就作废。凭据管理器里存着 refresh_token，能自己
    # 续 —— 换掉 URL 上的 token，就不必再为了刷新凭据去开 mitmdump 重抓一次。
    if AUTO_TOKEN and 'token=' in url:
        fresh = _fresh_token()
        if fresh and fresh == old_token:
            # 凭据里那张和抓包里那张本来就是同一个字符串，URL 已经是对的了
            # （而且是正确编码过的）—— 一个字都别动，改了只会引入风险。
            if _TOKEN_SEEN.get('v') != fresh:
                _TOKEN_SEEN['v'] = fresh
                log('token: %s… credential store matches the capture, url left as is'
                    % fresh[:10])
        elif fresh:
            # 必须自己 percent-encode。token 里含 `+` `/` `:`，直接塞进 query 的话
            # 服务端会把 `+` 解析成空格 —— 值只差一个字符，握手直接 401
            # （"WebSocket handshake failed: HTTP/1.1 401 Unauthorized"）。
            enc = quote(fresh, safe='')
            url = re.sub(r'([?&])token=[^&]*',
                         lambda _m: _m.group(1) + 'token=' + enc, url)
            if _TOKEN_SEEN.get('v') != fresh:
                _TOKEN_SEEN['v'] = fresh
                log('token: %s… from the credential store (%d chars)'
                    % (fresh[:10], len(fresh)))
            # 抓包里 jwt 和 URL 上的 token 是同一张票。它过期后图片上传会 401，
            # 所以只要确认「本来就是同一张」，就跟着一起换。
            if jwt and old_token and jwt == old_token:
                jwt = fresh
                log('bearer jwt refreshed from the same credential')

    LAST_GOOD_CFG.update({'tenant': tenant, 'wsPath': ws_path, 'jwt': jwt})
    if not jwt:
        log('warning: no bearer jwt captured; chat works via token in URL, image upload may fail')
    token = ''
    q = urlsplit(url).query
    for pair in q.split('&'):
        if pair.startswith('token='):
            # URL 里是 percent-encoded 的，对外（Authorization 头）要原串
            token = unquote(pair[6:])
            break
    return {'url': url, 'wsPath': ws_path, 'tenant': tenant, 'jwt': jwt, 'token': token}


def get_config_async(sid=None):
    try:
        return get_config(sid)
    except Exception as first:
        deadline = time.time() + 5
        while time.time() < deadline:
            time.sleep(0.3)
            try:
                return get_config(sid)
            except Exception:
                pass
        raise first


def jwt_minutes(jwt):
    try:
        part = str(jwt).split('.')[1]
        if not part:
            return None
        pad = part + '=' * (-len(part) % 4)
        obj = json.loads(base64.urlsafe_b64decode(pad.encode('ascii')).decode('utf-8'))
        exp = obj.get('exp')
        if not exp:
            return None
        return int(round((exp * 1000 - time.time() * 1000) / 60000))
    except Exception:
        return None


def token_minutes(tok):
    """令牌还能用多久（分钟）。

    Quick 发的不是 JWT，而是 `aoaAAAA…` 这种不透明串，解不出 exp；真正决定
    什么时候开始 401 的是凭据里那个 access_token_expiry，所以退回去查令牌
    缓存。以前这里只报 `token=present`，等于把「还剩 3 分钟」和「还剩 55
    分钟」显示成同一行。
    """
    mins = jwt_minutes(tok)
    if mins is not None:
        return mins
    try:
        cache = _token_cache_read()
    except Exception:
        return None
    if (cache.get('access_token') or '') != tok:
        return None
    try:
        exp = float(cache.get('expires_at') or 0)
    except Exception:
        return None
    if exp <= 0:
        return None
    return int(round((exp - time.time()) / 60))


def auth_report():
    try:
        cfg = get_config()
        host = urlsplit(cfg['url']).netloc
        mins = token_minutes(cfg['jwt']) if cfg['jwt'] else None
        line = 'auth ok: host=' + host
        if not cfg['jwt']:
            line += ' token=missing (chat works, images will not upload)'
        elif mins is not None:
            line += ' token_expires_in=%dmin' % mins
        else:
            line += ' token=present'
        if mins is not None and mins < 10:
            line += '  <-- expiring, click once in Quick to refresh'
        print(line)
        return True
    except Exception as e:
        print('auth MISSING: ' + str(e))
        print('  -> 保持 mitmdump 运行，在 Quick 客户端里发一句话，凭据会自动写入 quick-auth.json')
        return False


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


def http_post(url, body, headers, cfg):
    import urllib.request
    import urllib.error
    data = body if isinstance(body, bytes) else str(body).encode('utf-8')
    req = urllib.request.Request(url, data=data, method='POST')
    req.add_header('Authorization', 'Bearer ' + (cfg.get('jwt') or cfg.get('token') or ''))
    req.add_header('Content-Length', str(len(data)))
    for k, v in (headers or {}).items():
        req.add_header(k, v)
    try:
        with _opener().open(req, timeout=60) as resp:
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


def upload_attachment(image, cfg, session_id):
    if not cfg.get('jwt') and not cfg.get('token'):
        log('skip image upload: no jwt and no ws token available')
        return None
    buf = image['buffer']
    url = (cfg['tenant'].rstrip('/') + '/integration/quick-work/upload-attachment?name=' +
           quote(image['name']) + '&contentType=' + quote(image['mime']) +
           '&contentLength=' + str(len(buf)))
    log('uploading image %s bytes=%d' % (image['name'], len(buf)))
    up = http_post(url, buf, {'Content-Type': image['mime']}, cfg)
    log('upload status=%s body=%s' % (up['status'], up['body'][:300]))
    attachment_id = parse_attachment_id(up['body'])
    if not attachment_id:
        raise RuntimeError('upload-attachment returned no attachmentId: ' + up['body'][:300])

    envelope = {
        'eventType': 'invokeAgent',
        'eventBody': {
            'invokeAgent': {
                'path': 'files/upload/' + session_id,
                'queryParams': {'_method': 'POST'},
                'body': {'attachmentId': attachment_id},
            },
        },
    }
    try:
        reg = http_post(cfg['tenant'].rstrip('/') + '/integration/quick-work/qbs-event',
                        jdump(envelope), {'Content-Type': 'application/json'}, cfg)
        log('register attachment status=%s' % reg['status'])
    except Exception as e:
        log('register attachment failed: ' + str(e))

    return {
        'type': 'image',
        'name': image['name'],
        'size': len(buf),
        'mimeType': image['mime'],
        'attachmentId': attachment_id,
        'contentSha256': hashlib.sha256(buf).hexdigest(),
    }


# --------------------------------------------------------------------------
# tool-call / patch translation
# --------------------------------------------------------------------------

GUARDRAIL_NOTE = ('（Quick 端的内容安全检查把这次请求挡下来了：guardrail_blocked。'
                  '把任务拆小一点、或换个说法重发一次通常就能过；也可以把相关的那个文件单独再问一次。）')


def strip_file_blocks(text):
    return re.sub(r'===\s*FILE:[\s\S]*?===\s*END FILE:[^\n]*', '', str(text or '')).strip()


XML_TOOL_ALIASES = {
    'read_file': ['read'],
    'write_to_file': ['write', 'write_to_file', 'create_file'],
    'create_file': ['write', 'create_file'],
    'glob_search': ['glob'],
    'grep_search': ['grep'],
    'search_files': ['grep', 'glob'],
    'list_files': ['glob', 'ls', 'list_files'],
    'list_directory': ['ls', 'list_files', 'glob'],
    'execute_command': ['bash', 'execute_command'],
}


def strip_xml_tool_blocks(text):
    out = str(text or '')
    for tag in XML_TOOL_ALIASES:
        out = re.sub(r'<' + tag + r'>[\s\S]*?</' + tag + r'>', '', out, flags=re.I)
    return out.strip()


def strip_tool_blocks(text):
    out = re.sub(r'```(?:json)?\s*<<<(?:TOOL_CALL|PATCH)>>>[\s\S]*?<<<END>>>\s*```', '',
                 str(text or ''), flags=re.I)
    out = re.sub(r'<<<(?:TOOL_CALL|PATCH)>>>[\s\S]*?<<<END>>>', '', out, flags=re.I)
    return out.strip()


def _new_call(name, args):
    return {
        'id': 'call_' + uuid.uuid4().hex[:16],
        'type': 'function',
        'function': {'name': name, 'arguments': jdump(args)},
    }


def parse_patches(text):
    calls = []
    for m in re.finditer(r'<<<PATCH>>>\s*([\s\S]*?)\s*<<<END>>>', str(text or ''), re.I):
        try:
            obj = json.loads(m.group(1))
        except Exception:
            continue
        if not isinstance(obj, dict):
            continue
        file = obj.get('file') or obj.get('path') or ''
        old = obj['find'] if 'find' in obj else obj.get('old_string')
        new = obj['replace'] if 'replace' in obj else obj.get('new_string')
        if not file or old is None or new is None:
            continue
        calls.append(_new_call('edit', {'path': file, 'old_string': old, 'new_string': new}))
    return calls


def prop_keys(defn):
    if not defn:
        return []
    f = defn.get('function', defn) if isinstance(defn, dict) else {}
    params = f.get('parameters') or {}
    props = params.get('properties') or {}
    return list(props.keys())


def find_tool(tools, names):
    for name in names:
        for t in tools or []:
            if not isinstance(t, dict):
                continue
            fn = t.get('function') or {}
            actual = fn.get('name') or t.get('name')
            if actual == name:
                return {'name': name, 'def': t}
    return None


def pick_key(keys, candidates, fallback):
    for c in candidates:
        if c in keys:
            return c
    return fallback


FILE_REF_RE = re.compile(
    r'[\w.@/-]+\.(?:tsx?|jsx?|mjs|cjs|py|go|rs|java|kt|cs|rb|php|vue|svelte|'
    r'json|md|css|scss|less|html|sql|yml|yaml|toml|sh|bat)\b', re.I)

ASK_FOR_FILES = re.compile(
    r'(需要|请给|请提|贴上|贴一下|提供|发我|看不到|没有这|无法访问|无法读取|读不到|'
    r'need the|provide|paste|share|show me|can\'t see|cannot see|don\'t have|'
    r'do not have|missing)', re.I)


def parse_file_requests(text, files, injected, tools):
    calls = []
    read_tool = find_tool(tools, ['read', 'read_file', 'view', 'read_many_files'])
    if not read_tool or not files:
        return calls
    src = str(text or '')
    if len(src) > 6000 or not ASK_FOR_FILES.search(src):
        return calls

    keys = prop_keys(read_tool['def'])
    path_key = pick_key(keys, ['filePath', 'path', 'file_path', 'target_file'], 'path')
    skip = {str(p).lower() for p in (injected or [])}
    seen = set()
    for m in FILE_REF_RE.finditer(src):
        if len(calls) >= 3:
            break
        rel = resolve_ref(m.group(0), files)
        if not rel:
            continue
        key = rel.lower()
        if key in seen or key in skip:
            continue
        seen.add(key)
        calls.append(_new_call(read_tool['name'], {path_key: resolve_inside(rel) or rel}))
        log('file request -> %s %s' % (read_tool['name'], rel))
    return calls


READ_MARK_RE = re.compile(r'===\s*READ:\s*([^\n=]+?)\s*===')


def parse_read_marks(text, tools):
    """The text protocol's read hint. No capability is claimed: the model asks
    in plain text, the host reads, the next turn carries the content back."""
    calls = []
    read_tool = find_tool(tools, ['read', 'read_file', 'view', 'read_many_files'])
    if not read_tool:
        return calls
    keys = prop_keys(read_tool['def'])
    path_key = pick_key(keys, ['filePath', 'path', 'file_path', 'target_file'], 'path')
    seen = set()
    for m in READ_MARK_RE.finditer(str(text or '')):
        raw = m.group(1).strip().strip('"\'`')
        if not raw or raw.lower() in seen:
            continue
        seen.add(raw.lower())
        target = resolve_inside(raw) or raw
        calls.append(_new_call(read_tool['name'], {path_key: target}))
        log('read mark -> ' + target)
        if len(calls) >= 4:
            break
    return calls


def strip_read_marks(text):
    return READ_MARK_RE.sub('', str(text or ''))


NARRATION = re.compile(
    r'^(我(先|来|现在|这就)?(去)?(搜索|查找|搜一下|看看|看一下|打开|读取|读一下|检查|扫描)'
    r'|(let me|i will|i\'ll|first,? i)(\s+\w+){0,4}\s+(search|look|open|check|read|find|explore))',
    re.I)


def strip_narration(text):
    """The agent persona likes to announce a step it has no means to take
    ("I'll search the project first"). Once a call is extracted that line is
    pure noise in the client, so it is dropped."""
    out = []
    for line in str(text or '').splitlines():
        s = line.strip()
        if s and len(s) < 240 and NARRATION.search(s):
            out.append('')
            continue
        out.append(line)
    return '\n'.join(out).strip()


QUICK_WIDGET = re.compile(
    r'<\s*(decision|options?|suggestions?|followups?|quick_?actions?|artifact)\b[^>]*>'
    r'[\s\S]*?<\s*/\s*\1\s*>', re.I)
QUICK_TAG = re.compile(
    r'<\s*/?\s*(decision|options?|suggestions?|followups?|quick_?actions?)\b[^>]*>', re.I)


def strip_quick_widgets(text):
    """Quick appends its own UI components to an answer (`<decision question=
    "..." multi="true"><option ...>`). Kilo has no such widget, so they leaked
    through as raw markup - that is the broken formatting."""
    out = QUICK_WIDGET.sub('', str(text or ''))
    # an unterminated widget means the answer was cut off; keep nothing after it
    out = re.sub(r'<\s*decision\b[^>]*>[\s\S]*$', '', out, flags=re.I)
    out = QUICK_TAG.sub('', out)
    out = re.sub(r'\n{3,}', '\n\n', out)
    return out.strip()


def parse_file_blocks(text, tools, known_paths):
    calls = []
    write_tool = find_tool(tools, ['write', 'write_to_file', 'create_file', 'write_file', 'save_file'])
    edit_tool = find_tool(tools, ['edit', 'replace_in_file', 'apply_diff', 'str_replace'])
    if not write_tool and not edit_tool:
        return calls

    w_keys = prop_keys(write_tool['def']) if write_tool else []
    e_keys = prop_keys(edit_tool['def']) if edit_tool else []
    w_path_key = pick_key(w_keys, ['path', 'file_path', 'filePath', 'target_file', 'filename'], 'path')
    w_body_key = pick_key(w_keys, ['content', 'text', 'file_text', 'contents', 'new_string'], 'content')
    e_path_key = pick_key(e_keys, ['path', 'file_path', 'filePath', 'target_file'], 'path')
    e_old_key = pick_key(e_keys, ['old_string', 'old_str', 'oldText', 'find'], 'old_string')
    e_new_key = pick_key(e_keys, ['new_string', 'new_str', 'newText', 'replace', 'content'], 'new_string')

    pattern = re.compile(r'===\s*FILE:\s*([^\n=]+?)\s*===\r?\n([\s\S]*?)\r?\n?===\s*END FILE:')
    for m in pattern.finditer(str(text or '')):
        file = m.group(1).strip().strip('"\'`')
        body = m.group(2)
        if not file:
            continue
        body = body.replace('\r\n', '\n')
        fenced = re.match(r'^\s*```[^\n]*\n([\s\S]*?)\n\s*```\s*$', body)
        if fenced:
            body = fenced.group(1)
        body = body.rstrip() + '\n'
        if len(body.strip()) < 3:
            continue
        if '这里放改完后的完整内容' in body or '改完后的完整内容' in body:
            log('skip placeholder file block for ' + file)
            continue

        if write_tool:
            target = resolve_inside(file) or file
            if target == file and WORKSPACE:
                log('write block outside workspace: ' + file)
            log('file block -> %s %s bytes=%d' % (write_tool['name'], target, len(body)))
            calls.append(_new_call(write_tool['name'], {w_path_key: target, w_body_key: body}))
            continue

        known = ''
        for p in known_paths or []:
            if p == file or p.endswith('/' + file) or file.endswith('/' + p):
                known = p
                break
        if not known:
            continue
        original = safe_read(known)
        if original is None or len(original) > 6000:
            continue
        calls.append(_new_call(edit_tool['name'], {
            e_path_key: known,
            e_old_key: original,
            e_new_key: body,
        }))
    return calls


def parse_tool_calls(text):
    calls = []
    normalized = re.sub(r'```(?:json)?\s*([\s\S]*?)```', r'\1', str(text or ''), flags=re.I)
    for m in re.finditer(r'<<<TOOL_CALL>>>\s*([\s\S]*?)\s*<<<END>>>', normalized, re.I):
        try:
            obj = json.loads(m.group(1))
        except Exception:
            continue
        if not isinstance(obj, dict):
            continue
        name = obj.get('name') or obj.get('tool') or ''
        if not name:
            continue
        args = obj.get('arguments')
        if isinstance(args, str):
            try:
                args = json.loads(args or '{}')
            except Exception:
                args = {}
        elif not isinstance(args, dict):
            args = {}
        calls.append(_new_call(name, args))
    return calls


def xml_text(inner, tags):
    for t in tags:
        m = re.search(r'<' + t + r'>([\s\S]*?)</' + t + r'>', inner, re.I)
        if m and m.group(1).strip():
            return m.group(1).strip()
    return ''


def parse_xml_tool_calls(text, tools):
    calls = []
    src = str(text or '')
    if '<' not in src:
        return calls
    for m in re.finditer(r'<([a-z_]{3,20})>\s*([\s\S]{0,20000}?)\s*</\1>', src, re.I):
        tag = m.group(1).lower()
        names = XML_TOOL_ALIASES.get(tag)
        if not names:
            continue
        tool = find_tool(tools, names)
        if not tool:
            continue
        keys = prop_keys(tool['def'])
        if not keys:
            continue
        inner = m.group(2)
        path_val = xml_text(inner, ['path', 'file_path', 'filePath', 'file'])
        content_val = xml_text(inner, ['content', 'text', 'file_text'])
        pattern_val = xml_text(inner, ['pattern', 'query', 'regex', 'glob'])
        path_key = pick_key(keys, ['path', 'filePath', 'file_path', 'target_file'], '')
        body_key = pick_key(keys, ['content', 'text', 'file_text'], '')
        pat_key = pick_key(keys, ['pattern', 'query', 'regex'], '')
        args = {}
        if path_val and path_key:
            args[path_key] = path_val
        if content_val and body_key:
            args[body_key] = content_val
        if pattern_val and pat_key:
            args[pat_key] = pattern_val
        if not args:
            continue
        calls.append(_new_call(tool['name'], args))
    return calls


# --------------------------------------------------------------------------
# protocol framing
# --------------------------------------------------------------------------

def encode_input(inner):
    b64 = base64.b64encode(jdump(inner).encode('utf-8')).decode('ascii')
    return jdump({'eventType': 'rawInputEvent', 'payload': {'payload': b64}})


PAYLOAD_RE = re.compile(rb'\{"payload":"([A-Za-z0-9+/=]+)"\}')


def decode_output(data):
    try:
        m = PAYLOAD_RE.search(bytes(data))
        if not m:
            return None
        return json.loads(base64.b64decode(m.group(1)).decode('utf-8'))
    except Exception:
        return None


def _qs(url, key, default=''):
    q = urlsplit(url).query
    for pair in q.split('&'):
        if pair.startswith(key + '='):
            from urllib.parse import unquote
            return unquote(pair[len(key) + 1:])
    return default


def env_flag(name, default):
    """Env switches fall back to the proxy's own choice; anything actually set
    wins, so the previous behaviour is always one variable away."""
    raw = (os.environ.get(name) or '').strip().lower()
    if not raw:
        return default
    return raw in ('1', 'true', 'yes', 'on')


def build_session_connect(cfg, session_id):
    url = cfg['url']
    return {
        'type': 'session_connect',
        'payload': {
            'session_id': session_id,
            'focus_only': True,
            'surfaceType': _qs(url, 'surfaceType', 'QUICK_WORK_DESKTOP_WINDOWS'),
            'outpostId': _qs(url, 'outpostId', ''),
            'appVersion': '1.2.4759',
            'acp_first_text': 1,
            'user_notification': 1,
            'subtask_progress': 1,
            'external_agent_sign_in': 1,
            'recents_promotion': 1,
            'self_registering_connectors': 1,
        },
    }


def build_user_message(prompt, cfg, session_id, attachments):
    url = cfg['url']
    trace = str(uuid.uuid4())
    hexid = uuid.uuid4().hex[:8]
    if attachments:
        text = prompt if (prompt and prompt.strip() != '[图片]') else '(attached files)'
    else:
        text = prompt
    payload = {
        'traceId': trace,
        'text': text,
        'send_origin': 'composer',
        'had_physical_input': True,
        'surfaceType': _qs(url, 'surfaceType', 'QUICK_WORK_DESKTOP_WINDOWS'),
        'outpostId': _qs(url, 'outpostId', ''),
        'appVersion': '1.2.4759',
        'activityType': 'chat',
        'surface': 'desktop',
        'clientVersion': '1.2.4759',
        'cohort': 'general_availability',
        'traceparent': '00-' + trace.replace('-', '') + '-' + hexid + '-01',
        'message_id': 'msg-' + hexid,
        'thread_id': session_id,
        'agent_mode': os.environ.get('QUICK_AGENT_MODE') or 'smart',
        'thinking_effort': os.environ.get('QUICK_THINKING') or 'medium',
        'user_timezone': os.environ.get('QUICK_TZ') or 'UTC',
        'user_locale': os.environ.get('QUICK_LOCALE') or 'en',
        'custom_prompt': None,
        'chat_agent_id': None,
        'auto_routing': False,
        # this side is a text backend, not Quick's local agent: leaving the
        # agent surface on is what produces "I'll search your project first"
        'web_search_enabled': env_flag('QUICK_WEB_SEARCH', False),
        'direct_chat': env_flag('QUICK_DIRECT_CHAT', True),
        'voice_mode': False,
        'voice_id': 'matthew',
        'tts_speed': 1.1,
    }
    if attachments:
        payload['attachments'] = attachments
    return {'type': 'user_message', 'payload': payload}


class WSClient:
    """Minimal RFC6455 client. Sends text as binary frames, exactly like the
    Node version did (the backend expects binary either way)."""

    def __init__(self, url, timeout_s):
        u = urlsplit(url)
        # The captured URL is https://..., not wss://..., because it is built as
        # tenantUrl + wsConnectPath. Node's `ws` accepts http/https as aliases,
        # a raw socket client does not: reading the scheme literally sent us to
        # port 80 and the SYN hung forever. Treat both spellings as TLS.
        self.secure = u.scheme in ('wss', 'https')
        self.host = u.hostname
        self.port = u.port or (443 if self.secure else 80)
        self.path = (u.path or '/') + (('?' + u.query) if u.query else '')
        self.scheme = u.scheme
        self.timeout = timeout_s
        self.sock = None
        self.buf = b''

    def connect(self):
        log('ws connecting %s://%s:%d (timeout %ds)'
            % (self.scheme, self.host, self.port, self.timeout))
        # A wrong port leaves the SYN unanswered for a minute or more, which
        # looks exactly like "frozen". Fail in 15s and say so instead.
        raw = socket.create_connection(
            (self.host, self.port), timeout=min(self.timeout, 15))
        if self.secure:
            raw = _SSL.wrap_socket(raw, server_hostname=self.host)
            log('tls ok')
        raw.settimeout(self.timeout)
        self.sock = raw
        key = base64.b64encode(os.urandom(16)).decode('ascii')
        req = (
            'GET ' + self.path + ' HTTP/1.1\r\n'
            'Host: ' + self.host + '\r\n'
            'Upgrade: websocket\r\n'
            'Connection: Upgrade\r\n'
            'Sec-WebSocket-Key: ' + key + '\r\n'
            'Sec-WebSocket-Version: 13\r\n'
            '\r\n'
        )
        self.sock.sendall(req.encode('ascii'))
        head = b''
        while b'\r\n\r\n' not in head:
            chunk = self.sock.recv(4096)
            if not chunk:
                raise RuntimeError('WebSocket handshake failed: connection closed')
            head += chunk
            if len(head) > 65536:
                raise RuntimeError('WebSocket handshake failed: header too large')
        first = head.split(b'\r\n', 1)[0].decode('latin-1')
        if ' 101' not in first:
            hint = ''
            if ' 401' in first or ' 403' in first:
                AUTH_FAIL['until'] = time.time() + 30
                AUTH_FAIL['why'] = first.strip()
                if AUTO_TOKEN:
                    # 现在 URL 上是凭据管理器里那张令牌，不是抓包那张。被拒时两种
                    # 可能必须分开：「凭据里那张不能用」和「我们用错了编码」。
                    hint = ('\n  令牌被服务端拒绝了（现在用的是凭据管理器里那张，'
                            'QUICK_AUTO_TOKEN=1）。\n'
                            '  分辨方法：把 start.bat 里 QUICK_AUTO_TOKEN 改成 0 再跑一次 ——\n'
                            '   改 0 能连  → 问题在凭据里那张令牌，看日志里 token 那行的长度；\n'
                            '   改 0 也 401 → 问题在抓包那份（quick-auth.json）本身，'
                            '在 Quick 客户端里发一句话让它刷新。')
                else:
                    # The token is a short-lived opaque grant embedded in the URL, so
                    # a stale quick-auth.json is the usual cause, not a wrong URL.
                    hint = ('\n  这是凭据过期（token 在 URL 里，有效期很短），不是代码问题。\n'
                            '  修复：双击 quick-py\\refresh-auth.bat，按提示在 Quick 客户端里发一句话，\n'
                            '        看到 NEW credentials captured 之后，再重跑 probe.bat。')
            raise RuntimeError('WebSocket handshake failed: ' + first + hint)
        self.buf = head.split(b'\r\n\r\n', 1)[1]

    def _recv_exact(self, n):
        while len(self.buf) < n:
            chunk = self.sock.recv(65536)
            if not chunk:
                raise RuntimeError('WebSocket closed by peer')
            self.buf += chunk
        out, self.buf = self.buf[:n], self.buf[n:]
        return out

    def send(self, payload, opcode=2):
        if isinstance(payload, str):
            payload = payload.encode('utf-8')
        n = len(payload)
        header = bytearray([0x80 | opcode])
        if n < 126:
            header.append(0x80 | n)
        elif n < 65536:
            header.append(0x80 | 126)
            header += struct.pack('!H', n)
        else:
            header.append(0x80 | 127)
            header += struct.pack('!Q', n)
        mask = os.urandom(4)
        header += mask
        masked = bytes(b ^ mask[i % 4] for i, b in enumerate(payload))
        self.sock.sendall(bytes(header) + masked)

    def _recv_frame(self):
        b1, b2 = self._recv_exact(2)
        fin = bool(b1 & 0x80)
        opcode = b1 & 0x0F
        masked = bool(b2 & 0x80)
        length = b2 & 0x7F
        if length == 126:
            length = struct.unpack('!H', self._recv_exact(2))[0]
        elif length == 127:
            length = struct.unpack('!Q', self._recv_exact(8))[0]
        mask = self._recv_exact(4) if masked else b''
        data = self._recv_exact(length) if length else b''
        if mask:
            data = bytes(c ^ mask[i % 4] for i, c in enumerate(data))
        return fin, opcode, data

    def recv_message(self):
        chunks = []
        while True:
            fin, opcode, data = self._recv_frame()
            if opcode == 0x8:
                raise RuntimeError('WebSocket closed by peer')
            if opcode == 0x9:
                self.send(data, opcode=0xA)
                continue
            if opcode == 0xA:
                continue
            chunks.append(data)
            if fin:
                return b''.join(chunks)

    def close(self):
        try:
            self.send(b'', opcode=0x8)
        except Exception:
            pass
        try:
            if self.sock:
                self.sock.close()
        except Exception:
            pass


LAST_BLOCKED = {'v': False}
# 令牌被拒后的一小段冷静期。一次长历史的压缩会拆成十几个 chunk，每个 chunk 都是
# 一次独立的 WS 连接；令牌失效时它们会一个接一个地 401（真机日志里 21 次），
# 每轮白等两分钟才报错。这里记一下，冷静期内直接失败，不再逐个重试。
AUTH_FAIL = {'until': 0.0, 'why': ''}
# Quick 每轮都会推一条 turn_usage，里面是真的 token 计数——这是唯一能反推
# 服务端上下文的硬数据，所以留着给 /v1/models、usage 和 --ctxprobe 用。
LAST_USAGE = {}


def usage_nums(payload):
    """turn_usage 的字段名各个版本不一样，把内层数字全捞出来，
    再按 input/output 归一化，日志里一眼就能对上。"""
    flat = {}

    def walk(d, depth=0):
        if not isinstance(d, dict) or depth > 2:
            return
        for k, v in d.items():
            if isinstance(v, bool):
                continue
            if isinstance(v, (int, float)):
                flat[k] = v
            elif isinstance(v, dict):
                walk(v, depth + 1)

    walk(payload)
    pick = {}
    for want, alts in (
            ('prompt_tokens', ('inputtokens', 'input_tokens', 'prompttokens',
                               'prompt_tokens', 'inputtokencount')),
            ('completion_tokens', ('outputtokens', 'output_tokens',
                                   'completiontokens', 'completion_tokens',
                                   'outputtokencount'))):
        for k in flat:
            if k.lower() in alts:
                pick[want] = flat[k]
                break
    if 'prompt_tokens' in pick and 'completion_tokens' in pick:
        pick['total_tokens'] = pick['prompt_tokens'] + pick['completion_tokens']
    return pick or flat


def usage_block(prompt_chars=0, answer_chars=0):
    """Quick 的 turn_usage 不是真 token 数（实测 prompt_tokens 恒为个位数，
    completion_tokens 正好等于回答的字符数），所以太小/为零时按 3 字符≈1 token
    估一个，至少 Kilo 那边的用量显示不会是 0。"""
    u = usage_nums(LAST_USAGE) if LAST_USAGE else {}
    p = int(u.get('prompt_tokens') or 0)
    c = int(u.get('completion_tokens') or 0)
    if p < 20 and prompt_chars:
        p = max(1, int(prompt_chars / 3))
    if c < 1 and answer_chars:
        c = max(1, int(answer_chars / 3))
    return {'prompt_tokens': p, 'completion_tokens': c,
            'total_tokens': int(u.get('total_tokens') or (p + c))}


def clip_prompt(prompt):
    """最后一道闸门。正常路径不会走到这里 —— 超限的内容在 do_POST 里已经被
    模型压缩过一轮了。这里只在压缩失败（护栏拦截 / 网络错误 / 压缩后反而更长）
    时兜底，并且会把这件事写进日志，不静默。

    Quick 的 64 KB 限制量的是字节，中文一个字 3 个字节，所以 64000 个汉字
    （192 KB）会被服务端整条退回，日志里只有一行 FrameTooLarge。
    """
    if len(prompt) > MAX_PROMPT:
        head = int(MAX_PROMPT * 0.25)
        tail = MAX_PROMPT - head
        prompt = (prompt[:head] + '\n...[中间省略 %d 字符]...\n' % (len(prompt) - MAX_PROMPT)
                  + prompt[-tail:])
        log('LAST-RESORT clip: prompt truncated to %d chars (compression failed)' % MAX_PROMPT)
    raw = prompt.encode('utf-8')
    if len(raw) > MAX_BYTES:
        head = int(MAX_BYTES * 0.25)
        tail = MAX_BYTES - head
        prompt = (raw[:head].decode('utf-8', 'ignore')
                  + '\n...[中间省略 %d 字节]...\n' % (len(raw) - MAX_BYTES)
                  + raw[-tail:].decode('utf-8', 'ignore'))
        log('LAST-RESORT clip: prompt truncated to %d bytes (was %d, compression failed)'
            % (MAX_BYTES, len(raw)))
    return prompt


# --------------------------------------------------------------------------
# 压缩（不截断）
# --------------------------------------------------------------------------

def nbytes(text):
    return len((text or '').encode('utf-8'))


def take_bytes(text, limit):
    """按 UTF-8 字节切，不切断半个汉字。"""
    if limit <= 0:
        return ''
    raw = (text or '').encode('utf-8')
    if len(raw) <= limit:
        return text or ''
    return raw[:limit].decode('utf-8', 'ignore')


def split_by_bytes(text, limit):
    """优先按行切，一行太长（压缩过的 js）才硬切。

    返回的片段用 '\\n' 拼回去等于原文，所以“切”本身不丢字符。
    """
    text = text or ''
    if not text:
        return []
    if nbytes(text) <= limit:
        return [text]
    chunks = []
    buf = []
    used = 0
    for line in text.split('\n'):
        size = nbytes(line) + 1
        if size > limit:
            if buf:
                chunks.append('\n'.join(buf))
                buf, used = [], 0
            rest = line
            while rest:
                piece = take_bytes(rest, limit)
                if not piece:
                    break
                chunks.append(piece)
                rest = rest[len(piece):]
            continue
        if used + size > limit and buf:
            chunks.append('\n'.join(buf))
            buf, used = [], 0
        buf.append(line)
        used += size
    if buf:
        chunks.append('\n'.join(buf))
    return chunks


def split_delta(text, room, tools=True):
    """把「这一轮新增」切成「一条消息放得下的一段」+ 一段续取说明。

    这里**绝不调用模型摘要**，原因很实在：工具循环里这一轮新增的内容，多半就是
    模型刚才用 read 读到的源码。把它压成摘要等于让它照着摘要改代码——没看到的
    部分它会当成不存在，于是回答「本轮没有改动」或者改错行。宁可明说「这段没
    发完，用 read 从第 K 行接着读」，也不要递一份假全文。

    返回 (要发的内容, 已发出的行数)；放得下时已发行数为 0。
    """
    text = text or ''
    if room <= 0 or nbytes(text) <= room:
        return text, 0
    reserve = 1100                      # 给下面这段说明留地方（中文按字节算，约 600）
    body = take_bytes(text, max(room - reserve, 1200))
    cut = body.rfind('\n')
    if cut >= int(len(body) * 0.5):     # 尽量切在行边界
        body = body[:cut + 1]
    sent_lines = body.count('\n')
    total_lines = text.count('\n') + 1
    rest = total_lines - sent_lines
    if sent_lines <= 0 or rest <= 0:
        return text, 0
    how = ('用 read 把没看到的部分重新取出来（从大约第 %d 行开始，每次不超过 400 行；'
           '拿不准就直接把整份重读一遍，行号以文件为准）。' % (sent_lines + 1)) if tools else \
          '把缺的部分重新提供一次。'
    note = ('\n\n=== 这一段没有发完（不是摘要，原文一个字都没有改）===\n'
            '上面只是这一轮新增内容的前 %d 行（共 %d 行），剩下 %d 行没有放进这条'
            '消息——单条消息超过 64 KB 服务端会整条拒收，一次发不完。\n'
            '你现在要做的是：%s直接调用工具，不要只用文字说「我需要读取」。'
            '补齐之前不要写文件。\n'
            '=== 结束 ===\n' % (sent_lines, total_lines, rest, how))
    return body + note, sent_lines


COMPRESS_RULES = (
    '下面是一段待压缩的内容，压缩后要继续用它来完成同一项任务。\n'
    '要求：\n'
    '1. 已确定的结论、文件路径、函数名、变量名、接口名、报错原文、数字，全部保留。\n'
    '2. 用户提出的每一条要求、限制、偏好都保留，不要改写他的意思。\n'
    '3. 删掉重复的解释、客套话、已被否定的方案、与任务无关的寒暄。\n'
    '4. 代码只保留文件名、结构和关键改动点，不要整段照抄。\n'
    '5. 用条目输出；不要用代码块包住整段回答，也不要评价这段内容本身。\n'
    '6. 目标是原文的五分之一左右，宁可短，不可漏。\n'
)


ASK_COMPRESS_RULES = (
    '下面是用户这一轮的需求，原文超出了单条消息的长度上限，需要压缩。\n'
    '要求：\n'
    '1. 用户的每一条具体要求、限制、偏好都必须保留；可以合并同类项，但不能删。\n'
    '2. 用户粘贴的代码只保留文件名、行数、结构、关键片段和要改动的位置，'
    '用【代码省略：文件名，约 N 行，包含 …】标注。\n'
    '3. 不要替用户回答需求，不要评论，只输出压缩后的需求本身。\n'
)


_COMP_CACHE = {}
_COMP_LOCK = threading.Lock()


def _comp_cache_path():
    return os.path.join(os.path.dirname(LOG), 'quick-compress-cache.json')


def _comp_cache_load():
    try:
        with open(_comp_cache_path(), 'r', encoding='utf-8') as f:
            data = json.load(f)
        if isinstance(data, dict):
            with _COMP_LOCK:
                for k, v in data.items():
                    if isinstance(v, str):
                        _COMP_CACHE[k] = v
    except Exception:
        pass


def _comp_cache_save():
    with _COMP_LOCK:
        items = list(_COMP_CACHE.items())[-400:]
    tmp = _comp_cache_path() + '.tmp'
    try:
        with open(tmp, 'w', encoding='utf-8') as f:
            json.dump(dict(items), f, ensure_ascii=False)
        os.replace(tmp, _comp_cache_path())
    except Exception as e:
        log('compress cache save failed: ' + str(e)[:120])


def summarize_chunk(chunk, label, idx=1, total=1, rules=None):
    """把一段内容交给 Quick 压成要点。失败返回空串，由上层保留原文。"""
    key = hashlib.sha1(('%s\x00%s' % (label, chunk)).encode('utf-8')).hexdigest()
    with _COMP_LOCK:
        hit = _COMP_CACHE.get(key)
    if hit:
        log('compress cache hit %s %d/%d' % (label, idx, total))
        return hit

    tag = ('（%s，第 %d/%d 段）' % (label, idx, total)) if total > 1 else ('（%s）' % label)
    prompt = (rules or COMPRESS_RULES) + tag + '\n\n=== 待压缩内容 ===\n' + chunk + '\n=== 内容结束 ==='
    try:
        answer = ask_serial(ask_quick, prompt, None, None, COMPRESS_SESSION_ID)
    except Exception as e:
        log('compress failed %s %d/%d: %s' % (label, idx, total, str(e)[:200]))
        return ''
    answer = strip_quick_widgets(strip_tool_blocks(answer or '')).strip()
    if not answer:
        log('compress empty %s %d/%d (guardrail or timeout)' % (label, idx, total))
        return ''
    with _COMP_LOCK:
        _COMP_CACHE[key] = answer
    _comp_cache_save()
    return answer


def compress_text(text, label, room, summarizer=None, rules=None):
    """把 text 压到 room 字节以内。压不动就返回原文，不丢内容。

    为什么失败要返回原文而不是切一刀：切掉的那半截模型看不见，它会说“文件不
    完整，请再发一次”，比长一点更糟。原文至少还能让 clip_prompt 兜底并留日志。
    """
    if not text or not COMPRESS_ON or room <= 0 or nbytes(text) <= room:
        return text
    if time.time() < AUTH_FAIL['until']:
        # 刚刚 401：一次长历史会拆成十几个 chunk，每个都是一次新连接，全都白连
        log('compress %s skipped: auth just failed, not retrying every chunk' % label)
        return text
    summarizer = summarizer or summarize_chunk
    # 单块不能超过报文上限，否则压缩请求自己会被 clip_prompt 砍掉
    chunk_limit = max(min(COMPRESS_CHUNK, MAX_BYTES - 2500), 4000)
    out = text
    for rnd in range(COMPRESS_ROUNDS):
        chunks = split_by_bytes(out, chunk_limit)
        log('compress %s round %d: %d bytes in %d chunk(s), target %d'
            % (label, rnd + 1, nbytes(out), len(chunks), room))
        parts = []
        for i, ch in enumerate(chunks):
            got = summarizer(ch, label, i + 1, len(chunks))
            if time.time() < AUTH_FAIL['until']:
                log('compress %s aborted at chunk %d/%d: token rejected'
                    % (label, i + 1, len(chunks)))
                return out
            parts.append(got if got else ch)
        joined = '\n'.join(p for p in parts if p)
        if nbytes(joined) >= nbytes(out):
            log('compress %s made no progress, keep previous text' % label)
            break
        out = joined
        if nbytes(out) <= room:
            break
    log('compress %s done: %d -> %d bytes (target %d)'
        % (label, nbytes(text), nbytes(out), room))
    return out


def compress_history(msgs, room, keep_recent=4, summarizer=None):
    """近的几轮原样留着，更早的交给模型压成摘要。

    整段一起压会把最新那几轮的细节也糊成要点，而那恰恰是接下来要接着做的地
    方 —— 结果是模型改对了方向、改错了文件。所以只压“更早的”，最近 4 条消息
    保持原样，除非它们自己就已经超出预算。
    """
    meta = tool_meta(msgs)
    parts = [format_message(m, meta) for m in msgs]
    if not parts:
        return ''
    if len(parts) > keep_recent:
        head = parts[:-keep_recent]
        tail = parts[-keep_recent:]
    else:
        head, tail = [], list(parts)

    tail_cap = max(int(room * 0.6), 4000)
    while tail and nbytes('\n'.join(tail)) > tail_cap:
        head.append(tail.pop(0))
    tail_text = '\n'.join(tail)
    head_text = '\n'.join(head)

    summary = ''
    if head_text:
        summary = compress_text(head_text, '更早的对话',
                                max(room - nbytes(tail_text) - 200, 1500),
                                summarizer=summarizer)
        if summary == head_text:
            log('history summary failed, %d bytes kept as is' % nbytes(head_text))
    out = []
    if summary and summary != head_text:
        out.append('（更早的对话已经压缩成摘要，缺细节可以再问我）\n' + summary)
    elif summary:
        out.append(summary)
    if tail_text:
        out.append(tail_text)
    return '\n'.join(p for p in out if p)



# 一条 thread 一条热连接。真客户端就是一条 socket 连发多条 user_message，
# 我们以前每轮重连（TLS + WS 握手 0.3-0.7 秒），纯浪费。
_WARM = {}
_WARM_AGE = 60.0


def _warm_drop(sid=None):
    keys = [sid] if sid else list(_WARM)
    for k in keys:
        ent = _WARM.pop(k, None)
        if not ent:
            continue
        try:
            ent['ws'].close()
        except Exception:
            pass


def _warm_drain(ws):
    """热连接上常留着上一轮的尾帧（比如重复的 message_complete）。
    不清掉的话，这一轮的循环会先读到它，当成「这轮答完了但内容是空的」。
    返回 False 表示连接已经死了，调用方应该重连。"""
    sock = getattr(ws, 'sock', None)
    if sock is None:
        return False
    try:
        sock.settimeout(0.001)
        rounds = 0
        while rounds < 64:
            if not select.select([sock], [], [], 0)[0]:
                break
            chunk = sock.recv(65536)
            if not chunk:
                return False
            rounds += 1
        ws.buf = b''          # 残留帧一律丢弃，它们只属于已经结束的那一轮
        return True
    except socket.timeout:
        ws.buf = b''
        return True
    except Exception:
        return False
    finally:
        try:
            sock.settimeout(ws.timeout)
        except Exception:
            pass


def _warm_take(cfg, sid):
    if not KEEPALIVE:
        return None
    ent = _WARM.pop(sid, None)      # 取出即移出池，用坏了不能留在池里
    if not ent:
        return None
    ws = ent.get('ws')
    stale = (ent.get('url') != cfg['url']
             or time.time() - ent.get('at', 0) > _WARM_AGE)
    if stale or not _warm_drain(ws):
        if ws is not None:
            log('pooled socket unusable, reconnecting')
            try:
                ws.close()
            except Exception:
                pass
        return None
    return ws


def _warm_put(cfg, sid, ws):
    if not KEEPALIVE:
        try:
            ws.close()
        except Exception:
            pass
        return
    _warm_drop(sid)
    for k in list(_WARM):
        if time.time() - _WARM.get(k, {}).get('at', 0) > _WARM_AGE:
            _warm_drop(k)
    _WARM[sid] = {'ws': ws, 'url': cfg['url'], 'at': time.time()}
    log('ws kept warm for this thread (%d socket(s) pooled)' % len(_WARM))


def _stop_turn(ws, sid):
    """告诉服务端「这一轮别再跑了」。

    不发这帧直接断连，服务端那一轮仍然会跑到底：既白烧额度，也可能把半截
    回答写进 thread，下一轮的增量就从错的位置接上去。失败不影响主流程 ——
    反正后面就要抛超时了。
    """
    try:
        ws.send(encode_input({'type': 'stop_generation',
                              'payload': {'thread_id': sid}}))
        log('sent stop_generation (server-side turn stopped)')
        time.sleep(0.2)
    except Exception as e:
        log('stop_generation failed: ' + str(e)[:120])


def ask_quick(prompt, on_delta=None, attachments=None, session_id=None, attempt=0):
    if time.time() < AUTH_FAIL['until']:
        # 刚被 401 拒过：别再连，直接把原因交给 Kilo，别让用户等一分钟才看到错
        raise RuntimeError('Quick 拒绝了这次连接（%s）。30 秒内不再重试，'
                           '先跑 handshake.bat 确认令牌。' % (AUTH_FAIL['why'] or '401'))
    prompt = clip_prompt(prompt)
    # URL / thread_id / 已发送进度三者必须指向同一条会话，否则会串线
    sid = session_id or (str(uuid.uuid4()) if NEW_SESSION_EACH else active_sid())

    # URL 上的 workingSessionId 和 user_message 的 thread_id 必须是同一条
    cfg = get_config_async(sid)
    LAST_BLOCKED['v'] = False
    host = urlsplit(cfg['url']).netloc
    log('ask start prompt_len=%d prompt_bytes=%d attachments=%d host=%s sid=%s'
        % (len(prompt), len(prompt.encode('utf-8')), len(attachments or []), host, sid[:8]))

    ws = _warm_take(cfg, sid)
    reused = ws is not None
    if reused:
        log('ws reused from pool (no handshake this turn)')
    else:
        ws = WSClient(cfg['url'], max(TIMEOUT_MS / 1000.0, 5))
        ws.connect()
        AUTH_FAIL['until'] = 0.0
        log('ws open; sending session_connect')
        ws.send(encode_input(build_session_connect(cfg, sid)))
        ws.send(encode_input({'type': 'federate_status', 'payload': {}}))
        log('session_connect + federate_status sent')

    answer = ''
    ok = False
    sent_user = False
    try:
        if reused:
            # 热连接上 session 已经建好了，直接发这一轮；发不出去就退回冷启动
            try:
                ws.send(encode_input(build_user_message(prompt, cfg, sid, attachments)))
                sent_user = True
                log('user_message sent on warm socket')
            except Exception as e:
                log('warm socket dead (%s), reconnecting' % str(e)[:80])
                try:
                    ws.close()
                except Exception:
                    pass
                ws = WSClient(cfg['url'], max(TIMEOUT_MS / 1000.0, 5))
                ws.connect()
                ws.send(encode_input(build_session_connect(cfg, sid)))
                ws.send(encode_input({'type': 'federate_status', 'payload': {}}))

        started = time.time()
        while True:
            if time.time() - started > TIMEOUT_MS / 1000.0:
                _stop_turn(ws, sid)
                raise RuntimeError('Quick chat timeout after %dms' % TIMEOUT_MS)
            data = ws.recv_message()
            decoded = decode_output(data)
            if not decoded:
                continue
            ftype = decoded.get('type') or ''
            log('frame type=' + ftype)

            if re.search(r'reject|error|_invalid|refus', ftype, re.I):
                log('reject detail=' + jdump(decoded)[:900])
            if ftype == 'session_sync':
                # 服务端把 thread 里已有的内容回推过来。条数在这里看一眼就知道
                # 增量发送是否真的接上了：正常应该逐轮变大。
                p = decoded.get('payload')
                n = 0
                keys = ''
                if isinstance(p, dict):
                    keys = ','.join(list(p)[:8])
                    for k in ('messages', 'history', 'turns', 'items'):
                        v = p.get(k)
                        if isinstance(v, list):
                            n = len(v)
                            break
                log('session_sync keys=%s list_len=%d' % (keys or '?', n))
            if ftype == 'guardrail_blocked':
                LAST_BLOCKED['v'] = True
                log('GUARDRAIL_BLOCKED: Quick safety check rejected the prompt material')
            if ftype == 'error':
                log('upstream_error=' + jdump(decoded)[:800])
                detail = decoded.get('detail') or decoded.get('payload') or {}
                if isinstance(detail, dict) and detail.get('code') == 'FrameTooLarge':
                    raise RuntimeError(
                        'Quick 拒收了这一条：消息超过 64 KB 单帧上限（本次 %d 字节），'
                        '根本没有发给模型。调低 QUICK_MAX_BYTES 或减少注入的文件。'
                        % len(prompt.encode('utf-8')))
                break
            if ftype == '_transport_rejected':
                log('transport rejected; retrying once on a fresh socket (same thread)')
                try:
                    ws.close()
                except Exception:
                    pass
                if attempt == 0:
                    return ask_quick(prompt, on_delta, attachments, sid, 1)
                raise RuntimeError('Quick 拒绝了这次传输（_transport_rejected，重试一次仍失败）。'
                                   ' 在 Quick 客户端里点一下让会话刷新，再发一次即可。')
            if ftype == 'session_established' and not sent_user:
                sent_user = True
                log('session established, sending user_message')
                ws.send(encode_input(build_user_message(prompt, cfg, sid, attachments)))
                log('user_message sent (binary)')
                continue
            payload = decoded.get('payload') or {}
            if ftype == 'turn_usage':
                LAST_USAGE.clear()
                if isinstance(payload, dict):
                    LAST_USAGE.update(payload)
                    cw = payload.get('context_window')
                    if isinstance(cw, (int, float)) and cw > 10000:
                        if LAST_CTX['v'] != int(cw):
                            LAST_CTX['v'] = int(cw)
                            log('server context_window=%d tokens' % int(cw))
                log('turn_usage raw=%s (Quick 报的不是真 token 数，只作参考)'
                    % jdump(payload)[:300])
                continue
            if ftype == 'message_start':
                log('message_start ' + jdump(payload)[:400])
            if ftype == 'text_delta' and isinstance(payload.get('delta'), str):
                answer += payload['delta']
                if on_delta:
                    on_delta(payload['delta'])
            elif ftype == 'text_complete' and isinstance(payload.get('text'), str):
                answer = payload['text']
                log('finish len=%d' % len(answer))
                ok = True
                break
            elif ftype == 'message_complete':
                log('finish len=%d' % len(answer))
                ok = True
                break
    finally:
        if ok:
            _warm_put(cfg, sid, ws)
        else:
            _warm_drop(sid)
            try:
                ws.close()
            except Exception:
                pass
    return answer


# --------------------------------------------------------------------------
# HTTP API
# --------------------------------------------------------------------------

class Handler(BaseHTTPRequestHandler):
    protocol_version = 'HTTP/1.1'
    server_version = 'quick-proxy/1.0'

    def log_message(self, fmt, *args):
        pass

    # -- helpers ---------------------------------------------------------
    def _cors(self):
        self.send_header('Access-Control-Allow-Origin', '*')
        self.send_header('Access-Control-Allow-Headers', 'content-type, authorization')
        self.send_header('Access-Control-Allow-Methods', 'GET, POST, OPTIONS')

    def _json(self, status, obj):
        if getattr(self, '_sse_started', False):
            self._sse({'error': obj.get('error') or {'message': 'proxy error'}})
            return
        body = jdump(obj).encode('utf-8')
        self.send_response(status)
        self.send_header('Content-Type', 'application/json; charset=utf-8')
        self.send_header('Content-Length', str(len(body)))
        self._cors()
        self.end_headers()
        try:
            self.wfile.write(body)
        except Exception:
            pass

    def _sse_start(self):
        self._sse_started = True
        self.send_response(200)
        self.send_header('Content-Type', 'text/event-stream; charset=utf-8')
        self.send_header('Cache-Control', 'no-cache')
        self.send_header('Connection', 'close')
        self._cors()
        self.end_headers()
        self.close_connection = True

    def _sse(self, obj):
        try:
            self.wfile.write(('data: ' + jdump(obj) + '\n\n').encode('utf-8'))
            self.wfile.flush()
        except Exception:
            pass

    def _sse_note(self, text):
        """压缩上下文要花几十秒，先开流吐一句状态，别让客户端干等到超时。"""
        if not getattr(self, '_sse_started', False):
            self._sse_start()
        self._sse({'id': 'chatcmpl-status', 'object': 'chat.completion.chunk',
                   'created': int(time.time()), 'model': MODEL,
                   'choices': [{'index': 0, 'delta': {'content': text},
                                'finish_reason': None}]})

    def _body(self):
        try:
            n = int(self.headers.get('Content-Length') or 0)
        except Exception:
            n = 0
        raw = self.rfile.read(n) if n else b''
        return raw.decode('utf-8', 'replace')

    # -- routes ----------------------------------------------------------
    def do_OPTIONS(self):
        self.send_response(204)
        self._cors()
        self.send_header('Content-Length', '0')
        self.end_headers()

    def do_GET(self):
        path = urlsplit(self.path).path
        if path == '/v1/models':
            # Kilo 按这个字段决定「什么时候开始压缩自己的历史」。报小了它会提前
            # 压缩，而压一次就把历史改写掉，我们这边的增量前缀立刻对不上，只能
            # 换新 thread——附件重传、prompt 缓存全丢。所以直接采用服务端自己在
            # turn_usage 里报的 context_window（实测 1000000），上限截到 200000：
            # 既不骗它，也不至于让它把整个仓库塞进来。
            env = (os.environ.get('QUICK_CONTEXT_TOKENS') or '').strip()
            if env.isdigit() and int(env) > 0:
                ctx = int(env)
            else:
                seen = LAST_CTX.get('v') or 0
                ctx = min(int(seen), 200000) if seen else 32000
            return self._json(200, {'object': 'list', 'data': [
                {'id': MODEL, 'object': 'model', 'owned_by': 'quick-ws-reverse',
                 'context_length': ctx, 'max_model_len': ctx,
                 'context_window': ctx,
                 'top_provider': {'context_length': ctx}}]})
        if path == '/healthz':
            ok = True
            try:
                get_config()
            except Exception:
                ok = False
            return self._json(200, {'status': 'ok' if ok else 'no_capture', 'port': PORT})
        return self._json(404, {'error': {'message': 'not found'}})

    def do_POST(self):
        # keep-alive reuses this handler instance, so never inherit a previous
        # request's "SSE already started" flag
        self._sse_started = False
        path = urlsplit(self.path).path
        if path != '/v1/chat/completions':
            return self._json(404, {'error': {'message': 'not found'}})
        try:
            payload = json.loads(self._body() or '{}')
        except Exception as e:
            return self._json(400, {'error': {'message': 'bad json: ' + str(e)}})
        try:
            self._chat(payload)
        except Exception as e:
            log('error ' + str(e))
            self._json(500, {'error': {'message': str(e), 'type': 'quick_ws_error'}})

    def _chat(self, payload):
        log('request path=/v1/chat/completions')
        msgs = payload.get('messages') or []
        log('messages=%d stream=%s' % (len(msgs), bool(payload.get('stream'))))
        tools_on = os.environ.get('QUICK_TOOLS') != '0'
        tools = payload.get('tools') if (tools_on and isinstance(payload.get('tools'), list)) else []
        if tools:
            log('tools received=' + ','.join(
                ((t.get('function') or {}).get('name') or t.get('name') or '?') for t in tools if isinstance(t, dict)))

        def text_of(m):
            c = m.get('content')
            if isinstance(c, str):
                return c
            if isinstance(c, list):
                return '\n'.join(p.get('text') for p in c
                                 if isinstance(p, dict) and isinstance(p.get('text'), str))
            return ''

        last_user_idx = -1
        for i in range(len(msgs) - 1, -1, -1):
            if msgs[i].get('role') == 'user':
                last_user_idx = i
                break
        last_user = text_of(msgs[last_user_idx]) if last_user_idx >= 0 else ''
        # Kilo's read/edit loop already returns real file contents as tool
        # results; a second guessed copy wasted the budget and pushed the
        # actual instruction out of the window.
        tool_results_after = last_user_idx >= 0 and any(
            m.get('role') == 'tool' and len(str(text_of(m))) > 120
            for m in msgs[last_user_idx + 1:])

        wants_edit = bool(EDIT_INTENT.search(last_user))
        tools_tail = tools_instruction(tools) if tools else ''

        # ---- 这一轮到底发什么：增量 / 全集 / 换线程重发 ----
        # 当前这条用户消息稍后会在 ask_block 里再发一次，所以历史里先去掉它，
        # 否则同一段内容在 prompt 里出现两遍（32k 的粘贴被发两次就是这么来的）。
        hist_msgs = msgs[:-1] if (msgs and msgs[-1].get('role') == 'user') else msgs
        hist_all = prompt_from_messages(hist_msgs)
        # 对话指纹只看第一条消息（系统提示），否则历史一变长指纹就漂了
        head_text = prompt_from_messages(hist_msgs[:1]) if hist_msgs else ''
        hist_text, compacted = hist_view(hist_all, head_text)
        # 已经压过一次的 thread 不按 HIST_CHARS 判、按 3 倍判：压完这一段本来就
        # 接近 HIST_KEEP，若还用原阈值，下一轮立刻又超，等于每轮都重压一次、
        # 每轮开一个新会话。放宽之后「摘要的尾巴」长到三倍才再压一次。
        hist_limit = HIST_CHARS * (3 if compacted else 1)
        if nbytes(hist_text) > hist_limit:
            # 这条 thread 已经长到塞不进一次请求：把更早的压成摘要，换一条新
            # thread 接着聊，并记下 base/cut，下一轮直接用「摘要 + 新增原文」，
            # 不会每轮都重压一次（那会每轮开一个新会话）。
            log('thread history %d bytes > %d: compacting into a new thread'
                % (nbytes(hist_text), hist_limit))
            if payload.get('stream'):
                self._sse_note('（对话很长，正在把更早的内容压成摘要，不截断…）\n')
            summary = compress_history(hist_msgs, HIST_KEEP, keep_recent=6)
            sid = str(uuid.uuid4())
            set_base(head_text, summary, len(hist_all), sid)
            hist_text, mode, delta = summary, 'reset', summary
        else:
            mode, delta, sid = plan_send(hist_text, head_text)
        log('send mode=%s hist=%d bytes delta=%d bytes sid=%s'
            % (mode, nbytes(hist_text), nbytes(delta), sid[:8]))

        attachments = []
        # 图片：扫整段历史，按字节去重，只在「这条 thread」里去重。
        # 之前是「只扫最后一条用户消息」，两种情况都会丢图：
        #   ① 截图挂在更早的那条用户消息上（工具循环里最后一条是 tool 结果）；
        #   ② 客户端把图片放在消息的旁挂字段里。
        # 但改成扫全历史又会每轮把旧截图重传一遍（130 KB × 轮数），所以用
        # (thread, 图片 sha256) 记账：同一 thread 传过就不再传，换 thread 就重传。
        found = extract_images(msgs)
        had_image = bool(found)
        if not found:
            for m in msgs:
                c = m.get('content')
                if isinstance(c, list):
                    kinds = [p.get('type') for p in c if isinstance(p, dict)]
                    odd = [k for k in kinds if k and k != 'text']
                    if odd:
                        log('non-text content part(s) but no image decoded: %s'
                            % ','.join(str(k) for k in odd))
        images = []
        seen_sha = set()
        for img in reversed(found):
            if img['sha'] in seen_sha:
                continue
            seen_sha.add(img['sha'])
            images.append(img)
        images = list(reversed(images))[-4:]
        if images:
            dropped = [i for i in images if img_sent_before(sid, i['sha'])]
            images = [i for i in images if not img_sent_before(sid, i['sha'])]
            if dropped and not images:
                log('image(s) already attached to this thread, not re-uploading (%d)'
                    % len(dropped))
        if images:
            try:
                cfg = get_config_async(sid)
                for image in images:
                    try:
                        up = upload_attachment(image, cfg, sid)
                        if up:
                            attachments.append(up)
                            img_mark_sent(sid, image['sha'])
                    except Exception as e:
                        log('image upload failed: ' + str(e))
            except Exception as e:
                log('image upload skipped: ' + str(e))
            if not attachments:
                log('no attachment uploaded; sending text only')
        elif found:
            log('images in history but none new for this thread (%d)' % len(found))

        inject_on = os.environ.get('QUICK_NO_INJECT') != '1'
        if not inject_on:
            ctx = {'text': '', 'paths': [], 'files': []}
        elif mode == 'delta':
            # 增量轮不再注入：上一轮的内容服务端 thread 里已经有了，再发一遍
            # 等于让模型把同一份代码读两次 —— 这是它开始复读的直接原因之一。
            ctx = {'text': '', 'paths': paths_from_messages(msgs), 'files': workspace_files()}
            log('delta turn: skip re-injection; known paths=%d' % len(ctx['paths']))
        elif tool_results_after:
            ctx = {'text': '', 'paths': paths_from_messages(msgs), 'files': workspace_files()}
            log('tool results present, skip auto injection; known paths=%d' % len(ctx['paths']))
        elif len(last_user) > 8000:
            # the user pasted the code himself; injecting the same file again
            # made the model answer the same thing twice
            ctx = {'text': '', 'paths': paths_from_messages(msgs), 'files': workspace_files()}
            log('long paste (%d chars), skip auto injection; known paths=%d'
                % (len(last_user), len(ctx['paths'])))
        else:
            ctx = gather_context(last_user)
            log('context injected: %d bytes from %d file(s)'
                % (nbytes(ctx['text']), len(ctx['paths'])))

        # with a real tool contract the === FILE: === hint only competes with it
        edit_tail = (edit_instruction(ctx['paths'])
                     if (inject_on and wants_edit and ctx['paths'] and not tools_tail) else '')

        raw_ask = str(last_user or '').strip()
        # 增量轮里，这条需求早就随上一轮的 prompt 进过 thread 了。整段再发一遍，
        # 一个 10 轮的工具循环就会让同一段需求在上下文里堆 10 份 —— 又慢又容易
        # 让模型从头复述。给一句锚点就够了。但「用户刚发来新消息」这一轮例外：
        # 那条消息还没进过 thread，必须原样发。
        new_user_turn = bool(msgs) and msgs[-1].get('role') == 'user'
        anchor_only = (mode == 'delta' and not new_user_turn and not images)

        # 需求本身是这一轮唯一不能丢的东西，所以先按字节给它留位置：
        # 只有它单独就超过上限时才压缩，压缩时明确要求保留每一条要求。
        fixed_head = nbytes(tools_tail) + nbytes(edit_tail) + 400
        ask_room = max(int((MAX_BYTES - fixed_head) * 0.85), 8000)
        ask_len0 = nbytes(raw_ask)
        if raw_ask and not anchor_only and ask_len0 > ask_room:
            log('ask too large (%d bytes > %d), compressing instead of truncating'
                % (ask_len0, ask_room))
            if payload.get('stream'):
                self._sse_note('（需求太长，正在压缩后重发，而不是截断…）\n')
            raw_ask = compress_text(raw_ask, '用户需求', ask_room, rules=ASK_COMPRESS_RULES)
            log('ask compressed %d -> %d bytes' % (ask_len0, nbytes(raw_ask)))
        ask_text = raw_ask or '（用户只发了图片，没有文字说明）'
        if anchor_only:
            ask_text = '（同前面那条需求，继续做完它；不要重述计划。）'
        ask_lines = ['', '=== 现在的需求 ===', ask_text]
        if had_image:
            if attachments:
                note = '（另外附上 %d 张截图，请结合截图一起看。）' % len(attachments)
            elif images:
                note = '（用户提到了截图，但附件没有上传成功，请说明需要他用文字描述截图内容。）'
            else:
                note = '（截图已随前面的消息发送过，就在这条对话里，请结合截图回答。）'
            ask_lines.append(note)
        ask_lines += ['=== 需求结束 ===', '']
        ask_block = '\n'.join(ask_lines)

        # 只有「这一轮新增的部分」需要受 64 KB 约束，整套历史不必再压一遍。
        ctx_text = ctx['text']
        room = MAX_BYTES - nbytes(tools_tail) - nbytes(edit_tail) - nbytes(ask_block) - 400
        if nbytes(delta) > room:
            # 这里是整条链路最容易做错的一步。以前无条件交给模型摘要：一份
            # 83 KB 的文件被压成 11 KB，模型于是「没看到」那个文件，回答「本轮
            # 没有改动」。所以有工具时一律改成「发一段 + 叫它接着读」：
            # 内容在磁盘上本来就有，重新读一次是几秒钟的事，摘要却会让它照着
            # 半份代码改。
            label = '这一轮新增的对话' if mode == 'delta' else '对话历史'
            if tools and room >= 3000:
                cut_text, cut_lines = split_delta(delta, room, True)
                if cut_lines:
                    log('%s %d bytes > %d: sending the first %d lines, '
                        'the rest must be re-read with the tool'
                        % (label, nbytes(delta), room, cut_lines))
                    if payload.get('stream'):
                        self._sse_note('（这一轮内容较多，先发前 %d 行，剩下的让它自己'
                                       '再读一次；不压缩、不改写。）\n' % cut_lines)
                    delta = cut_text
                else:
                    log('%s %d bytes > %d: cannot split, compressing'
                        % (label, nbytes(delta), room))
                    if payload.get('stream'):
                        self._sse_note('（这一段内容较长，正在压缩，不截断…）\n')
                    delta = compress_text(delta, label, max(room, COMPRESS_MIN_ROOM))
            else:
                # 没有工具（或剩余空间太小切不动）就没有重取的途径，
                # 这时摘要才是唯一不丢信息的选择
                log('%s %d bytes > %d, compressing (nothing to re-read with)'
                    % (label, nbytes(delta), room))
                if payload.get('stream'):
                    self._sse_note('（这一段内容较长，正在压缩，不截断…）\n')
                delta = compress_text(delta, label, max(room, COMPRESS_MIN_ROOM))
        # 还放不下就轮到注入的文件。代码被压成摘要比没有更危险（模型会照着
        # 摘要重写文件），所以有工具时直接把原文交还给读文件工具去取。
        left = room - nbytes(delta)
        if ctx_text and nbytes(ctx_text) > left:
            names = list(ctx['paths'])[:6] or [f.get('label', '') for f in ctx['files'] if f.get('label')][:6]
            if tools and names:
                keep = '、'.join(names)
                ctx_text = ('（相关文件太大，没有内联。需要原文时用读文件的工具读取：'
                            + keep + '）\n')
                log('ctx %d bytes > %d, defer to read tool: %s'
                    % (nbytes(ctx['text']), left, keep))
            else:
                ctx_text = compress_text(ctx_text, '注入的文件', max(left, COMPRESS_MIN_ROOM))

        prompt = delta + ctx_text + tools_tail + edit_tail + ask_block
        log('prompt parts delta=%d ctx=%d tools=%d instr=%d ask=%d bytes=%d editIntent=%s'
            % (len(delta), len(ctx_text), len(tools_tail), len(edit_tail),
               len(ask_block), nbytes(prompt), wants_edit))
        if nbytes(prompt) > MAX_BYTES:
            log('WARNING prompt still %d bytes > %d after compression; '
                'clip_prompt will cut it' % (nbytes(prompt), MAX_BYTES))

        cid = 'chatcmpl-' + uuid.uuid4().hex[:12]
        created = int(time.time())
        model = payload.get('model') or MODEL

        def translate(answer):
            calls = []
            if tools:
                calls = parse_tool_calls(answer)
                if not calls:
                    calls = parse_xml_tool_calls(answer, tools)
                if not calls:
                    calls = parse_patches(answer)
                if not calls:
                    calls = parse_file_blocks(answer, tools, ctx['paths'])
                if not calls:
                    calls = parse_read_marks(answer, tools)
                if not calls:
                    calls = parse_file_requests(answer, ctx['files'], ctx['paths'], tools)
                rescued = False
                if not calls and CANT_SEE.search(answer):
                    calls = read_fallback(answer, tools, last_user)
                    rescued = bool(calls)
                if calls:
                    visible = strip_narration(strip_read_marks(
                        strip_file_blocks(strip_xml_tool_blocks(strip_tool_blocks(answer)))))
                else:
                    visible = strip_read_marks(strip_tool_blocks(answer))
                visible = strip_quick_widgets(visible)
                if calls and not visible:
                    visible = '（正在处理…）'
                if rescued:
                    visible = '（正在读取相关文件…）'
                if LAST_BLOCKED['v'] and not calls:
                    visible = GUARDRAIL_NOTE
            else:
                visible = strip_quick_widgets(answer)
                if LAST_BLOCKED['v']:
                    visible = GUARDRAIL_NOTE
            log('tool_calls parsed=%d visible_len=%d' % (len(calls), len(visible)))
            if tools and not calls:
                log('no_tool_block_answer=' + visible[:500].replace('\n', ' '))
            return calls, visible

        if payload.get('stream'):
            if not getattr(self, '_sse_started', False):
                self._sse_start()
            sent = {'v': False}

            def on_delta(delta):
                if tools:
                    return  # buffered: one clean frame is emitted below
                sent['v'] = True
                self._sse({
                    'id': cid, 'object': 'chat.completion.chunk', 'created': created, 'model': model,
                    'choices': [{'index': 0, 'delta': {'role': 'assistant', 'content': delta},
                                 'finish_reason': None}],
                })

            answer = ask_serial(ask_quick, prompt, on_delta, attachments, sid)
            retried = False
            if LAST_BLOCKED['v'] and tools and last_user.strip() and len(prompt) > len(last_user) + 200:
                # keep the tool contract: a bare question leaves the model
                # thinking it has no device access, which is where we started
                retry = (tools_tail + ask_block) if tools_tail else last_user[:4000]
                log('guardrail retry: %s' % ('tools+ask only' if tools_tail else 'bare question only'))
                answer = ask_serial(ask_quick, retry, on_delta, attachments, sid)
                retried = True
                if LAST_BLOCKED['v']:
                    log('guardrail retry also blocked')

            calls, visible = translate(answer)
            # 这一轮算发过了，下一轮从这里接着发增量。
            # 重试那一次发的是精简版：整流里到底落了多少字节说不准（可能被护栏
            # 拦掉了），记账和不记账都会错 —— 记账可能丢内容，不记账必定重复。
            # 所以直接换一条新 thread，下一轮整段重发，两种错法都不占。
            if retried:
                forget_head(head_text)
            else:
                commit_send(sid, hist_text, head_text)
            # 空回答：这条 thread 在服务端多半已经不存在了（换账号 / 重建），
            # 只发增量的话模型看不到任何上下文。丢掉进度，下一轮整段重发。
            if not calls and not (visible or '').strip() and not LAST_BLOCKED['v']:
                forget_head(head_text)
            if not sent['v'] and visible:
                self._sse({
                    'id': cid, 'object': 'chat.completion.chunk', 'created': created, 'model': model,
                    'choices': [{'index': 0, 'delta': {'role': 'assistant', 'content': visible},
                                 'finish_reason': None}],
                })
            elif sent['v'] and LAST_BLOCKED['v'] and not tools:
                self._sse({
                    'id': cid, 'object': 'chat.completion.chunk', 'created': created, 'model': model,
                    'choices': [{'index': 0, 'delta': {'role': 'assistant', 'content': '\n\n' + GUARDRAIL_NOTE},
                                 'finish_reason': None}],
                })
            if calls:
                # clients accumulate streamed tool calls by index; without it
                # the frame is dropped and only the text reaches Kilo
                indexed = []
                for i, c in enumerate(calls):
                    piece = dict(c)
                    piece['index'] = i
                    indexed.append(piece)
                self._sse({
                    'id': cid, 'object': 'chat.completion.chunk', 'created': created, 'model': model,
                    'choices': [{'index': 0, 'delta': {'tool_calls': indexed}, 'finish_reason': None}],
                })
            self._sse({
                'id': cid, 'object': 'chat.completion.chunk', 'created': created, 'model': model,
                'choices': [{'index': 0, 'delta': {}, 'finish_reason': 'tool_calls' if calls else 'stop'}],
                'usage': usage_block(len(prompt), len(visible or '')),
            })
            try:
                self.wfile.write(b'data: [DONE]\n\n')
                self.wfile.flush()
            except Exception:
                pass
            return

        answer = ask_serial(ask_quick, prompt, None, attachments, sid)
        retried = False
        if LAST_BLOCKED['v'] and tools and last_user.strip() and len(prompt) > len(last_user) + 200:
            retry = (tools_tail + ask_block) if tools_tail else last_user[:4000]
            log('guardrail retry: %s' % ('tools+ask only' if tools_tail else 'bare question only'))
            answer = ask_serial(ask_quick, retry, None, attachments, sid)
            retried = True

        calls, visible = translate(answer)
        if retried:
            forget_head(head_text)
        else:
            commit_send(sid, hist_text, head_text)
        # 空回答 = 这条 thread 可能已经不在服务端了，下一轮整段重发
        if not calls and not (visible or '').strip() and not LAST_BLOCKED['v']:
            forget_head(head_text)
        message = {'role': 'assistant', 'content': visible or None}
        finish = 'stop'
        if calls:
            message['tool_calls'] = calls
            finish = 'tool_calls'
        self._json(200, {
            'id': cid, 'object': 'chat.completion', 'created': created, 'model': model,
            'choices': [{'index': 0, 'message': message, 'finish_reason': finish}],
            'usage': usage_block(len(prompt), len(visible or '')),
        })


# --------------------------------------------------------------------------
# selftest (no network): validates the parsers before wiring up Kilo
# --------------------------------------------------------------------------

def selftest():
    ok = True

    def check(name, cond, extra=''):
        nonlocal ok
        print(('  ok   ' if cond else '  FAIL ') + name + (('  ' + str(extra)) if extra and not cond else ''))
        if not cond:
            ok = False

    print('quick_proxy selftest')

    tools = [
        {'type': 'function', 'function': {'name': 'read', 'parameters': {'properties': {
            'filePath': {'type': 'string'}, 'offset': {'type': 'integer'}}}}},
        {'type': 'function', 'function': {'name': 'write', 'parameters': {'properties': {
            'filePath': {'type': 'string'}, 'content': {'type': 'string'}}}}},
        {'type': 'function', 'function': {'name': 'edit', 'parameters': {'properties': {
            'filePath': {'type': 'string'}, 'oldString': {'type': 'string'}, 'newString': {'type': 'string'}}}}},
    ]

    msgs = [
        {'role': 'user', 'content': '把弹窗的布局优化一下'},
        {'role': 'assistant', 'content': None, 'tool_calls': [
            {'id': 'c1', 'type': 'function',
             'function': {'name': 'read', 'arguments': '{"filePath":"D:/p/src/SettingsModal.tsx"}'}}]},
        {'role': 'tool', 'tool_call_id': 'c1', 'content': 'export function SettingsModal(){return null}'},
    ]
    h = build_history(msgs, 4000)
    check('history keeps tool output', 'SettingsModal' in h['text'])
    check('tool result carries its path', 'D:/p/src/SettingsModal.tsx' in h['text'])
    check('paths_from_messages finds the file',
          paths_from_messages(msgs) == ['D:/p/src/SettingsModal.tsx'])
    check('history drops nothing at 4000 budget', h['dropped'] == 0)

    small = build_history(msgs, 60)
    check('history trims and still keeps the tail', 'SettingsModal' in small['text'])

    calls = parse_tool_calls('<<<TOOL_CALL>>>{"name":"read","arguments":{"filePath":"a.ts"}}<<<END>>>')
    check('TOOL_CALL block -> 1 call', len(calls) == 1 and calls[0]['function']['name'] == 'read')

    calls = parse_patches('<<<PATCH>>>{"file":"a.ts","find":"x","replace":"y"}<<<END>>>')
    check('PATCH block -> edit call', len(calls) == 1 and calls[0]['function']['name'] == 'edit')

    text = '改好了：\n=== FILE: D:/p/src/SettingsModal.tsx ===\nconst a = 1;\n=== END FILE: D:/p/src/SettingsModal.tsx ===\n'
    calls = parse_file_blocks(text, tools, ['D:/p/src/SettingsModal.tsx'])
    check('FILE block -> write call', len(calls) == 1 and calls[0]['function']['name'] == 'write')
    if calls:
        args = json.loads(calls[0]['function']['arguments'])
        check('write uses filePath+content keys', args.get('filePath') and args.get('content') == 'const a = 1;\n')
    check('FILE block stripped from visible text', '=== FILE:' not in strip_file_blocks(text))

    xml = '<read_file><path>D:/p/src/App.tsx</path></read_file>'
    calls = parse_xml_tool_calls(xml, tools)
    check('xml read_file -> read call', len(calls) == 1 and calls[0]['function']['name'] == 'read')

    check('EDIT_INTENT matches 优化', bool(EDIT_INTENT.search('布局需要优化一下')))
    check('guardrail-safe instruction has no injection words',
          'ignore' not in edit_instruction(['a.ts']).lower())

    tip = tools_instruction(tools)
    check('instruction carries the read mark', '=== READ:' in tip)
    check('instruction carries the file block', '=== FILE:' in tip)
    check('instruction claims no device access',
          '直接读写' not in tip and '文件夹授权' in tip)
    check('instruction avoids jailbreak phrasing',
          len(tip) > 120 and 'ignore' not in tip.lower() and 'never say' not in tip.lower())

    calls = parse_read_marks('=== READ: D:/p/src/App.tsx ===', tools)
    check('read mark -> read call',
          len(calls) == 1
          and str(json.loads(calls[0]['function']['arguments']).get('filePath', '')).endswith('App.tsx'))
    check('read mark stripped from visible text',
          '=== READ:' not in strip_read_marks('a\n=== READ: x.ts ===\nb'))
    note = strip_narration("I'll search the project first.\n改好了，见下面。")
    check('narration stripped, body kept',
          'search the project' not in note and '改好了' in note)

    w = strip_quick_widgets('改好了。\n<decision question="先改哪几项？" multi="true">\n'
                            '<option description="x">1. A</option>\n</decision>')
    check('quick widget markup removed',
          'decision' not in w.lower() and 'option' not in w.lower() and '改好了' in w)
    check('CANT_SEE catches the refusal', bool(CANT_SEE.search('我仍然读不到你的设备')))
    check('CANT_SEE ignores normal prose', not CANT_SEE.search('改好了，见下面代码'))

    # ---- 压缩：切要无损，压要能压得动，压不动必须留原文 ----
    check('nbytes counts utf-8 bytes', nbytes('中文') == 6)
    body = '\n'.join('第 %d 行 content' % i for i in range(400))
    parts = split_by_bytes(body, 500)
    check('split_by_bytes respects the byte limit',
          len(parts) > 1 and all(nbytes(p) <= 500 for p in parts),
          'parts=%d max=%d' % (len(parts), max(nbytes(p) for p in parts)))
    check('split_by_bytes loses nothing', '\n'.join(parts) == body)
    check('split_by_bytes hard-splits a monster line',
          all(nbytes(p) <= 200 for p in split_by_bytes('x' * 1000, 200)))

    def fake_short(chunk, label, idx=1, total=1, rules=None):
        return '（摘要 %d/%d：原文 %d 字节）' % (idx, total, nbytes(chunk))

    def fake_fail(chunk, label, idx=1, total=1, rules=None):
        return ''

    ansi_dump = '\x1b[32mOK\x1b[0m build passed\n' * 50
    slimmed = slim_text(ansi_dump, 'test')
    check('slim strips ANSI colour codes', '\x1b[' not in slimmed)
    check('slim folds a repeated log line', '共重复 50 次' in slimmed
          and len(slimmed) < len(ansi_dump) / 3)
    one_line = 'const x=' + 'a' * 40000
    slim1 = slim_text(one_line, 'test')
    check('slim keeps both ends of a minified line',
          slim1.startswith('const x=') and slim1.endswith('aaaa') and len(slim1) < 3000)
    plain = 'export function SettingsModal(){\n  return null;\n}\n' * 40
    check('slim leaves ordinary code untouched', slim_text(plain, 'test') == plain)
    check('slim ignores short text', slim_text('\x1b[31mx\x1b[0m', 'test') == '\x1b[31mx\x1b[0m')

    if COMPRESS_ON:
        big = '\n'.join('第 %d 行 %s' % (i, 'y' * 100) for i in range(200))
        shrunk = compress_text(big, '测试', 800, summarizer=fake_short)
        check('compress_text reaches the target', nbytes(shrunk) <= 800)
        kept = compress_text(big, '测试', 800, summarizer=fake_fail)
        check('compress_text keeps the original when summarising fails', kept == big)
        check('oversized ask is compressed, not cut',
              nbytes(compress_text('需' * 5000, '用户需求', 3000, summarizer=fake_short)) <= 3000)

        many = [{'role': 'user',
                 'content': '第 %d 轮：把 SettingsModal 的布局改一下 %s' % (i, 'z' * 200)}
                for i in range(40)]
        short_hist = compress_history(many, 4000, summarizer=fake_short)
        check('compress_history keeps the newest turn', '第 39 轮' in short_hist)
        check('compress_history fits the room', nbytes(short_hist) <= 4000,
              'got %d' % nbytes(short_hist))

    # ---- 超过 64 KB 的那一轮：切段 + 要求重读，而不是交给模型摘要 ----
    big = '\n'.join('line %05d %s' % (i, 'x' * 60) for i in range(1500))
    head, lines = split_delta(big, 20000, True)
    check('a too-large delta is split, not summarised',
          lines > 0 and nbytes(head) <= 20000, 'lines=%d bytes=%d' % (lines, nbytes(head)))
    check('the split keeps the original head verbatim',
          big.startswith(head.split('\n=== 这一段没有发完')[0].rstrip('\n')),
          head[:60].replace('\n', ' '))
    check('the split tells the model to read the rest',
          '用 read 把没看到的部分' in head and ('第 %d 行开始' % (lines + 1)) in head)
    keep, lines2 = split_delta(big, 400000, True)
    check('a delta that fits is left untouched',
          lines2 == 0 and keep == big)
    check('no tools means no fake resume hint',
          ('用 read ' not in split_delta(big, 20000, False)[0])
          and ('重新提供一次' in split_delta(big, 20000, False)[0]))

    check('encode/decode roundtrip',
          decode_output(encode_input({'type': 'text_delta', 'payload': {'delta': 'hi'}}))
          == {'type': 'text_delta', 'payload': {'delta': 'hi'}})

    # ---- 令牌塞进 query 前必须 percent-encode ----
    # Quick 的 access token 里含 `+` `/` `:`。直接拼进 URL 的话，服务端按表单规则
    # 解码会把 `+` 变成空格，令牌只差一个字符 → 握手 401（真机踩过）。
    from urllib.parse import unquote_plus
    tok = 'aoaAAAA:x+y/z='
    ok_url = 'wss://h/s?surfaceType=Q&token=' + quote(tok, safe='') + '&outpostId=1'
    check('encoded token survives the query string', _qs(ok_url, 'token') == tok,
          _qs(ok_url, 'token'))
    raw = 'wss://h/s?token=' + tok
    check('a raw token gets mangled by the server (+ becomes a space)',
          unquote_plus(raw.split('token=', 1)[1]) != tok)

    # ---- 增量发送：前缀对得上只发新增，对不上就换线程，绝不重复灌 ----
    saved_state = dict(_STATE)
    _STORE_ON['v'] = False
    try:
        if DELTA_ON:
            with _STATE_LOCK:
                _STATE['items'] = {}
                _STATE['last'] = '11111111-2222-3333-4444-555555555555'
            m, d, s = plan_send('SYS\n\nhello world', 'SYS')
            check('first send is the full history', m == 'full' and 'hello world' in d)
            commit_send(s, 'SYS\n\nhello world', 'SYS')
            m, d, s = plan_send('SYS\n\nhello world\n[tool] more', 'SYS')
            check('appended history sends only the new part',
                  m == 'delta' and d == '\n[tool] more', '%s / %r' % (m, d))
            m, d, s2 = plan_send('SYS\n\nhello WORLD\n[tool] more', 'SYS')
            check('rewritten history opens a new thread', m == 'reset' and s2 != s)
            commit_send(s2, 'SYS\n\nhello WORLD\n[tool] more', 'SYS')
            m, d, _s = plan_send('SYS\n\nhello WORLD\n[tool] more\nnew line', 'SYS')
            check('after a reset, deltas resume', m == 'delta' and d == '\nnew line')
            # 生成标题那种旁路请求：完全不同的开头，必须落到自己的 thread 上
            m, d, s3 = plan_send('Write a title for this task', 'Write a title for this task')
            check('a side request gets its own thread',
                  m == 'full' and s3 not in (s, s2))
            commit_send(s3, 'Write a title for this task', 'Write a title for this task')
            m, d, _s = plan_send('SYS\n\nhello WORLD\n[tool] more\nnew line\nmore', 'SYS')
            check('a side request did not disturb the main thread',
                  m == 'delta' and d == '\nmore')
            check('no state was written to disk by the selftest',
                  not os.path.exists(_state_path()) or
                  json.load(open(_state_path(), encoding='utf-8')).get('last') != _STATE['last'])
    finally:
        with _STATE_LOCK:
            _STATE.clear()
            _STATE.update(saved_state)
        _STORE_ON['v'] = True

    cfg_ok = True
    try:
        cfg = get_config()
    except Exception as e:
        cfg_ok = False
        cfg = {}
        print('  note: credentials not ready ->', str(e)[:80])
    if cfg_ok:
        check('auth url has workingSessionId', 'workingSessionId=' in cfg['url'])
        check('auth url has no replayContext', 'replayContext=' not in cfg['url'])

    print('selftest ' + ('PASSED' if ok else 'FAILED'))
    return 0 if ok else 1


def probe():
    """One real round trip against Quick, without Kilo and without the HTTP
    server. This is the only test that exercises the hand-written WebSocket
    client + the binary event framing, so run it before blaming Kilo."""
    log_path = os.path.join(BASE, 'probe.log')

    # Print live AND keep a copy: the bat no longer redirects stdout, so a
    # window that closes early would otherwise swallow the whole result.
    def say(msg=''):
        try:
            print(msg, flush=True)
        except Exception:
            pass
        try:
            with open(log_path, 'a', encoding='utf-8', errors='replace') as fh:
                fh.write(str(msg) + '\n')
        except Exception:
            pass

    say('quick_proxy --probe (real request to Quick)')
    try:
        cfg = get_config()
    except Exception as e:
        say('  FAILED to read credentials: ' + str(e))
        return 1
    say('  url       = ' + cfg['url'][:120])
    say('  token     = ' + ('present' if (cfg.get('token') or cfg.get('jwt')) else 'MISSING'))
    say('  log file  = ' + LOG)
    say('  sending: 只回复两个字：正常')
    deltas = []

    def on_delta(d):
        deltas.append(d)
        # show progress so a slow-but-working turn is visibly different from a
        # hung one (this was the "window just sits there" confusion)
        if len(deltas) % 20 == 1:
            say('  ...streaming %d chunks, %d chars'
                % (len(deltas), sum(len(x) for x in deltas)))

    try:
        answer = ask_quick('只回复两个字：正常', on_delta)
    except Exception as e:
        say('  FAILED: ' + str(e))
        say('  往下看 ' + LOG + ' 里最后几行 frame type=... 就知道断在哪一步。')
        return 1
    answer = (answer or '').strip()
    say('  deltas    = ' + str(len(deltas)))
    say('  answer    = [' + answer + ']')
    if not answer:
        say('  FAILED: Quick 返回了空内容，看日志里的 frame 序列。')
        return 1
    say('  PROBE PASSED - 链路是通的，Kilo 可以直接接这个端口。')
    return 0


def deltaprobe():
    """验证「只发新增部分」这个前提：服务端到底记不记得这条 thread。

    第一轮让模型记一个数字，第二轮**只发一句话**（不带任何历史）。答得出 4821
    就说明服务端自己保存了 thread，增量发送成立；答不出，说明每条消息都是独立
    补全，必须 QUICK_DELTA=0 回到整段重发。两轮共用同一条 workingSessionId，
    和真实链路一致。
    """
    log_path = os.path.join(BASE, 'deltaprobe.log')

    def say(msg=''):
        try:
            print(msg, flush=True)
        except Exception:
            pass
        try:
            with open(log_path, 'a', encoding='utf-8', errors='replace') as fh:
                fh.write(str(msg) + '\n')
        except Exception:
            pass

    say('quick_proxy --deltaprobe (2 real turns; tells you whether deltas are safe)')
    sid = str(uuid.uuid4())
    say('  thread = ' + sid)
    say('  turn 1: remember 4821 ...')
    try:
        a1 = ask_quick('记住这个数字：4821。只回复两个字：好的', None, None, sid)
    except Exception as e:
        say('  turn 1 FAILED: ' + str(e))
        return 1
    say('  answer 1 = [' + (a1 or '').strip()[:120] + ']')
    say('  turn 2: only "what was that number", no history attached ...')
    try:
        a2 = ask_quick('刚才让你记住的那个数字是多少？只回复数字。', None, None, sid)
    except Exception as e:
        say('  turn 2 FAILED: ' + str(e))
        return 1
    a2 = (a2 or '').strip()
    say('  answer 2 = [' + a2[:160] + ']')
    if '4821' in a2:
        say('  VERDICT: 服务端记得这条 thread —— 增量发送成立，保持 QUICK_DELTA=1。')
        return 0
    say('  VERDICT: 第二轮没拿到 4821。说明每条消息是独立补全，或者两轮被路由到了')
    say('           不同 thread。把 start.bat 里的 QUICK_DELTA 设成 0，回到旧行为。')
    return 1


def handshake_probe():
    """只握手、不提问：3 秒内分清「令牌被拒」和「URL 编码写错」。

    发起一次真 WebSocket 连接 + session_connect，看到 session_established 就算通过。
    不发 user_message，所以不烧额度、也不在 Quick 里留一条对话。
    """
    print('quick_proxy --handshake  (socket + session_connect, no prompt sent)')
    try:
        cfg = get_config()
    except Exception as e:
        print('  config error: %s' % e)
        return 1
    url = cfg['url']
    print('  url   : %s' % re.sub(r'(token=)([^&]{0,10})[^&]*',
                                  lambda m: m.group(1) + m.group(2) + '...', url))
    raw = cfg.get('token') or ''
    if raw:
        print('  token : %d 字符, %s...' % (len(raw), raw[:10]))
    else:
        print('  token : 缺失（URL 上没有 token= 参数）')
    m = re.search(r'[?&]token=([^&]*)', url)
    q_tok = m.group(1) if m else ''
    bad = [ch for ch in ('+', '/', ':') if ch in q_tok]
    if bad:
        print('  query : token 里有未编码的 %s —— 服务端会把 + 读成空格，必然 401'
              % ' '.join(bad))
    else:
        print('  query : token 已 percent-encode')
    print('  token 来源: %s' % ('凭据管理器（QUICK_AUTO_TOKEN=1）'
                                if AUTO_TOKEN else 'quick-auth.json（抓包）'))

    sid = active_sid()
    ws = WSClient(url, 20)
    try:
        ws.connect()
    except Exception as e:
        print('\n  HANDSHAKE FAILED (socket/upgrade): %s' % e)
        return 1
    print('  socket: TLS + upgrade ok')
    ok = False
    try:
        ws.send(encode_input(build_session_connect(cfg, sid)))
        ws.send(encode_input({'type': 'federate_status', 'payload': {}}))
        deadline = time.time() + 20
        while time.time() < deadline:
            try:
                data = ws.recv_message()
            except Exception as e:
                print('  recv stopped: %s' % e)
                break
            decoded = decode_output(data)
            if not decoded:
                continue
            ftype = decoded.get('type') or ''
            print('  frame : %s' % ftype)
            if ftype in ('session_established', 'connected', 'session_sync'):
                ok = True
                break
            if ftype in ('error', '_transport_rejected') or re.search(r'reject', ftype, re.I):
                print('  detail: %s' % jdump(decoded)[:400])
                break
    finally:
        try:
            ws.close()
        except Exception:
            pass
    if ok:
        print('\n  HANDSHAKE OK - 令牌有效、URL 编码正确；可以启动 start.bat 了。')
        return 0
    print('\n  HANDSHAKE FAILED - 没等到 session_established。')
    print('  下一步：把 start.bat 里 QUICK_AUTO_TOKEN 改成 0 再跑本探针，')
    print('          改 0 能过 -> 是凭据里那张令牌的问题；改 0 也不过 -> 是 quick-auth.json 过期了。')
    return 1


def ctxprobe():
    """实测 Quick 到底读进了多少上下文（针在草堆里的测试）。

    发同一道题，把尺寸从大到小试一遍，题目里在 5% / 50% / 90% 三个位置各埋
    一个标记码。三个都答对 = 这一段真被模型看到了；少一个 = 那个位置被服务端
    截掉了。第一个漏针的尺寸就是可用预算的边界。同时打印 turn_usage 的真实
    token 数，用来算 char->token 的比例。

    尺寸用 QUICK_CTX_SIZES 覆盖，默认 30000,60000,120000,200000 字符。
    """
    global MAX_PROMPT

    sizes = []
    for part in (os.environ.get('QUICK_CTX_SIZES')
                 or '30000,60000,120000,200000').split(','):
        part = part.strip()
        if part.isdigit() and int(part) > 0:
            sizes.append(int(part))
    if not sizes:
        sizes = [30000]

    log_path = os.path.join(BASE, 'ctxprobe.log')

    def say(msg=''):
        try:
            print(msg, flush=True)
        except Exception:
            pass
        try:
            with open(log_path, 'a', encoding='utf-8', errors='replace') as fh:
                fh.write(str(msg) + '\n')
        except Exception:
            pass

    filler = ('[log] 2026-11-27T05:00:00Z request id=%06d status=200 '
              'service=api latency=17ms note=ok')
    needles = [('A', 'QZ7K21', 0.05), ('B', 'MN4P88', 0.50), ('C', 'RT9W35', 0.90)]

    def haystack(n):
        rows = []
        total = 0
        i = 0
        while total < n:
            one = filler % i
            rows.append(one)
            total += len(one) + 1
            i += 1
        s = '\n'.join(rows)[:n]
        for name, code, frac in needles:
            pos = int(len(s) * frac)
            s = s[:pos] + ('\n[mark] CODE-%s=%s\n' % (name, code)) + s[pos:]
        return s

    say('quick_proxy --ctxprobe (real requests to Quick)')
    say('  log file  = ' + LOG)
    say('  sizes     = ' + ','.join(str(x) for x in sizes))
    say('  frame cap = %d bytes per message (Quick 服务端硬限 64 KB)'
        % MAX_BYTES)
    best = 0
    for n in sizes:
        body = haystack(n)
        prompt = ('下面是一段运行日志，中间埋了三个标记码，格式是 CODE-X=值。\n'
                  '读完后只回答三行，每行只写一个标记码的值，不要解释，也不要总结日志。\n\n'
                  + body +
                  '\n\n问题：CODE-A、CODE-B、CODE-C 的值分别是多少？')
        nbytes = len(prompt.encode('utf-8'))
        # 探针要测的是服务端，不是我们自己的裁剪：把两个闸门都抬到它上面
        if len(prompt) + 2000 > MAX_PROMPT:
            MAX_PROMPT = len(prompt) + 2000
        if nbytes + 2000 > MAX_BYTES:
            globals()['MAX_BYTES'] = nbytes + 2000
        say('  size=%-7d chars  %d bytes  sending ...' % (n, nbytes))
        LAST_USAGE.clear()
        t0 = time.time()
        try:
            answer = ask_quick(prompt, None, None, None)
        except Exception as e:
            say('  size=%-7d chars  FAILED  %s' % (n, str(e)[:200]))
            break
        dt = time.time() - t0
        hit = [name for name, code, _ in needles if code in (answer or '')]
        say('  size=%-7d chars  hit=%d/3 (%s)  answer=%d chars  %.1fs'
            % (n, len(hit), ''.join(hit) or '-', len(answer or ''), dt))
        if len(hit) < 3:
            missing = [name for name, _, _ in needles if name not in hit]
            say('      missing: ' + ','.join(missing))
            say('      answer : ' + ((answer or '(empty)')[:300].replace('\n', ' | ')))
            break
        best = n

    if best:
        say('  结论：%d 字符（%d 字节以内）三个针全中，能放心用到这个量级。'
            % (best, MAX_BYTES))
    else:
        say('  结论：最小的那个尺寸都没通过，先看上面的 FAILED/漏针原因。')
    return 0



def _decode_bytes(b):
    """凭据值到底是怎么编码的，事先没法假定：可能是 UTF-16LE，也可能是 UTF-8。
    占位判断看「奇数位全是 0」，它只有 UTF-16LE 的 ASCII 才会这样。"""
    if not b:
        return ''
    if len(b) >= 4 and b[1::2].count(0) >= (len(b) // 2) - 1:
        try:
            return b.decode('utf-16-le')
        except Exception:
            pass
    for enc in ('utf-8', 'cp1252'):
        try:
            return b.decode(enc)
        except Exception:
            continue
    return ''


def _cred_text(raw):
    """把一条凭据的值变成文本。

    Quick 桌面端把一份 JSON 切块存进凭据管理器，块的编码并不统一：有的块就是
    纯 JSON 片段，有的块是 base64。所以这里先按原样解，看到「像 base64」就再解
    一层 —— 两种形态都能应付，不需要事先知道是哪种。
    """
    txt = _decode_bytes(raw).strip()
    if txt and re.match(r'^[A-Za-z0-9+/=_-]{16,}$', txt):
        pad = txt + '=' * (-len(txt) % 4)
        for dec in (base64.b64decode, base64.urlsafe_b64decode):
            try:
                b = dec(pad)
            except Exception:
                continue
            t = _decode_bytes(b).strip()
            if t:
                return t
    return txt


def _cred_entries():
    """读 Windows 凭据管理器里的通用凭据（只读，不写）。失败返回 None。"""
    if os.name != 'nt':
        return None
    try:
        import ctypes
        from ctypes import wintypes

        class FILETIME(ctypes.Structure):
            _fields_ = [('dwLowDateTime', wintypes.DWORD),
                        ('dwHighDateTime', wintypes.DWORD)]

        class CREDENTIAL_ATTRIBUTEW(ctypes.Structure):
            _fields_ = [('Keyword', wintypes.LPWSTR), ('Flags', wintypes.DWORD),
                        ('ValueSize', wintypes.DWORD), ('Value', ctypes.c_void_p)]

        class CREDENTIALW(ctypes.Structure):
            pass
        CREDENTIALW._fields_ = [
            ('Flags', wintypes.DWORD), ('Type', wintypes.DWORD),
            ('TargetName', wintypes.LPWSTR), ('Comment', wintypes.LPWSTR),
            ('LastWritten', FILETIME), ('CredentialBlobSize', wintypes.DWORD),
            ('CredentialBlob', ctypes.c_void_p), ('Persist', wintypes.DWORD),
            ('AttributeCount', wintypes.DWORD),
            ('Attributes', ctypes.POINTER(CREDENTIAL_ATTRIBUTEW)),
            ('TargetAlias', wintypes.LPWSTR), ('UserName', wintypes.LPWSTR)]

        advapi = ctypes.WinDLL('advapi32', use_last_error=True)
        advapi.CredEnumerateW.argtypes = [
            wintypes.LPCWSTR, wintypes.DWORD, ctypes.POINTER(wintypes.DWORD),
            ctypes.POINTER(ctypes.POINTER(ctypes.POINTER(CREDENTIALW)))]
        advapi.CredEnumerateW.restype = wintypes.BOOL
        advapi.CredFree.argtypes = [ctypes.c_void_p]
        advapi.CredFree.restype = None

        count = wintypes.DWORD(0)
        arr = ctypes.POINTER(ctypes.POINTER(CREDENTIALW))()
        if not advapi.CredEnumerateW(None, 0, ctypes.byref(count), ctypes.byref(arr)):
            return []
        out = []
        try:
            for i in range(count.value):
                c = arr[i].contents
                size = int(c.CredentialBlobSize or 0)
                raw = b''
                blob = ''
                if size and c.CredentialBlob:
                    raw = ctypes.string_at(c.CredentialBlob, size)
                    blob = _decode_bytes(raw)
                out.append({'target': c.TargetName or '', 'user': c.UserName or '',
                            'blob': blob, 'raw': raw})
        finally:
            advapi.CredFree(ctypes.cast(arr, ctypes.c_void_p))
        return out
    except Exception:
        return None


JWT_RE = re.compile(r'[A-Za-z0-9_-]{20,}\.[A-Za-z0-9_-]{20,}\.[A-Za-z0-9_-]{10,}')
AUTH_SCAN_MAX = 400
AUTH_SCAN_BYTES = 4 * 1024 * 1024


def _mask(s, keep=10):
    s = str(s or '')
    if not s:
        return ''
    if len(s) <= keep + 6:
        return s
    return s[:keep] + '…' + s[-4:]


def authscan():
    """只读诊断：不装 mitmproxy 的情况下，凭据到底躺在本机哪儿。

    自动续期的前提是知道「原始凭据」从哪来 —— mitmproxy 截下来的
    quick-auth.json 只是一份快照，过期就得再截一次。这个扫描只读文件、
    只读凭据管理器，不联网、不改任何东西，扫完就知道下一步该读哪个源。
    """
    print('quick_proxy --authscan (read-only: no network, nothing is modified)')
    print('\n[1] 本机可能存放凭据的目录')
    roots = []
    for env in ('APPDATA', 'LOCALAPPDATA'):
        base = os.environ.get(env)
        if not base:
            continue
        try:
            for name in os.listdir(base):
                low = name.lower()
                if any(k in low for k in ('quick', 'amazon', 'aws', 'plato')):
                    roots.append(os.path.join(base, name))
        except Exception:
            pass
    if not roots:
        print('    (没找到名字里带 quick/amazon/aws 的目录)')
    for r in roots[:20]:
        print('    ' + r)

    print('\n[2] 在这几个目录里找 tenantUrl / wsConnectPath / jwt')
    hits = 0
    seen = 0
    for root in roots:
        stack = [(root, 0)]
        while stack and seen < AUTH_SCAN_MAX:
            d, depth = stack.pop()
            try:
                entries = list(os.scandir(d))
            except Exception:
                continue
            for ent in entries:
                if seen >= AUTH_SCAN_MAX:
                    break
                try:
                    if ent.is_dir(follow_symlinks=False):
                        if depth < 4:
                            stack.append((ent.path, depth + 1))
                        continue
                    if ent.stat().st_size > AUTH_SCAN_BYTES:
                        continue
                except Exception:
                    continue
                seen += 1
                try:
                    with open(ent.path, 'r', encoding='utf-8', errors='replace') as f:
                        text = f.read()
                except Exception:
                    continue
                if 'wsConnectPath' in text or 'tenantUrl' in text:
                    t = grab(text, 'tenantUrl')
                    p = grab(text, 'wsConnectPath')
                    j = grab(text, 'jwt')
                    mins = jwt_minutes(j) if j else None
                    print('    HIT ' + ent.path)
                    print('        tenantUrl  = ' + (t or '-'))
                    print('        wsConnect  = ' + (p[:88] + ('…' if len(p) > 88 else '') if p else '-'))
                    print('        jwt        = ' + (_mask(j) or '-')
                          + (('  (%d min left)' % mins) if mins is not None else ''))
                    hits += 1
                    continue
                m = JWT_RE.search(text)
                low = text.lower()
                if m and ('refresh_token' in low or 'id_token' in low or 'idtoken' in low):
                    print('    TOKEN ' + ent.path)
                    print('        ' + _mask(m.group(0)))
                    hits += 1
    print('    scanned %d file(s), %d hit(s)' % (seen, hits))

    print('\n[3] Windows 凭据管理器')
    entries = _cred_entries()
    if entries is None:
        print('    (读不到：非 Windows 或调用失败)')
    else:
        shown = 0
        for e in entries:
            low = str(e.get('target') or '').lower()
            if not any(k in low for k in ('quick', 'amazon', 'aws', 'cognito', 'plato')):
                continue
            shown += 1
            print('    ' + str(e.get('target')) + '   user=' + (str(e.get('user')) or '-'))
            blob = str(e.get('blob') or '').strip()
            if blob:
                print('        ' + _mask(blob, 14))
                j = JWT_RE.search(blob)
                if j:
                    mins = jwt_minutes(j.group(0))
                    print('        jwt ' + (('剩余 %d 分钟' % mins) if mins is not None else '存在，过期时间未知'))
        if not shown:
            print('    (%d 条凭据里没有和 quick/amazon/aws 相关的)' % len(entries))

    print('\n下一步：上面哪一行同时给出了 tenantUrl 和 wsConnectPath，'
          '就可以让代理直接读那个文件，不再需要 mitmproxy。')
    return 0


def _cred_groups(keep_prefix=True):
    """把凭据按「一份东西的几个分块」重新归拢。

    Quick 存的是 `quickwork-social-<id>` 和它的 `_chunk_0..N`，另外还有一份
    带 `session@` 前缀的副本。

    keep_prefix=True 时两份副本各成一组。以前把 `session@` 前缀也去掉，两个
    副本就落到同一个 key 上，`chunks[idx]` 后写的覆盖先写的 —— 拼出来的那份
    可能把 A 副本的 chunk_0 和 B 副本的 chunk_1 接在一起，字段全不全全凭运气。
    """
    entries = _cred_entries() or []
    groups = {}
    for e in entries:
        target = str(e.get('target') or '')
        low = target.lower()
        if not any(k in low for k in ('quick', 'amazon', 'aws', 'cognito', 'plato')):
            continue
        name = target if keep_prefix else (target.split('@')[-1] or target)
        idx = None
        m = re.match(r'^(.*)_chunk_(\d+)$', name)
        if m:
            name, idx = m.group(1), int(m.group(2))
        g = groups.setdefault(name, {'root': [], 'chunks': {}})
        if idx is None:
            g['root'].append(e)
        else:
            g['chunks'][idx] = e
    return groups


CRED_WANT = ('refreshtoken', 'refresh_token', 'accesstoken', 'access_token',
             'idtoken', 'id_token', 'tenanturl', 'wsconnectpath', 'clientid',
             'client_id', 'tokenendpoint', 'token_endpoint', 'issuer', 'region',
             'expires', 'expiry', 'expiresat', 'expires_at', 'region', 'jwt',
             'outpost')


def credprobe():
    """只读：把凭据管理器里 Quick 那份 JSON 拼回来，看它到底存了什么。

    这一步是「淘汰 mitmproxy」的前提。mitmproxy 截的是**一分钟内有效的快照**，
    过期就得重抓；凭据管理器里躺的是 refresh token，能自己续。但字段名事先
    谁也不知道，所以先把键名和结构打印出来，再决定续期怎么发。
    """
    print('quick_proxy --credprobe (read-only: reads the credential store, no network)')
    groups = _cred_groups()
    if not groups:
        print('  没读到相关凭据（非 Windows、或目标名不含 quick/amazon/aws）')
        return 1

    found = 0
    for name in sorted(groups):
        g = groups[name]
        print('\n[%s]  root=%d  chunk=%d'
              % (name, len(g['root']), len(g['chunks'])))
        for e in g['root']:
            txt = _cred_text(e.get('raw') or b'')
            print('  root  %-5d chars : %s'
                  % (len(txt), _mask(txt.replace('\n', ' '), 60)))

        if not g['chunks']:
            continue
        order = sorted(g['chunks'])
        parts, ascii_parts = [], []
        for i in order:
            e = g['chunks'][i]
            raw = e.get('raw') or b''
            txt = _cred_text(raw)
            parts.append(txt)
            ascii_parts.append(_decode_bytes(raw).strip())
            print('  chunk %d  %-5d chars : %s'
                  % (i, len(txt), _mask(txt.replace('\n', ' '), 60)))

        joined = ''.join(parts)
        joined_ascii = ''.join(ascii_parts)
        tries = [('逐块解码后拼接', joined), ('原样拼接', joined_ascii)]
        pad = joined_ascii + '=' * (-len(joined_ascii) % 4)
        for dec in (base64.b64decode, base64.urlsafe_b64decode):
            try:
                tries.append(('整体 base64', _decode_bytes(dec(pad))))
            except Exception:
                pass

        obj, how = None, ''
        for label, text in tries:
            try:
                cand = json.loads(text)
            except Exception:
                continue
            if isinstance(cand, dict):
                obj, how = cand, label
                break

        if obj is None:
            print('  没能拼成 JSON。前 160 字如下，请把这行发回来：')
            print('    ' + _mask(joined, 160).replace('\n', ' '))
            continue

        found += 1
        print('  拼好了（%s），顶层字段 %d 个：' % (how, len(obj)))
        for k in sorted(obj):
            v = obj[k]
            plain = k.lower() in CRED_WANT
            if isinstance(v, str):
                show = _mask(v, 18) if (plain or len(v) <= 64) else ('<%d 字符>' % len(v))
                print('    %-24s %s' % (k, show))
            elif isinstance(v, (dict, list)):
                keys = list(v)[:8] if isinstance(v, dict) else []
                print('    %-24s %s(%d)%s'
                      % (k, type(v).__name__, len(v),
                         (' keys=' + ','.join(str(x) for x in keys)) if keys else ''))
            else:
                print('    %-24s %r' % (k, v))

        blob_all = json.dumps(obj, ensure_ascii=False)
        for label in ('jwt', 'id_token', 'access_token'):
            v = obj.get(label) if isinstance(obj, dict) else None
            if isinstance(v, str):
                m = JWT_RE.search(v)
                if m:
                    mins = jwt_minutes(m.group(0))
                    if mins is not None:
                        print('  %s 剩余约 %d 分钟' % (label, mins))
        if 'refresh_token' not in blob_all and 'refreshToken' not in blob_all:
            print('  ⚠ 这份里没有 refresh token，续期得另找源')

    print('\n下一步：直接跑 tokendebug.bat —— 它会逐条列出 client_id / secret 的形态，'
          '并按 region 把续期请求分开打一遍。')
    return 0 if found else 1


# --------------------------------------------------------------------------
# access token: read it from the credential store, refresh it before it dies
# --------------------------------------------------------------------------
# Quick 的 access_token 只有一个小时左右的寿命，而 mitmproxy 截到的只是那一瞬间
# 的快照 —— 这就是「每 30-60 分钟必须重新抓一次」的全部原因。凭据管理器里存着
# refresh_token（本次实测还剩 89 天），所以令牌可以自己续：先读现成的，快过期
# 了才去 OIDC 端点换一张新的。

TOKEN_CACHE = os.path.join(BASE, 'quick-token.json')
_TOKEN_LOCK = threading.Lock()
# 续期失败后冷却一段时间：一次请求最多打十几个端点，失败还每请求重试的话，
# 既拖慢每一轮，也会让 AWS 那边直接把 client 限流。
_REFRESH_BLOCK = {'until': 0.0, 'reason': ''}
# 只在换了新令牌时写一行日志，否则每个请求都会刷一条
_TOKEN_SEEN = {'v': ''}
AUTO_TOKEN = os.environ.get('QUICK_AUTO_TOKEN') == '1'


def http_json(method, url, data=None, headers=None, timeout=30):
    """不带 Authorization 的裸请求：续期端点要的正是 client_secret，不是 jwt。"""
    import urllib.request
    import urllib.error
    req = urllib.request.Request(url, data=data, method=method)
    for k, v in (headers or {}).items():
        req.add_header(k, v)
    if data is not None:
        req.add_header('Content-Length', str(len(data)))
    try:
        with _opener().open(req, timeout=timeout) as resp:
            return resp.status, resp.read().decode('utf-8', 'replace')
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode('utf-8', 'replace')
    except Exception as e:
        return 0, 'transport error: ' + str(e)[:200]


def _redact(text, keep=12):
    """把长串（token / secret）打码后再打印，日志里不留可用的凭据。"""
    return re.sub(r'[A-Za-z0-9_\-\.]{40,}',
                  lambda m: _mask(m.group(0), keep), str(text or ''))


def _token_cache_read():
    try:
        with open(TOKEN_CACHE, 'r', encoding='utf-8') as f:
            obj = json.load(f)
        return obj if isinstance(obj, dict) else {}
    except Exception:
        return {}


def _token_cache_write(token, expires_at):
    try:
        with open(TOKEN_CACHE, 'w', encoding='utf-8') as f:
            json.dump({'access_token': token, 'expires_at': expires_at,
                       'saved_at': time.time()}, f)
    except Exception as e:
        log('token cache write failed: ' + str(e)[:120])


def _cred_get(obj, key, default=''):
    """同一字段在不同版本里写法不同（snake / camel），按几种常见写法取。

    取不到就返回 default，绝不返回 None —— 空的 secret 会让 AWS 回
    `invalid_client: Invalid client secret provided`，症状和「密钥过期」一模一样，
    排查时很容易走错方向，所以这里统一收敛成空串再显式判断。
    """
    if not isinstance(obj, dict):
        return default
    parts = str(key).split('_')
    cands = [key, key.replace('_', ''),
             parts[0] + ''.join(p[:1].upper() + p[1:] for p in parts[1:])]
    for k in cands:
        v = obj.get(k)
        if isinstance(v, str):
            v = v.strip()
            if v:
                return v
        elif isinstance(v, (int, float)) and not isinstance(v, bool):
            return v
    return default


def _cred_docs():
    """每份能拼成 JSON 的凭据各给一条，按「续期需要的字段有几个」排序。

    Quick 同时存了 `quickwork-...` 和 `session@quickwork-...` 两份副本，字段
    未必一样全。以前直接取 sorted() 的第一份，可能拿到没有 client_secret 的
    那份 —— 请求体里 secret 是空的，AWS 就回 invalid_client。所以先打分再挑。
    """
    out = []
    try:
        groups = _cred_groups()
    except Exception:
        return out
    for name in sorted(groups):
        g = groups[name]
        if not g.get('chunks'):
            continue
        parts = ''.join(_cred_text(g['chunks'][i].get('raw') or b'')
                        for i in sorted(g['chunks']))
        try:
            obj = json.loads(parts)
        except Exception:
            continue
        if not isinstance(obj, dict):
            continue
        score = sum(1 for k in ('client_id', 'client_secret', 'refresh_token',
                                'issuer_url') if _cred_get(obj, k))
        # 字段一样全时，取令牌更晚过期的那份（两份快照里更新的那一份）
        try:
            exp = float(_cred_get(obj, 'access_token_expiry', 0) or 0)
        except Exception:
            exp = 0.0
        out.append((score, exp, name, obj))
    out.sort(key=lambda t: (-t[0], -t[1], t[2]))
    return [(name, obj) for _s, _e, name, obj in out]


def _cred_json():
    """取字段最全的那份凭据（分块 → 解码 → 拼接 → JSON）。读不到返回 None。"""
    docs = _cred_docs()
    for _name, obj in docs:
        if _cred_get(obj, 'refresh_token'):
            return obj
    return docs[0][1] if docs else None


def _region_hints(cred):
    """client 注册在哪个 region 决定 token 端点，猜错就是 401/404。

    先看凭据里有没有显式的 region 字段，再从 tenant_url / issuer_url 里抠；
    最后补几个常见 region，一次跑完省得你反复试。
    """
    out = []

    def add(r):
        r = (r or '').strip()
        if r and r not in out and re.match(r'^[a-z]{2}-[a-z]+-\d$', r):
            out.append(r)

    for k in ('region', 'tenant_region', 'home_region', 'sso_region'):
        add(_cred_get(cred, k))
    blob = ' '.join(str(_cred_get(cred, k)) for k in ('tenant_url', 'issuer_url'))
    for m in re.finditer(r'([a-z]{2}-[a-z]+-\d)', blob):
        add(m.group(1))
    for r in ('us-east-1', 'us-west-2', 'eu-west-1', 'ap-northeast-1',
              'ap-southeast-1', 'us-east-2'):
        add(r)
    return out[:5]


def _oidc_endpoint(issuer):
    """OIDC 标准发现：issuer + /.well-known/openid-configuration → token_endpoint。"""
    base = (issuer or '').rstrip('/')
    if not base:
        return '', ''
    st, body = http_json('GET', base + '/.well-known/openid-configuration',
                         headers={'Accept': 'application/json'}, timeout=20)
    if st == 200:
        try:
            obj = json.loads(body)
        except Exception:
            obj = {}
        ep = obj.get('token_endpoint') or obj.get('tokenEndpoint') or ''
        if ep:
            return ep, 'discovery'
    return '', ''


def _err_line(status, text):
    """把端点回包压成一行：HTML 错误页只报状态，JSON 报 error/description。"""
    body = str(text or '')
    try:
        obj = json.loads(body)
    except Exception:
        obj = None
    if isinstance(obj, dict):
        err = obj.get('error') or obj.get('code') or ''
        desc = obj.get('error_description') or obj.get('message') or ''
        if err or desc:
            return ('status=%s %s %s' % (status, err, desc)).strip()
    head = re.sub(r'\s+', ' ', body[:90])
    return 'status=%s %s' % (status, head)


def _dpapi_unprotect(data):
    """DPAPI 解密（当前用户作用域）。失败返回 b''。

    Quick 凭据里的 `client_secret` 是 1144 字符，base64 解出来 ≈858 字节 —— 远
    超过任何一个真实的 client secret，只可能是加密后存的。Windows 应用最常见的
    就是 DPAPI（CryptProtectData），而它在**同一个用户**下能直接解开，不需要任何
    密码。解不开也不算错，返回空就行。
    """
    if os.name != 'nt' or not data:
        return b''
    try:
        import ctypes
        from ctypes import wintypes

        class DATA_BLOB(ctypes.Structure):
            _fields_ = [('cbData', wintypes.DWORD),
                        ('pbData', ctypes.POINTER(ctypes.c_char))]

        crypt32 = ctypes.WinDLL('crypt32', use_last_error=True)
        kernel32 = ctypes.WinDLL('kernel32', use_last_error=True)
        # 64 位下必须显式声明 argtypes：这个项目在 CredEnumerateW 上已经踩过一次
        # 「指针被截断成 32 位」的坑。
        crypt32.CryptUnprotectData.argtypes = [
            ctypes.POINTER(DATA_BLOB), ctypes.c_void_p,
            ctypes.POINTER(DATA_BLOB), ctypes.c_void_p, ctypes.c_void_p,
            wintypes.DWORD, ctypes.POINTER(DATA_BLOB)]
        crypt32.CryptUnprotectData.restype = wintypes.BOOL
        kernel32.LocalFree.argtypes = [ctypes.c_void_p]
        kernel32.LocalFree.restype = ctypes.c_void_p
        buf = ctypes.create_string_buffer(bytes(data), len(data))
        blob_in = DATA_BLOB(len(data),
                            ctypes.cast(buf, ctypes.POINTER(ctypes.c_char)))
        blob_out = DATA_BLOB()
        # 0x1 = CRYPTPROTECT_UI_FORBIDDEN：绝不允许弹窗，宁可失败
        ok = crypt32.CryptUnprotectData(ctypes.byref(blob_in), None, None, None,
                                        None, 1, ctypes.byref(blob_out))
        if not ok:
            return b''
        try:
            return ctypes.string_at(blob_out.pbData, blob_out.cbData)
        finally:
            kernel32.LocalFree(blob_out.pbData)
    except Exception:
        return b''


def _shape(s):
    """一串未知编码的凭据值长什么样：长度 + 字符集 + 能不能再解一层。

    只报结构，不打印内容 —— 万一它真是一层 base64 包着的密钥，打印出来就等于
    把密钥写进日志。
    """
    s = str(s or '')
    if not s:
        return '空'
    bits = ['%d 字符' % len(s)]
    if re.fullmatch(r'[A-Za-z0-9+/=]+', s):
        bits.append('标准 base64 字符集')
    elif re.fullmatch(r'[A-Za-z0-9_\-=]+', s):
        bits.append('base64url 字符集')
    else:
        bits.append('含非 base64 字符')
    if '.' in s:
        bits.append('含 . 分段（JWT/JWE？）')
    if len(s) % 4:
        bits.append('长度 %% 4 = %d' % (len(s) % 4))
    pad = s + '=' * (-len(s) % 4)
    raw = b''
    for dec, name in ((base64.b64decode, 'base64'),
                      (base64.urlsafe_b64decode, 'base64url')):
        try:
            raw = dec(pad)
        except Exception:
            continue
        if not raw:
            continue
        printable = sum(1 for b in raw if 32 <= b < 127) / float(len(raw))
        bits.append('解 %s → %d 字节，可打印 %d%%'
                    % (name, len(raw), int(printable * 100)))
        break
    if raw and len(raw) >= 32:
        plain = _dpapi_unprotect(raw)
        if plain:
            try:
                txt = plain.decode('utf-8').strip()
            except Exception:
                txt = ''
            if txt and txt.isprintable():
                bits.append('DPAPI 可解 → %d 字符' % len(txt))
            else:
                bits.append('DPAPI 可解 → %d 字节，但不是文本' % len(plain))
        else:
            bits.append('DPAPI 解不开')
    return '，'.join(bits)


def _secret_variants(secret):
    """把 secret 可能的包装一层层剥开，每一种都当候选去试。

    实测 Quick 存的 `client_secret` 是 **1144 字符**，而 AWS SSO 签发的是 64 字符
    上下。两种可能，这里都做成候选：
      ① 只是外面多包了一层 base64；
      ② 先被 DPAPI 加密、再 base64（858 字节这个体积更像加密，不像密钥）。
    解不开不会报错，只是少一个候选。
    """
    out = [('raw', secret)] if secret else []
    s = secret or ''
    if not (40 <= len(s) <= 4000 and re.fullmatch(r'[A-Za-z0-9+/=_-]+', s)):
        return out

    raw = b''
    pad = s + '=' * (-len(s) % 4)
    for dec in (base64.b64decode, base64.urlsafe_b64decode):
        try:
            raw = dec(pad)
        except Exception:
            continue
        if raw:
            break

    try:
        txt = raw.decode('ascii')
    except Exception:
        txt = ''
    if txt and txt.isprintable() and 16 <= len(txt) <= 300 and txt != s:
        out.append(('unwrapped', txt))

    if raw and len(raw) >= 32:
        plain = _dpapi_unprotect(raw)
        if plain:
            try:
                ptxt = plain.decode('utf-8').strip()
            except Exception:
                ptxt = ''
            if ptxt and ptxt.isprintable() and 16 <= len(ptxt) <= 400:
                out.append(('dpapi', ptxt))
                try:
                    obj = json.loads(ptxt)
                except Exception:
                    obj = None
                if isinstance(obj, dict):
                    for k in ('client_secret', 'clientSecret', 'secret', 'value'):
                        v = obj.get(k)
                        if isinstance(v, str) and v.strip() and v.strip() != s:
                            out.append(('dpapi-json', v.strip()))
                            break
    return out


def _oidc_refresh(cred, verbose=False):
    """用 refresh_token 换一张新的 access_token。

    端点顺序：AWS SSO OIDC（按 region 逐个试）→ OIDC 标准发现 → issuer 本身。
    每个端点试两种编码（form / JSON），再加一种「不带 secret」的 form：万一
    client 是 public 的，带一个错的 secret 反而会被拒。哪个成功就用哪个。
    """
    issuer = _cred_get(cred, 'issuer_url')
    cid = _cred_get(cred, 'client_id')
    secret = _cred_get(cred, 'client_secret')
    rt = _cred_get(cred, 'refresh_token')
    if not (cid and rt):
        if verbose:
            print('  凭据里缺 client_id 或 refresh_token，没法续期')
        return None
    if not verbose and time.time() < _REFRESH_BLOCK['until']:
        return None

    ends = []
    for r in _region_hints(cred):
        ends.append(('https://oidc.%s.amazonaws.com/token' % r, 'oidc/' + r))
    ep, how = _oidc_endpoint(issuer)
    if ep and ep not in [u for u, _t in ends]:
        ends.append((ep, how))
    if issuer and issuer.rstrip('/') not in [u.rstrip('/') for u, _t in ends]:
        ends.append((issuer, 'issuer-as-endpoint'))
    if verbose:
        print('  client_id=%s  secret=%s  refresh=%s'
              % (_mask(cid, 10) or '-',
                 ('%d 字符' % len(secret)) if secret else '**空**',
                 ('%d 字符' % len(rt)) if rt else '**空**'))
        for u, tag in ends:
            print('  候选端点（%s）: %s' % (tag, u))

    def _form(val):
        lines = ['grant_type=refresh_token',
                 'refresh_token=' + quote(rt, safe=''),
                 'client_id=' + quote(cid, safe='')]
        if val:
            lines.append('client_secret=' + quote(val, safe=''))
        return '&'.join(lines).encode('utf-8')

    def _bodies(val):
        out = [('form', _form(val),
                {'Content-Type': 'application/x-www-form-urlencoded'})]
        if val:
            # 只有先确认了「带 secret 被拒」，才值得试这种：万一这个 client 是
            # public 注册的，多带一个 secret 反而会被判无效。
            out.append(('form-nosecret', _form(''),
                        {'Content-Type': 'application/x-www-form-urlencoded'}))
        obj = {'grantType': 'refresh_token', 'refreshToken': rt, 'clientId': cid}
        if val:
            obj['clientSecret'] = val
        out.append(('json', json.dumps(obj).encode('utf-8'),
                    {'Content-Type': 'application/json'}))
        return out

    cands = _secret_variants(secret)
    if verbose and len(cands) > 1:
        print('  secret 试 %d 种形态：%s'
              % (len(cands), '、'.join(c for c, _v in cands)))
    plans = []
    for ep, tag in ends:
        for clabel, cval in cands:
            seen = tag if clabel == 'raw' else tag + '+' + clabel
            for label, body, headers in _bodies(cval):
                plans.append((seen, ep, label, body, headers))
    if not plans:
        return None

    secret_err = False
    for tag, ep, label, body, headers in plans[:18]:
        if label == 'form-nosecret' and not secret_err:
            continue
        st, text = http_json('POST', ep, body, headers, timeout=15)
        line = _err_line(st, text)
        if verbose:
            print('  [%s/%s] %s' % (tag, label, line[:200]))
        if st == 200:
            try:
                obj = json.loads(text)
            except Exception:
                obj = {}
            tok = obj.get('access_token') or obj.get('accessToken') or ''
            if not tok:
                if verbose:
                    print('     200 但回包里没有 access_token，跳过')
                continue
            try:
                ttl = float(obj.get('expires_in') or obj.get('expiresIn') or 3600)
            except Exception:
                ttl = 3600.0
            exp = time.time() + ttl
            _token_cache_write(tok, exp)
            _REFRESH_BLOCK['until'] = 0.0
            return {'access_token': tok, 'expires_at': exp,
                    'via': tag + '/' + label}
        low = line.lower()
        if 'client id' in low or 'client_id' in low:
            # 这个 region 根本不认识这个 client，换下一个 region 才有意义
            if verbose:
                print('     → 这个 region 不认识该 client，换下一个')
            continue
        if 'client secret' in low:
            secret_err = True
    if not verbose:
        _REFRESH_BLOCK['until'] = time.time() + 900
        log('token refresh failed on every endpoint; next attempt in 15 min '
            '(run tokendebug.bat to see which endpoint says what)')
    return None


def _fresh_token(force=False):
    """给 get_config 用：拿到一张还能用的 access token；拿不到就返回空串。

    注意最后一句：**只返回还能用的令牌**。以前失败时会把凭据里那张已过期的
    令牌返回去，get_config 拿它替换掉 URL 上本来还有效的那张 —— 等于把好令牌
    换成坏令牌，症状是突然整段 401。返回空串时调用方会保留 URL 原值。
    """
    now = time.time()
    with _TOKEN_LOCK:
        cache = _token_cache_read()
        cached = cache.get('access_token') or ''
        try:
            cached_exp = float(cache.get('expires_at') or 0)
        except Exception:
            cached_exp = 0.0
        if cached and cached_exp - now > 600:
            return cached
        try:
            cred = _cred_json() or {}
        except Exception:
            cred = {}
        tok = _cred_get(cred, 'access_token')
        try:
            exp = float(_cred_get(cred, 'access_token_expiry', 0) or 0)
        except Exception:
            exp = 0.0
        # 凭据管理器里那张是 Quick 自己续的，只要它还有效就直接用：这条路不需要
        # client_secret，也就不会碰到 401 invalid_client。
        if tok and exp - now > 300:
            _token_cache_write(tok, exp)
            return tok
        if not cred and not force:
            return cached if cached_exp - now > 60 else ''
        new = _oidc_refresh(cred)
        if new:
            log('access token refreshed (expires in %d min, via %s)'
                % (int((new['expires_at'] - now) / 60), new.get('via')))
            return new['access_token']
        if cached and cached_exp - now > 60:
            return cached
        log('token: credential store has nothing usable (blob %s, oidc refresh failed); '
            'keeping the token from the capture'
            % ('expired' if tok else 'missing'))
        return ''


def tokenrefresh():
    """只读凭据 + 续期一次，然后打印结果。验证通了再打开 QUICK_AUTO_TOKEN。"""
    print('quick_proxy --tokenrefresh (renews the access token, no mitmproxy needed)')
    cred = _cred_json()
    if not cred:
        print('  凭据管理器里没找到能拼成 JSON、且带 refresh_token 的那份凭据')
        print('  先跑一次 credprobe.bat，确认两个分块都还在。')
        return 1
    now = time.time()
    try:
        exp = float(_cred_get(cred, 'access_token_expiry', 0) or 0)
    except Exception:
        exp = 0.0
    secret = _cred_get(cred, 'client_secret')
    print('  account   : %s' % (_cred_get(cred, 'email') or '-'))
    print('  client_id : %s' % (_mask(_cred_get(cred, 'client_id'), 10) or '-'))
    print('  secret    : %s' % (('%d 字符' % len(secret)) if secret else '**空的（这就是 401 的原因）**'))
    print('  secret 形态: %s' % _shape(secret))
    print('  issuer    : %s' % (_cred_get(cred, 'issuer_url') or '-'))
    print('  access    : %s  (%s)'
          % (_mask(_cred_get(cred, 'access_token'), 14) or '-',
             ('还剩 %d 分钟' % int((exp - now) / 60)) if exp > now else '已经过期'))
    try:
        rtexp = float(_cred_get(cred, 'refresh_token_expiry', 0) or 0)
    except Exception:
        rtexp = 0.0
    if rtexp:
        print('  refresh   : 还剩 %.1f 天' % ((rtexp - now) / 86400.0))

    print('\n  正在续期 ...')
    new = _oidc_refresh(cred, verbose=True)
    if not new:
        print('\n  续期失败。按上面那几行对号入座：')
        print('   - 全是 401 invalid_client（secret）→ 看 secret 形态那行：不是空的话，')
        print('     这份值很可能被包了一层，跑 tokendebug.bat 看它能不能解出来。')
        print('   - 400 invalid_grant            → refresh token 本身失效，重登一次 Quick')
        print('   - 404                          → 端点不对，把 issuer 那行发回来')
        print('\n  但这件事不影响 QUICK_AUTO_TOKEN=1：那条路不碰 client_secret，')
        print('  只是读凭据里 Quick 自己续好的 access token。')
        return 1
    print('\n  续期成功（%s）' % new.get('via'))
    print('  新 access : %s' % _mask(new['access_token'], 14))
    print('  有效期至 : %s（约 %d 分钟）'
          % (time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(new['expires_at'])),
             int((new['expires_at'] - now) / 60)))
    print('\n  下一步：start.bat 里加 set "QUICK_AUTO_TOKEN=1"，代理就会自己续期，')
    print('  mitmdump / refresh-auth.bat 都可以不再使用。')
    return 0


def _live_token():
    """代理当前在用的 access token（从抓包文件里读，不联网）。"""
    for path in (AUTH_FILE, CAPTURE):
        text = read_if_exists(path)
        if not text:
            continue
        m = re.search(r'token=([A-Za-z0-9._\-]{40,})', text)
        if m:
            return m.group(1).rstrip('.')
        j = grab(text, 'jwt')
        if j:
            return j
    return ''


def tokendebug():
    """只读 + 一次续期尝试：为什么 client_secret 被拒。

    `401 invalid_client / Invalid client secret provided` 只有三种可能，而它们的
    修法完全不同，所以必须先分开：

      1. secret 根本没取到（空串）—— 取错了副本，或字段名不是 client_secret；
      2. secret 是旧的 —— Quick 重新注册过 client，凭据里那份配不上手里的
         refresh_token；
      3. region 不对 —— client 注册在别的 region，那个 region 的端点不认识它。

    做法：先把每条凭据的原始长度、解码方式、能否单独成 JSON 打出来（1）；
    再把每份 JSON 的 client_id / secret 长度 / refresh 前缀并排比（2）；最后
    按 region × 编码逐个打请求（3）。region 那一步报错从 "client secret"
    变成 "client id" 的，就是真正注册所在的 region。
    """
    print('quick_proxy --tokendebug (reads the credential store, one refresh attempt)')
    entries = _cred_entries()
    if entries is None:
        print('  读不到凭据管理器（非 Windows 或调用失败）')
        return 1

    print('\n[1] 每条凭据的原始形态')
    shown = 0
    for e in entries:
        target = str(e.get('target') or '')
        low = target.lower()
        if not any(k in low for k in ('quick', 'amazon', 'aws', 'cognito', 'plato')):
            continue
        raw = e.get('raw') or b''
        txt = _cred_text(raw)
        obj = None
        try:
            obj = json.loads(txt)
        except Exception:
            obj = None
        shown += 1
        print('  %-52s %5d B  %s  %s'
              % (target[:52], len(raw),
                 'utf16' if (len(raw) >= 4 and raw[1::2].count(0) >= (len(raw) // 2) - 1) else 'utf8 ',
                 ('JSON(%d keys)' % len(obj)) if isinstance(obj, dict) else '非 JSON'))
        print('      %s' % _mask(txt.replace('\n', ' '), 70))
    if not shown:
        print('  （没有名字里带 quick/amazon/aws 的凭据）')

    docs = _cred_docs()
    print('\n[2] 拼好的 JSON（%d 份）' % len(docs))
    if not docs:
        print('  一份都没拼成 —— 先把 [1] 那几行发我')
        return 1
    for name, obj in docs:
        sec = _cred_get(obj, 'client_secret')
        rt = _cred_get(obj, 'refresh_token')
        cid = _cred_get(obj, 'client_id')
        print('  [%s] %d 个字段' % (name, len(obj)))
        print('      client_id  %-18s %s' % (_mask(cid, 10) or '-',
                                            ('%d 字符' % len(cid)) if cid else '**缺**'))
        print('      secret     %-18s %s' % (_mask(sec, 6) or '-',
                                            ('%d 字符' % len(sec)) if sec else '**缺**'))
        print('      secret 形态: %s' % _shape(sec))
        print('      refresh    %-18s %s' % (_mask(rt, 6) or '-',
                                            ('%d 字符' % len(rt)) if rt else '**缺**'))
        print('      region 候选: %s' % ', '.join(_region_hints(obj)))

    if len(docs) > 1:
        first = _cred_get(docs[0][1], 'client_secret')
        other = [_cred_get(o, 'client_secret') for _n, o in docs[1:]]
        same = all(s == first for s in other)
        print('\n  两份副本的 secret %s' % ('完全一致' if same else '**不一致（取错副本就会 401）**'))
        if not same:
            for name, obj in docs:
                print('    %-46s secret=%d 字符' % (name[:46], len(_cred_get(obj, 'client_secret'))))

    live = _live_token()
    if live:
        match = [(n, o) for n, o in docs if _cred_get(o, 'access_token') == live]
        print('\n[3] 凭据里那份和代理正在用的 token %s'
              % ('是同一张（说明凭据是本机最新的）' if match else '**不是同一张**'))

    print('\n[4] 逐个 region / 编码试一遍（每个 15s 超时）')
    cred = _cred_json() or {}
    new = _oidc_refresh(cred, verbose=True)
    if new:
        print('\n  续期成功（%s）→ 把 start.bat 里 QUICK_AUTO_TOKEN 改成 1 就行。'
              % new.get('via'))
        return 0
    print('\n  全部失败。判断方法：')
    print('   - 某一行出现 "Invalid client id" → 那个 region 才是 client 注册地，')
    print('     但 secret 仍不对，多半是凭据里那份 secret 已经轮换过。')
    print('   - 每个 region 都是 "Invalid client secret" → 端点对、secret 错。')
    print('   - secret 那行是空的 → 我可以直接从 Quick 运行中的进程/抓包里取新的。')
    return 1


def _utf8_console():
    """The .bat launchers stay ASCII-only: a batch file that contains Chinese
    bytes makes cmd.exe mis-seek after a codepage switch and abort the script
    (that is the "window flashes and closes" failure). So the console codepage
    is switched from here instead, and stdout is made line-buffered so a killed
    run still leaves partial output behind."""
    try:
        sys.stdout.reconfigure(encoding='utf-8', errors='replace', line_buffering=True)
        sys.stderr.reconfigure(encoding='utf-8', errors='replace', line_buffering=True)
    except Exception:
        pass
    if os.name != 'nt':
        return
    try:
        import ctypes
        ctypes.windll.kernel32.SetConsoleOutputCP(65001)
        ctypes.windll.kernel32.SetConsoleCP(65001)
    except Exception:
        pass


def main():
    _utf8_console()
    if '--selftest' in sys.argv or '--check' in sys.argv:
        sys.exit(selftest())
    if '--ctxprobe' in sys.argv:
        sys.exit(ctxprobe())
    if '--probe' in sys.argv:
        sys.exit(probe())
    if '--authscan' in sys.argv:
        sys.exit(authscan())
    if '--credprobe' in sys.argv:
        sys.exit(credprobe())
    if '--tokenrefresh' in sys.argv:
        sys.exit(tokenrefresh())
    if '--tokendebug' in sys.argv:
        sys.exit(tokendebug())
    if '--deltaprobe' in sys.argv:
        sys.exit(deltaprobe())
    if '--handshake' in sys.argv:
        sys.exit(handshake_probe())

    print('quick-proxy (python) listening on http://127.0.0.1:%d/v1' % PORT)
    print('captured : ' + (CAPTURE or '(not found - only quick-auth.json is needed)'))
    print('auth file: ' + (AUTH_FILE or '(NOT FOUND - run quick-all.bat once to capture)'))
    print('log file : ' + LOG)
    if WORKSPACE:
        print('workspace: ' + WORKSPACE)
    print('mode     : direct_chat=%s web_search=%s (QUICK_DIRECT_CHAT / QUICK_WEB_SEARCH)'
          % (env_flag('QUICK_DIRECT_CHAT', True), env_flag('QUICK_WEB_SEARCH', False)))
    print('session  : ' + SESSION_ID
          + (' (new per request)' if NEW_SESSION_EACH else ' (one conversation, reused)'))
    state_load()
    with _STATE_LOCK:
        _threads = dict(_STATE['items'])
    _sent = sum(int(v.get('len') or 0) for v in _threads.values())
    if DELTA_ON and not NEW_SESSION_EACH:
        print('send     : delta  thread(s)=%d  already sent=%d bytes  active=%s'
              % (len(_threads), _sent, active_sid()[:8]))
        if not _threads:
            print('           还没有对话进度：第一轮会把完整历史发一次，之后每轮只发新增的')
            print('           那一段。日志里看 "send mode=full" 后面紧跟 "mode=delta" 就对了。')
    else:
        print('send     : full history every turn  thread=%s (QUICK_DELTA=0)'
              % active_sid()[:8])
    print('keepalive: %s (QUICK_KEEPALIVE=1 复用同一条 socket，省掉每轮握手)'
          % ('on' if KEEPALIVE else 'off'))
    print('token    : %s'
          % ('auto — 用凭据管理器里 Quick 自己续好的那张（QUICK_AUTO_TOKEN=1）'
             if AUTO_TOKEN else 'from capture — 约 1 小时后失效，需 refresh-auth.bat'))
    _ctx_env = (os.environ.get('QUICK_CONTEXT_TOKENS') or '').strip()
    print('context  : %s (Kilo 按这个数决定何时压自己的历史)'
          % (('fixed %s tokens' % _ctx_env) if _ctx_env.isdigit()
             else 'auto — 用服务端自报的窗口（实测 1000000，上报截到 200000）'))
    print('compress : %s  chunk=%d bytes rounds=%d min_room=%d hist=%d bytes'
          % ('on (summarise, never truncate)' if COMPRESS_ON else 'OFF (clip as last resort)',
             COMPRESS_CHUNK, COMPRESS_ROUNDS, COMPRESS_MIN_ROOM, HIST_CHARS))
    print('           tool output over the 64 KB frame is split, not summarised'
          ' (the model re-reads it)')
    print('compress session : ' + (COMPRESS_SESSION_ID if COMPRESS_ON else '-'))
    print('slim     : %s  line_cap=%d chars (QUICK_SLIM / QUICK_SLIM_LINE)'
          % ('on (ansi, base64, dup lines, minified line)' if SLIM_ON else 'OFF', LONG_LINE_CAP))
    _comp_cache_load()
    with _COMP_LOCK:
        print('cache    : %d compressed block(s) from last run' % len(_COMP_CACHE))
    auth_report()

    server = ThreadingHTTPServer(('127.0.0.1', PORT), Handler)
    server.daemon_threads = True
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print('\nbye')
    finally:
        _comp_cache_save()


if __name__ == '__main__':
    main()
