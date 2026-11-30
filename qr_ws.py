#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Quick WebSocket 客户端、帧编解码、热连接池与 ask_quick 轮次驱动。"""

import base64
import json
import os
import re
import select
import socket
import struct
import threading
import time
import uuid
from urllib.parse import urlsplit

from qr_common import (KEEPALIVE, LAST_CTX, MAX_BYTES, MAX_PROMPT,
                       NEW_SESSION_EACH, STATE_DIR, TIMEOUT_MS, _SSL,
                       active_sid, jdump, log, nbytes)
from qr_auth import AUTO_TOKEN, get_config, get_config_async
from qr_magpie import _js_json, mg_set_instructions

LAST_CLIPPED = {'v': False}      # 这一轮客户端的 system 文本是否被截过（上游 clippedSystem）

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


def normalize_agent_mode(mode):
    """Quick 界面显示 Smart / Balanced / Fast，协议层 agent_mode 为全小写；
    同时把常见拼写 balance 兼容为 balanced。"""
    m = str(mode or '').strip().lower()
    if m == 'balance':
        return 'balanced'
    return m or 'smart'


def build_user_message(prompt, cfg, session_id, attachments, agent_mode='', system=None, custom=''):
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
        'agent_mode': normalize_agent_mode(agent_mode or os.environ.get('QUICK_AGENT_MODE') or 'smart'),
        'thinking_effort': (os.environ.get('QUICK_THINKING') or 'medium').strip().lower() or 'medium',
        'user_timezone': os.environ.get('QUICK_TZ') or 'UTC',
        'user_locale': os.environ.get('QUICK_LOCALE') or 'en',
        'custom_prompt': None,
        'chat_agent_id': None,
        'auto_routing': False,
        # this side is a text backend, not Quick's local agent: leaving the
        # agent surface on is what produces "I'll search your project first"
        'web_search_enabled': env_flag('QUICK_WEB_SEARCH', False),
        'direct_chat': env_flag('QUICK_DIRECT_CHAT', False),
        'voice_mode': False,
        'voice_id': 'matthew',
        'tts_speed': 1.1,
    }
    if attachments:
        payload['attachments'] = attachments
    if system is not None:
        # magpie 的 setInstructions（带工具的请求才走这里）：客户端的 system 文本和
        # 「Calling context」一起放进 custom_prompt，system_prompt 固定成那一句话。
        # 放在 attachments 之后算，是因为整帧预算要把附件也算进去。
        payload['web_search_enabled'] = False
        clipped = bool(mg_set_instructions(payload, system, custom, session_id))
        LAST_CLIPPED['v'] = clipped
        if getattr(_TL, 'active', False):
            _TL.clipped = clipped
    return {'type': 'user_message', 'payload': payload}


