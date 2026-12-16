#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Amazon Quick -> OpenAI compatible API (stdlib only).

Kilo Code -> http://127.0.0.1:8767/v1 -> Quick bidirectional WebSocket.

运行时主体。通过 quick_proxy.py 启动（.bat 和 PyInstaller 的入口都是它）；
底层模块已拆至 qr_magpie / qr_ws / qr_workspace，这里保留 HTTP/SSE 路由及
完整导出表以兼容 qr_diagnostics 等既有导入。
"""

from collections import deque
import json
import math
import os
import re
import sys
import tempfile
import threading
import time
import uuid
import qr_protocols as proto
import qr_providers as providers
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit

# 允许直接 ``python qr_runtime.py``：此时本模块叫 __main__，底部导入 qr_auth
# 时它会按文件名再导入一次 qr_runtime。先注册别名，保证只有一份运行时状态。
if __name__ == '__main__':
    sys.modules.setdefault('qr_runtime', sys.modules[__name__])

import qr_common
from qr_common import *  # noqa: F401,F403
from qr_common import _SSL, _STATE, _STATE_LOCK, _STORE_ON  # noqa: F401
from qr_auth import (AUTO_TOKEN, auth_report, get_config, get_config_async,
                     jwt_minutes, token_minutes, tokenrefresh, tokendebug)
from qr_magpie import *  # noqa: F401,F403
from qr_magpie import (_MgThreadDead, _js_json, _js_str, _js_true, _js_typeof,
                       _mg_env_num, _mg_is_tool, _mg_last_assistant,
                       _mg_no_fresh_retry, _mg_sha256, _mg_tool_head)
from qr_ws import *  # noqa: F401,F403
from qr_ws import (_TL, _WARM, _WARM_LOCK, _qs, _set_reasoning_cb, _stop_turn,
                   _turn_blocked, _turn_clipped, _turn_reasoning, _turn_reset,
                   _turn_usage, _warm_drain, _warm_drop, _warm_put, _warm_take,
                   _ws_xor)
from qr_workspace import *  # noqa: F401,F403
from qr_workspace import (_COMP_CACHE, _COMP_LOCK, _comp_cache_load,
                          _comp_cache_save, _ensure_workspace_from_messages)

# 累计用量：界面/客户端通过 GET /v1/stats 读取，同时落盘 quick-stats.json。
STATS = {'requests': 0, 'prompt_chars': 0, 'answer_chars': 0,
         'prompt_tokens': 0, 'completion_tokens': 0,
         'cache_read_tokens': 0, 'cache_write_tokens': 0,
         'resolved_model': '',
         'last_model': '', 'last_mode': '', 'last_at': 0,
         'context_window': 0, 'threads': 0, 'sent_bytes': 0}
_RESP_CACHE = {}
_RESP_CACHE_LOCK = threading.Lock()
_STATS_LOCK = threading.Lock()
_REQ_RING = deque(maxlen=500)
_REQ_LOADED = {'v': False}
_STARTED_AT = time.time()
STATS_FILE = os.path.join(os.path.dirname(LOG), 'quick-stats.json')
CLIENT_LOG = os.path.join(os.path.dirname(LOG), 'quick-client.jsonl')
REQUEST_LOG = os.path.join(os.path.dirname(LOG), 'quick-requests.jsonl')


def _req_ring_load():
    if _REQ_LOADED['v']:
        return
    _REQ_LOADED['v'] = True
    try:
        with open(REQUEST_LOG, 'r', encoding='utf-8') as f:
            tail = deque(f, maxlen=500)
        for line in tail:
            line = line.strip()
            if line:
                try:
                    _REQ_RING.append(json.loads(line))
                except Exception:
                    pass
    except Exception:
        pass


def _usage_pair(prompt_chars, answer_chars, usage=None):
    raw_u = _turn_usage() if usage is None else usage
    u = usage_nums(raw_u) if raw_u else {}
    p = int(u.get('prompt_tokens') or 0)
    c = int(u.get('completion_tokens') or 0)
    if p < 20 and prompt_chars:
        p = max(1, int(prompt_chars / 3))
    if c < 1 and answer_chars:
        c = max(1, int(answer_chars / 3))
    return p, c


def record_usage(prompt_chars, answer_chars, model='', mode='', path='', status=200,
                 duration_ms=0, usage=None):
    p, c = _usage_pair(prompt_chars, answer_chars, usage=usage)
    raw_u = _turn_usage() if usage is None else usage
    if isinstance(raw_u, dict):
        resolved = str(raw_u.get('resolved_model_id') or raw_u.get('served_model_id') or '')
        cache_read = int(raw_u.get('cache_read_tokens') or 0)
        cache_write = int(raw_u.get('cache_write_tokens') or 0)
    else:
        resolved, cache_read, cache_write = '', 0, 0
    rec = {'ts': int(time.time()), 'path': path, 'status': int(status or 0),
           'model': str(model or ''), 'resolved_model': resolved, 'mode': str(mode or ''),
           'prompt_chars': int(prompt_chars or 0), 'answer_chars': int(answer_chars or 0),
           'prompt_tokens': p, 'completion_tokens': c,
           'cache_read_tokens': cache_read, 'cache_write_tokens': cache_write,
           'duration_ms': int(duration_ms or 0)}
    with _STATS_LOCK:
        _req_ring_load()
        _REQ_RING.append(rec)
        STATS['requests'] += 1
        STATS['prompt_chars'] += int(prompt_chars or 0)
        STATS['answer_chars'] += int(answer_chars or 0)
        STATS['prompt_tokens'] += p
        STATS['completion_tokens'] += c
        STATS['cache_read_tokens'] += cache_read
        STATS['cache_write_tokens'] += cache_write
        if resolved:
            STATS['resolved_model'] = resolved
        STATS['last_model'] = str(model or '')
        STATS['last_mode'] = str(mode or '')
        STATS['last_at'] = int(time.time())
        STATS['context_window'] = int(LAST_CTX.get('v') or 0)
        with _STATE_LOCK:
            STATS['threads'] = len(_STATE['items'])
            STATS['sent_bytes'] = sum(int(v.get('len') or 0)
                                      for v in _STATE['items'].values())
        snap = dict(STATS)
        ring_snap = list(_REQ_RING)
    try:
        atomic_write_json(STATS_FILE, snap)
    except Exception:
        pass
    try:
        if os.path.exists(REQUEST_LOG) and os.path.getsize(REQUEST_LOG) > 2 * 1024 * 1024:
            parent = os.path.dirname(os.path.abspath(REQUEST_LOG))
            if parent:
                os.makedirs(parent, exist_ok=True)
            import tempfile
            fd, tmp = tempfile.mkstemp(dir=parent, suffix='.tmp')
            try:
                with os.fdopen(fd, 'w', encoding='utf-8') as f:
                    for item in ring_snap:
                        f.write(jdump(item) + '\n')
                os.replace(tmp, REQUEST_LOG)
            except Exception:
                try:
                    os.unlink(tmp)
                except Exception:
                    pass
                raise
        else:
            with open(REQUEST_LOG, 'a', encoding='utf-8') as f:
                f.write(jdump(rec) + '\n')
    except Exception:
        pass


def normalize_messages(payload):
    """通用适配：OpenAI 用 messages；不少客户端用 input/prompt/query/content。
    统一成 OpenAI 的 messages 列表，认不出就返回 []（由调用方留证）。"""
    msgs = payload.get('messages') if isinstance(payload, dict) else None
    if isinstance(msgs, list):
        return msgs
    if not isinstance(payload, dict):
        return []
    for key in ('input', 'prompt', 'query', 'content', 'text'):
        v = payload.get(key)
        if isinstance(v, str) and v.strip():
            return [{'role': 'user', 'content': v}]
        if isinstance(v, list) and v:
            return v
    return []


def dump_client_request(path, payload):
    """认不出的客户端请求留一份证据，方便照着补适配。"""
    try:
        rec = {'path': path, 'keys': sorted(payload.keys()) if isinstance(payload, dict) else [],
               'body': str(payload)[:4000]}
        with open(CLIENT_LOG, 'a', encoding='utf-8') as f:
            f.write(jdump(rec) + '\n')
        log('unknown client request -> ' + CLIENT_LOG)
    except Exception:
        pass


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


def usage_block(prompt_chars=0, answer_chars=0, usage=None):
    """Quick 的 turn_usage 不是真 token 数（实测 prompt_tokens 恒为个位数，
    completion_tokens 正好等于回答的字符数），所以太小/为零时按 3 字符≈1 token
    估一个，至少 Kilo 那边的用量显示不会是 0。"""
    p, c = _usage_pair(prompt_chars, answer_chars, usage=usage)
    raw_u = _turn_usage() if usage is None else usage
    return {'prompt_tokens': p, 'completion_tokens': c,
            'total_tokens': int((usage_nums(raw_u) if raw_u else {}).get('total_tokens') or (p + c))}



# --------------------------------------------------------------------------
# HTTP API
# --------------------------------------------------------------------------

class _HTTPServer(ThreadingHTTPServer):
    # Windows 下 SO_REUSEADDR 会让两个进程同时绑同一个端口，出现「停掉一个、
    # 另一个还在服务」的假象；这里改成独占绑定，第二个实例会直接报错。
    allow_reuse_address = False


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
        cap = getattr(self, '_capture', None)
        if cap is not None:
            cap.append((status, obj))
            return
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
            return True
        except (BrokenPipeError, ConnectionAbortedError, ConnectionResetError, OSError):
            self._client_gone = True
            return False
        except Exception:
            return False

    def _sse_event(self, event_name, obj):
        try:
            self.wfile.write(('event: %s\ndata: %s\n\n' % (event_name, jdump(obj))).encode('utf-8'))
            self.wfile.flush()
            return True
        except (BrokenPipeError, ConnectionAbortedError, ConnectionResetError, OSError):
            self._client_gone = True
            return False
        except Exception:
            return False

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
            active = providers.active_provider()
            if active.get('type') == 'openai':
                pid = str(active.get('id') or '').strip()
                models = [str(m or '').strip() for m in (active.get('models') or []) if str(m or '').strip()]
                if models:
                    model_list = [{'id': m, 'object': 'model', 'owned_by': pid} for m in models]
                else:
                    model_list = [{'id': pid or MODEL, 'object': 'model', 'owned_by': pid or 'openai'}]
                return self._json(200, {'object': 'list', 'data': model_list})
            return self._json(200, {'object': 'list', 'data': [
                {'id': MODEL, 'object': 'model', 'owned_by': 'quick-ws-reverse',
                 'context_length': ctx, 'max_model_len': ctx,
                 'context_window': ctx,
                 'top_provider': {'context_length': ctx}},
            ]})
        if path == '/v1/stats':
            with _STATS_LOCK:
                obj = dict(STATS)
            obj['host'] = HOST
            obj['port'] = PORT
            obj['pid'] = os.getpid()
            obj['uptime_s'] = int(time.time() - _STARTED_AT)
            return self._json(200, obj)
        if path == '/v1/requests':
            try:
                n = int((urlsplit(self.path).query or '').split('n=')[-1].split('&')[0])
            except Exception:
                n = 50
            with _STATS_LOCK:
                _req_ring_load()
                rows = list(_REQ_RING)
            return self._json(200, {'requests': rows[-max(1, min(n, 500)):]})
        if path == '/v1beta/models':
            return self._json(200, {'models': [{'name': 'models/' + MODEL}]})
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
        self._client_gone = False
        path = urlsplit(self.path).path
        try:
            payload = json.loads(self._body() or '{}')
        except Exception as e:
            return self._json(400, {'error': {'message': 'bad json: ' + str(e)}})
        try:
            if path == '/v1/messages':
                return self._anthropic(payload)
            if path == '/v1/messages/count_tokens':
                n = sum(proto.estimate_tokens(m.get('content')) for m in (payload.get('messages') or []))
                return self._json(200, {'input_tokens': n})
            if path == '/v1/responses':
                return self._responses(payload)
            if path.startswith('/v1beta/models/') and path.endswith(':countTokens'):
                return self._json(200, {'totalTokens': proto.gemini_tokens(payload)})
            if path.startswith('/v1beta/models/') and ':' in path:
                return self._gemini(payload, path)
            if path != '/v1/chat/completions':
                # 通用适配：别的客户端路径也收，能解析就服务，认不出就留证。
                log('generic adapter: POST %s' % path)
            self._chat(payload, path)
        except ClientDisconnected:
            log('client disconnected; request aborted')
        except Exception as e:
            log('error ' + str(e))
            self._json(500, {'error': {'message': str(e), 'type': 'quick_ws_error'}})

    def _invoke_openai(self, payload, path='/v1/chat/completions'):
        req = dict(payload)
        req['stream'] = False
        old_cap = getattr(self, '_capture', None)
        cap = []
        self._capture = cap
        try:
            self._chat(req, path)
        finally:
            self._capture = old_cap
        if not cap:
            raise RuntimeError('internal dispatch returned no response')
        status, obj = cap[-1]
        if status != 200:
            err = (obj.get('error') or {}).get('message') if isinstance(obj, dict) else ''
            raise RuntimeError(err or ('HTTP %s' % status))
        return obj

    def _call_openai(self, payload):
        return self._invoke_openai(payload)

    def _anthropic(self, p):
        req = proto.anthropic_to_openai(p)
        model = p.get('model') or MODEL
        out = proto.openai_to_anthropic(self._invoke_openai(req, '/v1/messages'), model)
        if p.get('stream'):
            self._sse_start()
            for ev in proto.anthropic_events(out, model):
                self._sse_event(ev['type'], ev)
            return
        return self._json(200, out)

    def _responses(self, p):
        req = proto.responses_to_openai(p)
        prev = p.get('previous_response_id')
        if prev:
            with _RESP_CACHE_LOCK:
                cached = _RESP_CACHE.get(prev)
            if cached:
                req['messages'] = list(cached) + req['messages']
        model = p.get('model') or MODEL
        out = proto.openai_to_responses(self._invoke_openai(req, '/v1/responses'), model)
        assistant_msg = {
            'role': 'assistant',
            'content': ''.join(
                c.get('text', '') for o in out['output'] if o['type'] == 'message'
                for c in o['content']) or None,
        }
        tcs = [
            {'id': o.get('call_id') or '', 'type': 'function',
             'function': {'name': o.get('name') or '', 'arguments': o.get('arguments') or '{}'}}
            for o in out['output'] if o.get('type') == 'function_call'
        ]
        if tcs:
            assistant_msg['tool_calls'] = tcs
        with _RESP_CACHE_LOCK:
            _RESP_CACHE[out['id']] = req['messages'] + [assistant_msg]
            if len(_RESP_CACHE) > 50:
                _RESP_CACHE.pop(next(iter(_RESP_CACHE)))
        if p.get('stream'):
            self._sse_start()
            for ev in proto.responses_events(out, model):
                self._sse(ev)
            return
        return self._json(200, out)

    def _gemini(self, p, path):
        req = proto.gemini_to_openai(p)
        path_model = proto.gemini_model_from_path(path)
        model = p.get('model') or path_model or MODEL
        if model and not req.get('model'):
            req['model'] = model
        out = proto.openai_to_gemini(self._invoke_openai(req, path), model)
        if 'streamGenerateContent' in path:
            self._sse_start()
            for chunk in proto.gemini_chunks(out, model):
                self._sse(chunk)
            return
        return self._json(200, out)

    def _external(self, prov, payload):
        """把请求原样转发给 openai 兼容上游；多账号时 401/403/429/5xx 自动换下一个。"""
        import urllib.error
        import urllib.request
        body = dict(payload)
        model = str(body.get('model') or '')
        pid_prefix = str(prov.get('id') or '').strip() + '/'
        if pid_prefix != '/' and model.startswith(pid_prefix):
            body['model'] = model[len(pid_prefix):]
        url = str(prov.get('base_url') or '').rstrip('/') + '/chat/completions'
        data = jdump(body).encode('utf-8')
        accounts = prov.get('accounts')
        if not isinstance(accounts, list) or not accounts:
            accounts = [{'key': prov.get('key') or ''}]
        last = None
        for acc in accounts:
            key = (acc or {}).get('key') or ''
            req = urllib.request.Request(url, data=data, method='POST', headers={
                'Content-Type': 'application/json',
                'Authorization': 'Bearer ' + str(key),
            })
            try:
                if body.get('stream'):
                    with urllib.request.urlopen(req, timeout=600) as r:
                        self._sse_start()
                        for raw in r:
                            line = raw.decode('utf-8', 'replace').strip()
                            if line.startswith('data:'):
                                try:
                                    self.wfile.write((line + '\n\n').encode('utf-8'))
                                    self.wfile.flush()
                                except Exception:
                                    break
                    record_usage(0, 0, model, 'external', '/v1/chat/completions', 200,
                                 (time.time() - getattr(self, '_t0', time.time())) * 1000, usage={})
                    return
                with urllib.request.urlopen(req, timeout=600) as r:
                    obj = json.loads(r.read().decode('utf-8', 'replace'))
                record_usage(0, 0, model, 'external', '/v1/chat/completions', 200,
                             (time.time() - getattr(self, '_t0', time.time())) * 1000,
                             usage=(obj.get('usage') if isinstance(obj, dict) else {}) or {})
                return self._json(200, obj)
            except urllib.error.HTTPError as e:
                last = e
                log('provider %s failed: HTTP %s' % (prov.get('id'), e.code))
                if e.code in (401, 403, 429) or 500 <= e.code < 600:
                    continue
                raise
            except Exception as e:
                last = e
                log('provider %s failed: %s' % (prov.get('id'), e))
                continue
        return self._json(502, {'error': {'message': 'all provider accounts failed: '
                                                   + str(last)}})

    def _chat(self, payload, path='/v1/chat/completions'):
        log('request path=%s' % path)
        _ensure_workspace_from_messages(payload.get('messages') or [])
        self._t0 = time.time()
        prov, _rest = providers.resolve(payload.get('model') if isinstance(payload, dict) else '')
        if prov:
            log('provider=%s (external openai)' % prov.get('id'))
            return self._external(prov, payload)
        msgs = normalize_messages(payload)
        if not isinstance(payload, dict) or not msgs:
            dump_client_request(path, payload)
            return self._json(400, {'error': {
                'message': 'no messages/input/prompt found; request shape logged to '
                           + os.path.basename(CLIENT_LOG)}})
        log('messages=%d stream=%s' % (len(msgs), bool(payload.get('stream'))))
        # 带工具的请求整条走 magpie 的 runTurn（见 _chat_magpie）。下面这条老路径只
        # 服务「没声明工具」的请求，所以往下不再有 tools 这个变量。
        tc_none = (payload.get('tool_choice') == 'none'
                   or (isinstance(payload.get('tool_choice'), dict)
                       and payload['tool_choice'].get('type') == 'none'))
        tools = [] if (os.environ.get('QUICK_TOOLS') == '0' or tc_none) \
            else mg_normalize_tools(payload.get('tools'))
        if tools:
            log('tools received=' + ','.join(t['name'] for t in tools))
            log('tool_choice=' + str(payload.get('tool_choice')))
            return self._chat_magpie(payload, path, msgs, tools, payload.get('tool_choice'))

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

        edit_tail = (edit_instruction(ctx['paths'])
                     if (inject_on and wants_edit and ctx['paths']) else '')

        # 用户粘贴的原文一字不改：先去掉内联的图片/base64（它们已作为附件上传，
        # 留在文本里只会把需求撑爆并触发摘要），其余原样发送。
        raw_ask = clean_text(str(last_user or '')).strip()
        # 增量轮里，这条需求早就随上一轮的 prompt 进过 thread 了。整段再发一遍，
        # 一个 10 轮的工具循环就会让同一段需求在上下文里堆 10 份 —— 又慢又容易
        # 让模型从头复述。给一句锚点就够了。但「用户刚发来新消息」这一轮例外：
        # 那条消息还没进过 thread，必须原样发。
        new_user_turn = bool(msgs) and msgs[-1].get('role') == 'user'
        anchor_only = (mode == 'delta' and not new_user_turn and not images)

        # 需求本身是这一轮唯一不能丢的东西，所以先按字节给它留位置：尽量用满
        # 整帧预算，只有它单独就超帧时才压缩（粘贴内容不做摘要改写）。
        fixed_head = nbytes(edit_tail) + 400
        ask_room = max(MAX_BYTES - fixed_head - 400, 8000)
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
        room = MAX_BYTES - nbytes(edit_tail) - nbytes(ask_block) - 400
        if nbytes(delta) > room:
            # 这里是整条链路最容易做错的一步。以前无条件交给模型摘要：一份
            # 83 KB 的文件被压成 11 KB，模型于是「没看到」那个文件，回答「本轮
            # 没有改动」。带工具的请求已经整条走 magpie（见 _chat_magpie），到这里的
            # 都是没有工具的请求：没有重取的途径，摘要才是唯一不丢信息的选择。
            label = '这一轮新增的对话' if mode == 'delta' else '对话历史'
            log('%s %d bytes > %d, compressing (nothing to re-read with)'
                % (label, nbytes(delta), room))
            if payload.get('stream'):
                self._sse_note('（这一段内容较长，正在压缩，不截断…）\n')
            delta = compress_text(delta, label, max(room, COMPRESS_MIN_ROOM))
        # 还放不下就轮到注入的文件。代码被压成摘要比没有更危险（模型会照着
        # 摘要重写文件）。
        left = room - nbytes(delta)
        if ctx_text and nbytes(ctx_text) > left:
            ctx_text = compress_text(ctx_text, '注入的文件', max(left, COMPRESS_MIN_ROOM))

        prompt = delta + ctx_text + edit_tail + ask_block
        log('prompt parts delta=%d ctx=%d instr=%d ask=%d bytes=%d editIntent=%s'
            % (len(delta), len(ctx_text), len(edit_tail),
               len(ask_block), nbytes(prompt), wants_edit))
        if nbytes(prompt) > MAX_BYTES:
            log('WARNING prompt still %d bytes > %d after compression; '
                'clip_prompt will cut it' % (nbytes(prompt), MAX_BYTES))

        cid = 'chatcmpl-' + uuid.uuid4().hex[:12]
        created = int(time.time())
        model = payload.get('model') or MODEL
        agent_mode = _agent_mode_for(payload)

        def translate(answer):
            visible = strip_quick_widgets(answer)
            if _turn_blocked():
                visible = GUARDRAIL_NOTE
            log('tool_calls parsed=0 visible_len=%d' % len(visible))
            return visible

        reasoning_on = os.environ.get('QUICK_REASONING', '1') != '0'

        if payload.get('stream'):
            if not getattr(self, '_sse_started', False):
                self._sse_start()
            sent = {'v': False}

            def on_delta(delta):
                sent['v'] = True
                ok = self._sse({
                    'id': cid, 'object': 'chat.completion.chunk', 'created': created, 'model': model,
                    'choices': [{'index': 0, 'delta': {'role': 'assistant', 'content': delta},
                                 'finish_reason': None}],
                })
                if ok is False or getattr(self, '_client_gone', False):
                    raise ClientDisconnected('client closed stream')

            def on_reasoning(delta):
                if not delta:
                    return
                ok = self._sse({
                    'id': cid, 'object': 'chat.completion.chunk', 'created': created, 'model': model,
                    'choices': [{'index': 0, 'delta': {'role': 'assistant', 'reasoning_content': delta},
                                 'finish_reason': None}],
                })
                if ok is False or getattr(self, '_client_gone', False):
                    raise ClientDisconnected('client closed stream')

            _turn_reset()
            if reasoning_on:
                _set_reasoning_cb(on_reasoning)
            try:
                answer = ask_serial(ask_quick, prompt, on_delta, attachments, sid, 0, agent_mode)
            finally:
                _set_reasoning_cb(None)
            visible = translate(answer)
            # 这一轮算发过了，下一轮从这里接着发增量。
            commit_send(sid, hist_text, head_text)
            # 空回答：这条 thread 在服务端多半已经不存在了（换账号 / 重建），
            # 只发增量的话模型看不到任何上下文。丢掉进度，下一轮整段重发。
            if not (visible or '').strip() and not _turn_blocked():
                forget_head(head_text)
            if not sent['v'] and visible:
                self._sse({
                    'id': cid, 'object': 'chat.completion.chunk', 'created': created, 'model': model,
                    'choices': [{'index': 0, 'delta': {'role': 'assistant', 'content': visible},
                                 'finish_reason': None}],
                })
            elif sent['v'] and _turn_blocked():
                self._sse({
                    'id': cid, 'object': 'chat.completion.chunk', 'created': created, 'model': model,
                    'choices': [{'index': 0, 'delta': {'role': 'assistant', 'content': '\n\n' + GUARDRAIL_NOTE},
                                 'finish_reason': None}],
                })
            self._sse({
                'id': cid, 'object': 'chat.completion.chunk', 'created': created, 'model': model,
                'choices': [{'index': 0, 'delta': {}, 'finish_reason': 'stop'}],
                'usage': usage_block(len(prompt), len(visible or '')),
            })
            try:
                self.wfile.write(b'data: [DONE]\n\n')
                self.wfile.flush()
            except Exception:
                pass
            record_usage(len(prompt), len(visible or ''), model, mode, path, 200,
                         (time.time() - self._t0) * 1000)
            return

        _turn_reset()
        answer = ask_serial(ask_quick, prompt, None, attachments, sid, 0, agent_mode)
        visible = translate(answer)
        commit_send(sid, hist_text, head_text)
        # 空回答 = 这条 thread 可能已经不在服务端了，下一轮整段重发
        if not (visible or '').strip() and not _turn_blocked():
            forget_head(head_text)
        message = {'role': 'assistant', 'content': visible or None}
        if reasoning_on and _turn_reasoning():
            message['reasoning_content'] = _turn_reasoning()
        record_usage(len(prompt), len(visible or ''), model, mode, path, 200,
                     (time.time() - self._t0) * 1000)
        self._json(200, {
            'id': cid, 'object': 'chat.completion', 'created': created, 'model': model,
            'choices': [{'index': 0, 'message': message, 'finish_reason': 'stop'}],
            'usage': usage_block(len(prompt), len(visible or '')),
        })

    def _chat_magpie(self, payload, path, msgs, tools, tool_choice):
        """带工具的请求：照搬 magpie handler.mjs 的 runTurn。

        工具规格怎么写、对话怎么渲染、thread 怎么续、回复怎么解析，全部按上游来；
        中继自己不再判断模型是不是在拒绝、不替它挑文件、不限工具轮数。
        和上游不一样的地方只有这几处：
          - 图片走中继已有的上传（上游是能内联就内联，放不下的记进 not delivered）；
          - agent_mode 沿用中继的映射（_agent_mode_for），不保证等于上游的 modeFor；
          - 单帧上限取上游 60 KB 和中继自己量的 MAX_BYTES 里小的那个；
          - 被护栏整条拦下时保留中继原有的「去掉工具协议再发一次」。"""
        convo = [m for m in msgs if m.get('role') not in ('system', 'developer')]
        system_text = '\n\n'.join(mg_text_of(m.get('content')) for m in msgs
                                  if m.get('role') in ('system', 'developer'))
        agent_mode = _agent_mode_for(payload)
        direct = _direct_backend()
        base_custom = ((MG_CALLING_CONTEXT_TOOLS_DIRECT if direct else MG_CALLING_CONTEXT_TOOLS)
                       if tools else (MG_CALLING_CONTEXT_DIRECT if direct else ''))
        custom_prompt = ' '.join(p for p in (base_custom, MG_TOOLS_STILL_APPLY if tools else '',
                                             MG_PLAIN_TEXT_NOTE) if p)
        system_reserve = min(nbytes(system_text), MG_SYSTEM_PROMPT_RESERVE)
        text_cap = max(8 * 1024, min(MG_UPSTREAM_TEXT_LIMIT, MAX_BYTES) - system_reserve
                       - nbytes(custom_prompt) - 1024)
        stats = {'truncated': False}
        preamble_stats = {'truncated': False}
        reanchor_at = max(0, int(math.floor(_mg_env_num('QUICK_TOOL_REANCHOR', 6))))

        # ---- 这条对话接着哪条 thread：先严格前缀匹配，不行再按最后一条回复锚定 ----
        scope = mg_session_scope('local', agent_mode, system_text)
        hashes = mg_chain_hashes(scope, convo)
        cont = mg_find_continuation(MG_SESSIONS, hashes, convo)
        reuse = None
        taken = []
        via = 'new'
        if cont:
            taken.append([cont['key'], cont['entry']])
            reuse = {'entry': cont['entry'], 'delta': cont['delta']}
            via = 'strict'
        else:
            a = _mg_last_assistant(convo)
            if a >= 3:
                hit = MG_SESSIONS.find_entry(
                    lambda e: (e.get('replyKey') == mg_reply_anchor(scope, convo[a])
                               and e.get('tailKey') == mg_tail_anchor(scope, convo[a - 3:a])))
                if hit:
                    key, entry = hit
                    delta = convo[a + 1:]
                    if delta and all(mg_canon_role(m.get('role')) in ('user', 'tool', 'function')
                                     for m in delta):
                        MG_SESSIONS.take(key)
                        taken.append([key, entry])
                        reuse = {'entry': entry, 'delta': delta}
                        via = 'fuzzy'
        # handler.mjs 的 session-keyed fallback：内容匹配全断时（客户端会把我们发
        # 出去的 note 也算进 assistant 回显，还可能压缩旧工具结果），会话边界仍然
        # 认得这条对话，就接着最后一条 assistant 之后的内容发。工具结果的 id 必须
        # 是这条 thread 发出去的调用，否则把别处的工具结果拼进来会串线。
        # 上游用 x-magpie-session 头，中继没有这个头，改用「scope + 第一条消息的哈希」。
        session_key = 'sess:' + scope + ':' + _mg_sha256(mg_canon_message(convo[0]) if convo else '')
        if not reuse:
            a = _mg_last_assistant(convo)
            if a >= 0 and MG_SESSIONS.has(session_key):
                delta = convo[a + 1:]
                if delta and all(mg_canon_role(m.get('role')) in ('user', 'tool', 'function')
                                 for m in delta):
                    entry = MG_SESSIONS.take(session_key)
                    result_ids = [m.get('tool_call_id') for m in delta
                                  if mg_canon_role(m.get('role')) == 'tool' and m.get('tool_call_id')]
                    ours = set(entry.get('callIds') or []) if entry else set()
                    if entry and all(rid in ours for rid in result_ids):
                        taken.append([session_key, entry])
                        reuse = {'entry': entry, 'delta': delta}
                        via = 'session'
                    elif entry:
                        MG_SESSIONS.set(session_key, entry)
        log('magpie resume: via=%s msgs=%d scope=%s tail=%s'
            % (via, len(convo), scope[:8], hashes[-1][:8]))

        # ---- 工具协议：新 thread 发全量，续轮只发提醒（外加新出现工具的全量），
        # 每 reanchor_at 个提醒轮重锚一次 ----
        ent = reuse['entry'] if reuse else {}
        prior = ent.get('specTurns')
        if isinstance(prior, bool) or not isinstance(prior, (int, float)):
            prior = reanchor_at
        reanchor = bool(reuse and tools and reanchor_at > 0 and prior + 1 >= reanchor_at)
        known = set(ent['toolNames']) if ent.get('toolNames') else None
        added = [t for t in tools if not (known and t['name'] in known)] if reuse else []
        if not tools:
            preamble = ''
        elif not reuse or reanchor:
            preamble = mg_fit_preamble(tools, tool_choice, text_cap, preamble_stats)
        else:
            preamble = '\n\n'.join(p for p in (
                mg_fit_preamble(added, tool_choice, text_cap, preamble_stats) if added else '',
                mg_build_tool_preamble(tools, tool_choice, reminder=True)) if p)
        known_names = list(known or []) if reuse else []
        tool_names = list(dict.fromkeys(known_names + [t['name'] for t in tools]))
        spec_turns = 0 if (reanchor or not reuse) else prior + 1
        text_budget = max(4 * 1024, text_cap - nbytes(preamble))
        schemas = {t['name']: t['parameters'] for t in tools}
        arg_errors = []
        call_meta = tool_meta(convo)
        text_attach_on = (os.environ.get('QUICK_TEXT_ATTACH', '1') != '0'
                          and not env_flag('QUICK_DIRECT_CHAT', False))
        text_attach_max = int(os.environ.get('QUICK_TEXT_ATTACH_MAX') or 2 * 1024 * 1024)

        def slim_for_tool(m, body):
            tid_ = m.get('tool_call_id') or ''
            tname = m.get('name') or (call_meta.get(tid_) or {}).get('name') or ''
            return slim_tool_result(tname, body)

        def _build_text_attach_stub(att, full_bytes, delta_msgs, continuation, room_bytes):
            scope_desc = ('full conversation transcript' if continuation is None
                          else 'latest turn delta (tool outputs and messages)')
            kb = max(1, (full_bytes + 1023) // 1024)
            lines = [
                '[Context too large for a single 64 KB message frame — attached as cloud text file]',
                '- Attachment: %s (~%d KB, %d bytes)' % (att['name'], kb, full_bytes),
                '- Cloud path: %s' % att['path'],
                '- Contents: %s' % scope_desc,
                '- IMPORTANT: Before answering or invoking any client tool, read the entire attached '
                'file completely using your built-in file reader (if a read is truncated, keep reading '
                'with offset until EOF).',
                '- NEVER invoke client tools (read/edit/write/bash/grep/glob) on /attached_files/ or '
                '/data/s3files/ — those live in the Quick cloud workspace, not on the user machine.',
            ]
            tool_items = []
            last_user_msg = ''
            for dm in (delta_msgs or []):
                if _mg_is_tool(dm):
                    raw_b = mg_text_of(dm.get('content'))
                    tkb = max(1, (nbytes(raw_b) + 1023) // 1024)
                    tool_items.append('  - %s (~%d KB)' % (_mg_tool_head(dm), tkb))
                elif mg_canon_role(dm.get('role')) == 'user':
                    ut = mg_text_of(dm.get('content')).strip()
                    if ut:
                        last_user_msg = ut
            if tool_items:
                lines.append('- Tool results included in attachment (%d):' % len(tool_items))
                lines.extend(tool_items[:20])
                if len(tool_items) > 20:
                    lines.append('  - ... and %d more' % (len(tool_items) - 20))
            head = '\n'.join(lines)
            if last_user_msg:
                u_budget = min(4096, max(512, room_bytes - nbytes(head) - 64))
                preview = mg_cap_middle(last_user_msg, u_budget) if nbytes(last_user_msg) > u_budget else last_user_msg
                stub = head + '\n\n[Latest user message]\n' + preview
            else:
                stub = head
            if room_bytes > 512 and nbytes(stub) > room_bytes:
                stub = mg_cap_middle(stub, room_bytes)
            return stub

        def assemble(continuation, budget):
            """按 runTurn 的算法拼这一轮要发的 user_message。continuation 为 None
            表示新 thread（整段对话 + 全量工具协议）。"""
            if continuation is None:
                pre_stats = {'truncated': False}
                pre = mg_fit_preamble(tools, tool_choice, text_cap, pre_stats) if tools else ''
                pre_compact = bool(pre_stats['truncated'])
                names = [t['name'] for t in tools]
                turns = 0
                delta_msgs = convo[_mg_last_assistant(convo) + 1:]
                tid = str(uuid.uuid4())
            else:
                pre, names, turns = preamble, tool_names, spec_turns
                pre_compact = bool(preamble_stats['truncated'])
                delta_msgs = continuation['delta']
                tid = continuation['entry']['threadId']
            # 小图直接内联进帧（零 HTTP 耗时）；放不下或大图走云端上传 + DLP + qbs-event 取 path
            found = extract_images(delta_msgs)
            uniq = []
            seen = set()
            for img in reversed(found):
                if img['sha'] in seen:
                    continue
                seen.add(img['sha'])
                uniq.append(img)
            images = list(reversed(uniq))[-4:]
            attachments = []
            inline_used = 0
            to_upload = []
            if images:
                images = [i for i in images if not img_sent_before(tid, i['sha'])]
                inline_room = max(0, budget - 8 * 1024)
                for image in images:
                    b64_bytes = ((len(image['buffer']) + 2) // 3) * 4 + 256
                    if len(image['buffer']) <= 24 * 1024 and inline_used + b64_bytes <= inline_room:
                        attachments.append(inline_attachment(image))
                        inline_used += b64_bytes
                        img_mark_sent(tid, image['sha'])
                    else:
                        to_upload.append(image)
            cfg_cached = None
            if to_upload:
                try:
                    cfg_cached = get_config_async(tid)
                    for image in to_upload:
                        try:
                            up = upload_attachment(image, cfg_cached, tid)
                            if up:
                                attachments.append(up)
                                img_mark_sent(tid, image['sha'])
                        except Exception as e:
                            log('image upload failed: ' + str(e))
                except Exception as e:
                    log('image upload skipped: ' + str(e))
            img_att_count = len(attachments)
            # 上游：没送到的张数 = 超出上限的 + 上传失败的
            not_delivered = max(0, len(uniq) - 4) + (len(images) - img_att_count)
            image_note = MG_IMAGE_NOTE % not_delivered if not_delivered else ''
            render_budget = max(4 * 1024, budget - inline_used)
            frame_cap = max(8 * 1024, text_cap - inline_used)
            render_stats = {'truncated': False, 'hard_truncated': False}
            prefix = ''
            if continuation is None:
                text = mg_render_transcript(convo, '', max_bytes=render_budget, stats=render_stats,
                                            tool_slimmer=slim_for_tool) + image_note
            else:
                prefix = mg_reuse_prefix(continuation['entry'])
                text = (prefix + mg_render_delta(continuation['delta'],
                                                max_bytes=render_budget - nbytes(prefix), stats=render_stats,
                                                tool_slimmer=slim_for_tool)
                        + image_note)
            wire_candidate = (pre + '\n\n' + text) if pre else text
            text_att_count = 0
            hard_truncated = bool(render_stats.get('hard_truncated'))
            if text_attach_on and (hard_truncated or nbytes(wire_candidate) > frame_cap):
                full_stats = {'truncated': False, 'hard_truncated': False}
                if continuation is None:
                    full_text = mg_render_transcript(convo, '', max_bytes=text_attach_max, stats=full_stats,
                                                     tool_slimmer=slim_for_tool,
                                                     stale_tool_cap=text_attach_max) + image_note
                else:
                    full_text = (prefix + mg_render_delta(continuation['delta'],
                                                          max_bytes=max(4 * 1024, text_attach_max - nbytes(prefix)),
                                                          stats=full_stats, tool_slimmer=slim_for_tool,
                                                          stale_tool_cap=text_attach_max)
                                 + image_note)
                need_attach = (nbytes(full_text) > nbytes(text) + 256) or (nbytes(wire_candidate) > frame_cap)
                if need_attach:
                    try:
                        full_buf = full_text.encode('utf-8')
                        cfg_att = cfg_cached or get_config_async(tid)
                        att_name = 'context-%s.txt' % uuid.uuid4().hex[:6]
                        up = upload_attachment(
                            {'name': att_name, 'mime': 'text/plain', 'type': 'file', 'buffer': full_buf},
                            cfg_att, tid,
                        )
                        if up:
                            attachments.append(up)
                            text_att_count += 1
                            text = _build_text_attach_stub(up, len(full_buf), delta_msgs,
                                                           continuation, render_budget) + image_note
                            hard_truncated = bool(full_stats.get('hard_truncated'))
                            log('text overflow uploaded as %s (%dB -> stub %dB)'
                                % (up['name'], len(full_buf), nbytes(text)))
                    except Exception as e:
                        log('text attachment upload failed, falling back to inline truncation: ' + str(e))
            turn_truncated = hard_truncated
            wire = (pre + '\n\n' + text) if pre else text
            if nbytes(wire) > frame_cap:
                # 实在放不下：先扔工具协议，保住用户这条消息（上游原话：工具调用降级，回答不降级）
                wire = text if nbytes(text) <= frame_cap else mg_cap_text(text, frame_cap)
                turn_truncated = True
            stats['truncated'] = turn_truncated
            if not wire.strip():
                wire = '(empty)'
            log('magpie turn: reused=%s preamble=%dB text=%dB wire=%dB images=%d/%d text_att=%d pre_compact=%s thread=%s'
                % (continuation is not None, nbytes(pre), nbytes(text), nbytes(wire),
                   img_att_count, len(uniq), text_att_count, pre_compact, tid[:8]))
            return {'thread_id': tid, 'preamble': pre, 'tool_names': names, 'spec_turns': turns,
                    'attachments': attachments, 'text': text, 'wire': wire}

        exact = {t['name'] for t in tools}
        lower = {t['name'].lower(): t['name'] for t in tools}

        def canon_client_tool(name):
            """上游 canonClientTool：先精确匹配，再不分大小写；发出去用客户端的写法。"""
            if not exact or not isinstance(name, str) or not name:
                return None
            if name in exact:
                return name
            return lower.get(name.lower())

        def new_salvage():
            return {'canon': canon_client_tool, 'calls': [], 'pending': set(), 'ids': set()}

        turn = assemble(reuse, text_budget)
        reused = bool(reuse)
        salvage = new_salvage()
        cid = 'chatcmpl-' + uuid.uuid4().hex[:12]
        created = int(time.time())
        model = payload.get('model') or MODEL
        stream_live = bool(payload.get('stream')) and os.environ.get('QUICK_MAGPIE_STREAM', '1') != '0'
        reasoning_on = os.environ.get('QUICK_REASONING', '1') != '0'
        sent_role = {'v': False}

        def role_chunk():
            if not sent_role['v']:
                sent_role['v'] = True
                self._sse({
                    'id': cid, 'object': 'chat.completion.chunk', 'created': created,
                    'model': model,
                    'choices': [{'index': 0, 'delta': {'role': 'assistant', 'content': ''},
                                 'finish_reason': None}],
                })

        def chunk(delta):
            self._sse({
                'id': cid, 'object': 'chat.completion.chunk', 'created': created, 'model': model,
                'choices': [{'index': 0, 'delta': delta, 'finish_reason': None}],
            })

        events = []            # 按产生顺序：('text', s) / ('tool_call', id, name, 参数 JSON) / ('note', 文本)
        state_text = ''
        state_calls = []       # 上游 state.calls：[{id, name}]
        tool_calls = []        # OpenAI 形状
        salvage_calls = []
        dropped_call = None
        parser = MgToolCallParser()
        sources = MgSourcesStripper()
        live = {'delta_seen': False, 'sent_text': False, 'sent_any': False}
        streamed_raw_calls = []

        def reset_stream_state():
            nonlocal events, state_text, state_calls, tool_calls, salvage_calls, dropped_call, parser, sources, streamed_raw_calls
            events = []
            state_text = ''
            state_calls = []
            tool_calls = []
            salvage_calls = []
            dropped_call = None
            parser = MgToolCallParser()
            sources = MgSourcesStripper()
            live['delta_seen'] = False
            live['sent_text'] = False
            live['sent_any'] = False
            streamed_raw_calls = []

        def on_delta(d):
            nonlocal state_text
            live['delta_seen'] = True
            r = parser.push(d)
            if r['text']:
                vis = sources.push(r['text'])
                if vis:
                    if not getattr(self, '_sse_started', False):
                        self._sse_start()
                    role_chunk()
                    chunk({'content': vis})
                    if getattr(self, '_client_gone', False):
                        raise ClientDisconnected('client closed stream')
                    state_text += vis
                    live['sent_text'] = True
                    live['sent_any'] = True
            if r['calls']:
                streamed_raw_calls.extend(r['calls'])

        def on_reasoning(d):
            if not d:
                return
            if not getattr(self, '_sse_started', False):
                self._sse_start()
            role_chunk()
            chunk({'reasoning_content': d})
            if getattr(self, '_client_gone', False):
                raise ClientDisconnected('client closed stream')
            live['sent_any'] = True

        def run_turn():
            _turn_reset()
            if stream_live and reasoning_on:
                _set_reasoning_cb(on_reasoning)
            try:
                return ask_serial(ask_quick, turn['wire'], on_delta if stream_live else None,
                                  turn['attachments'], turn['thread_id'], 0, agent_mode,
                                  custom=custom_prompt, system=system_text, salvage=salvage)
            finally:
                _set_reasoning_cb(None)

        def restore_taken():
            for k, e in taken:
                if not MG_SESSIONS.has(k):
                    MG_SESSIONS.set(k, e)

        try:
            answer = run_turn()
            if reused and not answer.strip() and not salvage['calls'] and not _turn_blocked():
                raise _MgThreadDead('empty answer')
        except ClientDisconnected:
            if not live['sent_any']:
                restore_taken()
            raise
        except Exception as e:
            if not reused or _mg_no_fresh_retry(e) or live['sent_any']:
                # 这一轮没成：把取走的会话项放回去，否则一次 5xx 就把整段对话的 thread 丢了
                restore_taken()
                raise
            # 上游：缓存的 thread 在服务端可能已经没了，换一条新 thread 把整段对话重发一次
            log('reused thread failed (%s); retrying once on a fresh thread with the full transcript'
                % str(e)[:200])
            taken = []            # 死掉的就是那条 thread，没有东西要放回去
            reuse = None
            turn = assemble(None, text_budget)     # 上游沿用原来的 turnBudget
            if nbytes(turn['wire']) > text_cap:
                turn['wire'] = mg_cap_text(turn['wire'], text_cap)
            turn['wire'] = turn['wire'].strip() or '(empty)'
            salvage = new_salvage()
            reset_stream_state()
            answer = run_turn()

        # 中继原有的护栏重试：整段被挡时去掉工具协议、同一 thread 再发一次
        last_user = next((mg_text_of(m.get('content')) for m in reversed(convo)
                          if m.get('role') == 'user'), '')
        retried = False
        if (_turn_blocked() and not live['sent_any'] and last_user.strip()
                and nbytes(turn['preamble']) and nbytes(turn['wire']) > nbytes(last_user) + 200):
            log('guardrail retry: transcript only (no tool preamble)')
            salvage = new_salvage()
            reset_stream_state()
            _turn_reset()
            if stream_live and reasoning_on:
                _set_reasoning_cb(on_reasoning)
            try:
                answer = ask_serial(ask_quick, turn['text'], on_delta if stream_live else None,
                                    turn['attachments'], turn['thread_id'], 0, agent_mode,
                                    custom=custom_prompt, system=system_text, salvage=salvage)
            finally:
                _set_reasoning_cb(None)
            retried = True
            if _turn_blocked():
                log('guardrail retry also blocked')
        clipped_system = bool(_turn_clipped())

        # ---- 解析回复（上游的 emitParsed / parser.end / sources.end）----
        def append_call(name, raw_args):
            call_id = mg_new_call_id()
            state_calls.append({'id': call_id, 'name': name})
            args_obj, problems = mg_fix_call_arguments(schemas, name, raw_args)
            if problems:
                arg_errors.append('%s: %s' % (name, ', '.join(problems)))
                events.append(('note', MG_NOTE_ARG_SCHEMA % (name, ', '.join(problems))))
            args = _js_json({} if args_obj is None else args_obj)
            tool_calls.append({'id': call_id, 'type': 'function',
                               'function': {'name': name, 'arguments': args}})
            events.append(('tool_call', call_id, name, args))
            return args

        def emit_parsed(r):
            nonlocal state_text
            text = sources.push(r['text']) if r['text'] else ''
            if text:
                state_text += text
                events.append(('text', text))
            for c in r['calls']:
                append_call(c['name'], c['arguments'])

        if live['delta_seen']:
            emit_parsed({'text': '', 'calls': streamed_raw_calls})
        else:
            emit_parsed(parser.push(answer) if answer else {'text': '', 'calls': []})

        if salvage['calls']:
            # 原生通道抢救：上游在这一步就停了，不再走 parser.end()
            for c in salvage['calls']:
                salvage_calls.append(c)
                raw = c.get('arguments')
                try:
                    raw = json.loads(raw) if isinstance(raw, str) else raw
                except ValueError:
                    raw = {}
                c['arguments'] = append_call(c['name'], raw)
        else:
            tail = parser.end()
            if tail['text']:
                emit_parsed({'text': tail['text'], 'calls': []})
            for c in tail['calls'] or []:
                append_call(c['name'], c['arguments'])
            if tail['dropped']:
                dropped_call = {'reason': tail['dropped'], 'name': tail['droppedName'] or ''}
                events.append(('note', MG_NOTE_UNTERMINATED if tail['dropped'] == 'unterminated'
                               else MG_NOTE_INVALID))
                # 上游：一个工具调用都没有的一轮会让 agent 客户端停下来等用户，所以
                # 塞一个不存在工具的占位调用，客户端回一条错误结果、循环接着走。
                if not state_calls:
                    call_id = mg_new_call_id()
                    args = _js_json({'tool': dropped_call['name'], 'reason': tail['dropped']})
                    state_calls.append({'id': call_id, 'name': MG_INVALID_CALL_TOOL})
                    tool_calls.append({'id': call_id, 'type': 'function',
                                       'function': {'name': MG_INVALID_CALL_TOOL, 'arguments': args}})
                    events.append(('tool_call', call_id, MG_INVALID_CALL_TOOL, args))
            rest = sources.end()
            if rest:
                state_text += rest
                events.append(('text', rest))
        if stats['truncated'] or clipped_system:
            events.append(('note', MG_TRUNCATED_NOTE))

        if _turn_blocked():
            state_calls, tool_calls = [], []
            if live['sent_text']:
                state_text = (state_text + '\n\n' + GUARDRAIL_NOTE) if state_text else GUARDRAIL_NOTE
                events = [('text', '\n\n' + GUARDRAIL_NOTE)]
            else:
                state_text = GUARDRAIL_NOTE
                events = [('text', GUARDRAIL_NOTE)]

        # ---- 记住这条对话停在哪，下一次请求接着用 ----
        if _turn_blocked() or retried:
            # 护栏重试发的是另一版内容，thread 里到底落了多少说不清：不存也不放回，
            # 下一轮整段重发（和中继原来的 forget_head 一个意思）
            log('guardrail blocked; thread state discarded')
        elif state_text or state_calls:
            reply = mg_reply_message(state_text, state_calls)
            key = mg_extend_hash(hashes[len(convo)], reply)
            # 上游的「反应式重锚」：这一轮带着工具结果进来，模型却只回了文字（正是只发
            # 提醒的续轮会漂成的样子），下一轮无条件重发全量工具协议。
            answered_work = bool(reuse and any(mg_canon_role(m.get('role')) == 'tool'
                                               for m in reuse['delta']))
            # 参数不合 schema 也重锚：只发提醒的续轮里模型看不到参数类型，光靠一句
            # 「参数错了」它下一轮多半照抄同样的错，重发全量协议才刹得住。
            drifted = bool(answered_work and not state_calls) or bool(arg_errors)
            corrective = {'specTurns': reanchor_at if drifted else turn['spec_turns']}
            if salvage_calls:
                corrective['salvageCalls'] = salvage_calls
            if dropped_call:
                corrective['droppedCall'] = dropped_call
            if arg_errors:
                corrective['argErrors'] = arg_errors[:3]
            entry = {
                'threadId': turn['thread_id'], 'toolNames': turn['tool_names'],
                'replyKey': mg_reply_anchor(scope, reply),
                'tailKey': mg_tail_anchor(scope, convo[-3:]),
                **corrective}
            MG_SESSIONS.set(key, entry)
            # session-keyed 兜底项每轮都重写，内容匹配怎么被改写都能认出这条会话；
            # callIds 用来确认下一轮的工具结果确实是这条 thread 发出去的调用。
            MG_SESSIONS.set(session_key, dict(entry, callIds=[c['id'] for c in state_calls]))
        else:
            restore_taken()
        log('magpie reply: reused=%s text_len=%d calls=%d notes=%d dropped=%s truncated=%s '
            'arg_errors=%d blocked=%s'
            % (reused, len(state_text), len(tool_calls), sum(1 for e in events if e[0] == 'note'),
               dropped_call['reason'] if dropped_call else None, bool(stats['truncated']),
               len(arg_errors), _turn_blocked()))
        if not tool_calls and state_text:
            log('no_tool_block_answer=' + state_text[:500].replace('\n', ' '))

        mode = 'delta' if reused else 'full'
        prompt_len = len(turn['wire'])
        if payload.get('stream'):
            if not getattr(self, '_sse_started', False):
                self._sse_start()
            tool_index = 0
            for ev in events:
                if ev[0] == 'text':
                    role_chunk()
                    chunk({'content': ev[1]})
                elif ev[0] == 'tool_call':
                    role_chunk()
                    chunk({'tool_calls': [{'index': tool_index, 'id': ev[1], 'type': 'function',
                                           'function': {'name': ev[2], 'arguments': ev[3]}}]})
                    tool_index += 1
                else:
                    role_chunk()
                    chunk({'content': '\n\n> ' + ev[1]})
            role_chunk()
            self._sse({
                'id': cid, 'object': 'chat.completion.chunk', 'created': created, 'model': model,
                'choices': [{'index': 0, 'delta': {},
                             'finish_reason': 'tool_calls' if tool_index else 'stop'}],
                'usage': usage_block(prompt_len, len(state_text)),
            })
            try:
                self.wfile.write(b'data: [DONE]\n\n')
                self.wfile.flush()
            except Exception:
                pass
            record_usage(prompt_len, len(state_text), model, mode, path, 200,
                         (time.time() - self._t0) * 1000)
            return

        message = {'role': 'assistant', 'content': state_text}
        if reasoning_on and _turn_reasoning():
            message['reasoning_content'] = _turn_reasoning()
        if tool_calls:
            message['tool_calls'] = tool_calls
        record_usage(prompt_len, len(state_text), model, mode, path, 200,
                     (time.time() - self._t0) * 1000)
        self._json(200, {
            'id': cid, 'object': 'chat.completion', 'created': created, 'model': model,
            'choices': [{'index': 0, 'message': message,
                         'finish_reason': 'tool_calls' if tool_calls else 'stop'}],
            'usage': usage_block(prompt_len, len(state_text)),
        })


def _agent_mode_for(payload):
    """请求里的 model 透传成 Quick 的 agent_mode（smart / balanced / fast 等）。
    回显名 quick-client 不是真模式，落到 QUICK_AGENT_MODE / smart 的默认值。
    统一转小写，并将常见拼写 balance 兼容为 balanced。"""
    req_mode = str(payload.get('model') or '').strip()
    if req_mode and req_mode.lower() != MODEL.lower():
        return normalize_agent_mode(req_mode)
    return normalize_agent_mode(os.environ.get('QUICK_AGENT_MODE') or 'smart')



_MG_DIRECT = {'v': None}



def _direct_backend():
    """上游的 outpost.direct：会话没挂 outpost，也就没有可用的设备，这时 custom_prompt
    里可以直说「内置的设备工具在这里跑不了」。中继里对应的是连接 URL 上没有
    outpostId。只取一次；取不到就按「有 outpost」算，那句直说的话不说。"""
    if _MG_DIRECT['v'] is None:
        try:
            _MG_DIRECT['v'] = not _qs(get_config()['url'], 'outpostId', '')
        except Exception as e:
            log('direct backend check failed: %s' % str(e)[:120])
            _MG_DIRECT['v'] = False
    return _MG_DIRECT['v']



def _utf8_console():
    """The .bat launchers stay ASCII-only: a batch file that contains Chinese
    bytes makes cmd.exe mis-seek after a codepage switch and abort the script
    (that is the "window flashes and closes" failure). So the console codepage
    is switched from here instead, and stdout is made line-buffered so a killed
    run still leaves partial output behind."""
    if os.name == 'nt' and (sys.stdout is None or sys.stderr is None):
        try:
            import ctypes
            if ctypes.windll.kernel32.AttachConsole(-1):
                if sys.stdout is None:
                    sys.stdout = open('CONOUT$', 'w', encoding='utf-8', errors='replace', buffering=1)
                if sys.stderr is None:
                    sys.stderr = open('CONOUT$', 'w', encoding='utf-8', errors='replace', buffering=1)
        except Exception:
            pass
    try:
        if sys.stdout is not None:
            sys.stdout.reconfigure(encoding='utf-8', errors='replace', line_buffering=True)
        if sys.stderr is not None:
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
    if '--setup-agent' in sys.argv:
        i = sys.argv.index('--setup-agent')
        name = sys.argv[i + 1] if i + 1 < len(sys.argv) else ''
        from qr_agents import write_agent
        try:
            target = write_agent(name, 'http://127.0.0.1:%d/v1' % PORT,
                                 normalize_agent_mode(os.environ.get('QUICK_AGENT_MODE') or 'smart'))
            print('已写入 %s 配置: %s' % (name, target))
            return
        except Exception as e:
            print('写入失败: %s' % e)
            sys.exit(1)
    # 探针只在需要时导入：这样 qr_diagnostics 也可以被单独 import，不会在
    # qr_runtime 初始化到一半时反向导入。
    from qr_diagnostics import (authscan, credprobe, ctxprobe, deltaprobe,
                                handshake_probe, probe, selftest)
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

    _tls_cert = os.environ.get('QUICK_TLS_CERT') or ''
    _tls_key = os.environ.get('QUICK_TLS_KEY') or ''
    scheme = 'https' if (_tls_cert and _tls_key) else 'http'
    print('quick-proxy (python) listening on %s://%s:%d/v1' % (scheme, HOST, PORT))
    print('captured : ' + (CAPTURE or '(not found - only quick-auth.json is needed)'))
    print('auth file: ' + (AUTH_FILE or '(not found - 将直接用凭据管理器合成连接地址)'))
    print('log file : ' + LOG)
    if qr_common.WORKSPACE:
        print('workspace: ' + qr_common.WORKSPACE)
    print('mode     : direct_chat=%s web_search=%s (QUICK_DIRECT_CHAT / QUICK_WEB_SEARCH)'
          % (env_flag('QUICK_DIRECT_CHAT', False), env_flag('QUICK_WEB_SEARCH', False)))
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

    try:
        server = _HTTPServer((HOST, PORT), Handler)
    except OSError as e:
        print('启动失败：%s:%d 绑定失败（%s）' % (HOST, PORT, e))
        print('请先结束占用该端口的旧进程，或用 QUICK_WS_PORT 换一个端口，并确认 QUICK_WS_HOST 填写正确。')
        sys.exit(1)
    if _tls_cert and _tls_key:
        import ssl
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.load_cert_chain(_tls_cert, _tls_key)
        server.socket = ctx.wrap_socket(server.socket, server_side=True)
        print('tls      : on (%s)' % _tls_cert)
    server.daemon_threads = True
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print('\nbye')
    finally:
        _comp_cache_save()


if __name__ == '__main__':
    main()