def _ws_xor(data, mask):
    if not data:
        return b''
    n = len(data)
    rep = (mask * ((n // 4) + 1))[:n]
    return (int.from_bytes(data, 'big') ^ int.from_bytes(rep, 'big')).to_bytes(n, 'big')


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
        try:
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
                        hint = ('\n  令牌被服务端拒绝了（现在用的是凭据管理器里那张，'
                                'QUICK_AUTO_TOKEN=1）。\n'
                                '  分辨方法：把 start.bat 里 QUICK_AUTO_TOKEN 改成 0 再跑一次 ——\n'
                                '   改 0 能连  → 问题在凭据里那张令牌，看日志里 token 那行的长度；\n'
                                '   改 0 也 401 → 问题在抓包那份（quick-auth.json）本身，'
                                '在 Quick 客户端里发一句话让它刷新。')
                    else:
                        hint = ('\n  这是凭据过期（token 在 URL 里，有效期很短），不是代码问题。\n'
                                '  修复：双击 capture\\refresh-auth.bat，按提示在 Quick 客户端里发一句话，\n'
                                '        看到 NEW credentials captured 之后，再重跑 probe.bat。\n'
                                '  或者直接设回 QUICK_AUTO_TOKEN=1，改走凭据管理器。')
                raise RuntimeError('WebSocket handshake failed: ' + first + hint)
            self.buf = head.split(b'\r\n\r\n', 1)[1]
        except Exception:
            try:
                (self.sock or raw).close()
            except Exception:
                pass
            self.sock = None
            raise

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
        masked = _ws_xor(payload, mask)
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
            data = _ws_xor(data, mask)
        return fin, opcode, data

    def recv_message(self):
        chunks = []
        while True:
            fin, opcode, data = self._recv_frame()
            if opcode == 0x8:
                if len(data) >= 2:
                    code = struct.unpack('!H', data[:2])[0]
                    reason = data[2:].decode('utf-8', 'replace')
                    raise RuntimeError('WebSocket closed by peer (code=%d reason=%s)' % (code, reason))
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


class ClientDisconnected(Exception):
    """下游 HTTP 客户端提前断开连接，需要立刻停止服务端生成。"""
# Quick 每轮都会推一条 turn_usage，里面是真的 token 计数——这是唯一能反推
# 服务端上下文的硬数据，所以留着给 /v1/models、usage 和 --ctxprobe 用。
LAST_USAGE = {}
_TL = threading.local()


def _turn_reset():
    _TL.active = False
    _TL.blocked = False
    _TL.clipped = False
    _TL.usage = {}
    _TL.reasoning = ''
    _TL.on_reasoning = None
    LAST_BLOCKED['v'] = False
    LAST_CLIPPED['v'] = False


def _set_reasoning_cb(fn):
    _TL.on_reasoning = fn


def _turn_reasoning():
    if getattr(_TL, 'active', False):
        return getattr(_TL, 'reasoning', '') or ''
    return ''


def _turn_blocked():
    if getattr(_TL, 'active', False):
        return bool(getattr(_TL, 'blocked', False))
    return bool(LAST_BLOCKED['v'])


def _turn_clipped():
    if getattr(_TL, 'active', False):
        return bool(getattr(_TL, 'clipped', False))
    return bool(LAST_CLIPPED['v'])


def _turn_usage():
    if getattr(_TL, 'active', False):
        return getattr(_TL, 'usage', {}) or {}
    return LAST_USAGE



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



# 一条 thread 一条热连接。真客户端就是一条 socket 连发多条 user_message，
# 我们以前每轮重连（TLS + WS 握手 0.3-0.7 秒），纯浪费。
_WARM = {}
_WARM_LOCK = threading.RLock()
_WARM_AGE = 60.0


def _warm_drop(sid=None):
    with _WARM_LOCK:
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
    with _WARM_LOCK:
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
    with _WARM_LOCK:
        _warm_drop(sid)
        for k in list(_WARM):
            if time.time() - _WARM.get(k, {}).get('at', 0) > _WARM_AGE:
                _warm_drop(k)
        _WARM[sid] = {'ws': ws, 'url': cfg['url'], 'at': time.time()}
        n_warm = len(_WARM)
    log('ws kept warm for this thread (%d socket(s) pooled)' % n_warm)


PING_INTERVAL_S = float(os.environ.get('QUICK_PING_INTERVAL') or 25.0)


def _send_ping(ws):
    ws.send(encode_input({'type': 'ping',
                          'payload': {'timestamp': int(time.time() * 1000)}}))
    log('sent ping keepalive')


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


def ask_quick(prompt, on_delta=None, attachments=None, session_id=None, attempt=0,
              agent_mode='', custom='', system=None, salvage=None):
    """system：magpie 路径里客户端的 system 文本（见 build_user_message）。
    salvage：magpie 的原生工具调用抢救，形如
    {'canon': 名字 -> 客户端工具名或 None, 'calls': [], 'pending': set(), 'ids': set()}；
    不传就是旧行为。"""
    if time.time() < AUTH_FAIL['until']:
        # 刚被 401 拒过：别再连，直接把原因交给 Kilo，别让用户等一分钟才看到错
        raise RuntimeError('Quick 拒绝了这次连接（%s）。30 秒内不再重试，'
                           '先跑 handshake.bat 确认令牌。' % (AUTH_FAIL['why'] or '401'))
    prompt = clip_prompt(prompt)
    if system is None:
        custom = clip_prompt(custom) if custom else ''
    # 落盘用的「实际发出去的 custom_prompt」：magpie 路径 = custom + 客户端 system 文本
    custom_out = (((custom + '\n\n') if custom else '') + system) if system else custom
    # 把实际发给上游的提示词落盘一份，方便核对中性化/协议段到底长什么样。
    try:
        with open(os.path.join(STATE_DIR, 'last-prompt.txt'), 'w',
                  encoding='utf-8', errors='replace') as _f:
            _f.write(('attachments=%d custom_prompt_bytes=%d\n\n' %
                      (len(attachments or []), nbytes(custom_out))).strip() + '\n' + str(prompt)[:200000]
                     + ('\n\n===== custom_prompt =====\n' + custom_out[:20000] if custom_out else ''))
    except Exception:
        pass
    # URL / thread_id / 已发送进度三者必须指向同一条会话，否则会串线
    sid = session_id or (str(uuid.uuid4()) if NEW_SESSION_EACH else active_sid())

    # URL 上的 workingSessionId 和 user_message 的 thread_id 必须是同一条
    cfg = get_config_async(sid)
    LAST_BLOCKED['v'] = False
    _TL.active = True
    _TL.blocked = False
    _TL.clipped = False
    _TL.usage = {}
    _TL.reasoning = ''
    host = urlsplit(cfg['url']).netloc
    log('ask start prompt_len=%d prompt_bytes=%d custom_bytes=%d attachments=%d host=%s sid=%s'
        % (len(prompt), len(prompt.encode('utf-8')), nbytes(custom),
           len(attachments or []), host, sid[:8]))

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
                ws.send(encode_input(build_user_message(prompt, cfg, sid, attachments, agent_mode,
                                                         system=system, custom=custom)))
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
        deadline = started + TIMEOUT_MS / 1000.0
        ping_interval = float(PING_INTERVAL_S)
        next_ping = started + ping_interval if ping_interval > 0 else float('inf')
        while True:
            now = time.time()
            rem = deadline - now
            if rem <= 0:
                _stop_turn(ws, sid)
                raise RuntimeError('Quick chat timeout after %dms' % TIMEOUT_MS)
            if ping_interval > 0 and now >= next_ping:
                _send_ping(ws)
                next_ping = time.time() + ping_interval
            if ws.sock:
                has_buffered = bool(getattr(ws, 'buf', b''))
                if not has_buffered and hasattr(ws.sock, 'pending'):
                    try:
                        has_buffered = ws.sock.pending() > 0
                    except Exception:
                        has_buffered = False
                if not has_buffered:
                    wait_s = min(rem, max(0.05, next_ping - time.time())) if ping_interval > 0 else rem
                    try:
                        r, _, _ = select.select([ws.sock], [], [], wait_s)
                    except (AttributeError, TypeError, ValueError, OSError):
                        r = [ws.sock]
                    if not r:
                        continue
                ws.sock.settimeout(max(0.5, deadline - time.time()))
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
                _TL.blocked = True
                log('GUARDRAIL_BLOCKED: Quick safety check rejected the prompt material')
            if ftype == 'error':
                log('upstream_error=' + jdump(decoded)[:800])
                detail = decoded.get('detail') or decoded.get('payload') or {}
                code = (detail.get('code') if isinstance(detail, dict) else None) or decoded.get('code') or ''
                msg = (detail.get('message') if isinstance(detail, dict) else None) or decoded.get('message') or ''
                if code == 'FrameTooLarge':
                    raise RuntimeError(
                        'Quick 拒收了这一条：消息超过 64 KB 单帧上限（本次 %d 字节），'
                        '根本没有发给模型。调低 QUICK_MAX_BYTES 或减少注入的文件。'
                        % len(prompt.encode('utf-8')))
                if code or msg:
                    raise RuntimeError('Quick upstream error (%s): %s'
                                       % (code or 'error', msg or jdump(decoded)[:300]))
                break
            if ftype == '_transport_rejected':
                log('transport rejected; retrying once on a fresh socket (same thread)')
                try:
                    ws.close()
                except Exception:
                    pass
                if attempt == 0:
                    return ask_quick(prompt, on_delta, attachments, sid, 1, agent_mode, custom,
                                     system, salvage)
                raise RuntimeError('Quick 拒绝了这次传输（_transport_rejected，重试一次仍失败）。'
                                   ' 在 Quick 客户端里点一下让会话刷新，再发一次即可。')
            if ftype == 'session_established' and not sent_user:
                sent_user = True
                log('session established, sending user_message')
                ws.send(encode_input(build_user_message(prompt, cfg, sid, attachments, agent_mode,
                                                         system=system, custom=custom)))
                log('user_message sent (binary)')
                continue
            payload = decoded.get('payload') or {}
            # magpie：模型有时会走它自己的原生函数调用通道去调「客户端工具」。Quick
            # 那边没有这个工具，会回 Unknown tool，然后模型把整段改写成文字（上游实测
            # 一次要 285 秒）。这里把它抢救成一次正常调用，并在这一步结束（turn_usage，
            # 或抢救的那条调用有了结果）时停掉这一轮。
            if salvage is not None and isinstance(payload, dict):
                if ftype == 'tool_start' and payload.get('tool_id'):
                    if salvage['canon'](payload.get('tool_name')):
                        salvage['pending'].add(payload['tool_id'])
                elif ftype == 'tool_arguments':
                    tid_ = payload.get('tool_id')
                    if tid_:
                        salvage['pending'].discard(tid_)
                    canon = salvage['canon'](payload.get('tool_name'))
                    args_obj = payload.get('arguments')
                    args_str = _js_json(args_obj) if isinstance(args_obj, dict) else ''
                    is_cloud_att = ('attached_files/' in args_str or '/data/s3files/' in args_str)
                    if (canon and not is_cloud_att and not (tid_ and tid_ in salvage['ids'])
                            and isinstance(args_obj, dict)):
                        if tid_:
                            salvage['ids'].add(tid_)
                        salvage['calls'].append({'name': canon,
                                                 'arguments': args_str})
                        log('salvaged native client tool call: %s' % canon)
                elif ftype == 'tool_result' and payload.get('tool_id') in salvage['ids']:
                    if not salvage['pending']:
                        log('salvaged call got its result; stopping the turn')
                        _stop_turn(ws, sid)
                        ok = True
                        break
            if ftype == 'turn_usage':
                LAST_USAGE.clear()
                if isinstance(payload, dict):
                    LAST_USAGE.update(payload)
                    _TL.usage = dict(payload)
                    cw = payload.get('context_window')
                    if isinstance(cw, (int, float)) and cw > 10000:
                        if LAST_CTX['v'] != int(cw):
                            LAST_CTX['v'] = int(cw)
                            log('server context_window=%d tokens' % int(cw))
                log('turn_usage raw=%s (Quick 报的不是真 token 数，只作参考)'
                    % jdump(payload)[:300])
                if salvage is not None and salvage['calls']:
                    _stop_turn(ws, sid)
                    ok = True
                    break
                continue
            if ftype == 'message_start':
                log('message_start ' + jdump(payload)[:400])
            if ftype == 'thinking_delta' and isinstance(payload.get('delta'), str):
                _TL.reasoning = (getattr(_TL, 'reasoning', '') or '') + payload['delta']
                rcb = getattr(_TL, 'on_reasoning', None)
                if callable(rcb):
                    rcb(payload['delta'])
                continue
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
    except ClientDisconnected:
        log('client disconnected; sending stop_generation')
        _stop_turn(ws, sid)
        raise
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


