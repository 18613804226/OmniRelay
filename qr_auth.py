#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Quick 凭据读取、令牌续期和连接配置。

从 quick_proxy.py 拆出。共享路径、日志和发送状态从 qr_common 导入；本模块不再
依赖 qr_runtime，因此可以被单独 import。
"""

import base64
import json
import os
import re
import sys
import threading
import time
import uuid
from urllib.parse import quote, unquote, urlsplit

from qr_common import (AUTH_FILE, BASE, CAPTURE, NEW_SESSION_EACH,
                       active_sid, atomic_write_json, log, state_path)
from qr_common import _opener  # noqa: F401


# --------------------------------------------------------------------------
# credentials
# --------------------------------------------------------------------------

_FILE_CACHE = {}
_FILE_CACHE_LOCK = threading.Lock()


def read_if_exists(path):
    if not path:
        return ''
    try:
        st = os.stat(path)
        sig = (st.st_mtime_ns, st.st_size)
    except Exception:
        return ''
    with _FILE_CACHE_LOCK:
        hit = _FILE_CACHE.get(path)
        if hit and hit[0] == sig:
            return hit[1]
    try:
        with open(path, 'r', encoding='utf-8', errors='replace') as f:
            txt = f.read()
        with _FILE_CACHE_LOCK:
            _FILE_CACHE[path] = (sig, txt)
        return txt
    except Exception:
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


LAST_GOOD_CFG = {'tenant': '', 'wsPath': '', 'jwt': '', 'jwtFromCred': False}


def get_config(sid=None):
    capture = read_if_exists(CAPTURE)
    auth = read_if_exists(AUTH_FILE)

    tenant = grab(capture, 'tenantUrl') or grab(auth, 'tenantUrl')
    ws_path = grab(capture, 'wsConnectPath') or grab(auth, 'wsConnectPath')
    jwt = grab(capture, 'jwt') or grab(auth, 'jwt')
    jwt_from_cred = False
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
        if not jwt and LAST_GOOD_CFG['jwt']:
            jwt = LAST_GOOD_CFG['jwt']
            jwt_from_cred = bool(LAST_GOOD_CFG.get('jwtFromCred'))

    # 没抓过包也能连：凭据管理器里存着 tenant_url 和能续期的 access token，
    # wsConnectPath 是固定路径，URL 整个可以拼出来。只有这条路也不通时，
    # 才需要回 mitmproxy 抓一次。
    if (not ws_path or not tenant) and AUTO_TOKEN:
        cred_tenant = _cred_get(_cred_json() or {}, 'tenant_url')
        if cred_tenant:
            tenant = tenant or cred_tenant
            ws_path = ws_path or '/streaming/quickwork-chat-bidirectional-stream'
            log('no capture found; synthesizing the socket url from the credential store')

    if not ws_path or not tenant:
        raise RuntimeError(
            'Quick 登录凭据缺失：captured-session.json / quick-auth.json 里没有连接地址，'
            '凭据管理器里也没有 tenant_url（Quick 桌面端是否登录过？）。'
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

    # 合成的 URL 上没有 token 参数：直接把凭据管理器里那张塞进去，并补上
    # surfaceType（没有它服务端在 HTTP 握手阶段就 401）。outpostId 不需要，
    # session_connect 里给空默认值就能过。
    # 抓包拿到的那个 token 一小时就作废。凭据管理器里存着 refresh_token，能自己
    # 续 —— 换掉 URL 上的 token，并同步更新同源的 bearer jwt（包括 LAST_GOOD_CFG
    # 复用的凭据型 jwt），否则 WebSocket 能通但附件上传仍会拿着旧 jwt 报 401。
    if AUTO_TOKEN:
        if 'token=' not in url:
            fresh = _fresh_token()
            if fresh:
                if 'surfaceType=' not in url:
                    sep2 = '&' if '?' in url else '?'
                    url = url + sep2 + 'surfaceType=QUICK_WORK_DESKTOP_WINDOWS'
                sep2 = '&' if '?' in url else '?'
                url = url + sep2 + 'token=' + quote(fresh, safe='')
                if _TOKEN_SEEN.get('v') != fresh:
                    _TOKEN_SEEN['v'] = fresh
                    log('token: %s… from the credential store, url synthesized (%d chars)'
                        % (fresh[:10], len(fresh)))
                if not jwt or jwt_from_cred:
                    if jwt and jwt != fresh:
                        log('bearer jwt refreshed from the credential store')
                    jwt = fresh
                    jwt_from_cred = True
        else:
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
                if not jwt or jwt_from_cred or (old_token and jwt == old_token):
                    if jwt != fresh:
                        log('bearer jwt refreshed from the same credential')
                    jwt = fresh
                    jwt_from_cred = True

    LAST_GOOD_CFG.update({'tenant': tenant, 'wsPath': ws_path, 'jwt': jwt,
                          'jwtFromCred': jwt_from_cred})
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


# --------------------------------------------------------------------------
# access token: read it from the credential store, refresh it before it dies
# --------------------------------------------------------------------------
# Quick 的 access_token 只有一个小时左右的寿命，而 mitmproxy 截到的只是那一瞬间
# 的快照 —— 这就是「每 30-60 分钟必须重新抓一次」的全部原因。凭据管理器里存着
# refresh_token（本次实测还剩 89 天），所以令牌可以自己续：先读现成的，快过期
# 了才去 OIDC 端点换一张新的。

TOKEN_CACHE = state_path('quick-token.json')
_TOKEN_LOCK = threading.Lock()
_MEM_TOKEN = {'token': '', 'exp': 0.0}
# 续期失败后冷却一段时间：一次请求最多打十几个端点，失败还每请求重试的话，
# 既拖慢每一轮，也会让 AWS 那边直接把 client 限流。
_REFRESH_BLOCK = {'until': 0.0, 'reason': ''}
# 只在换了新令牌时写一行日志，否则每个请求都会刷一条
_TOKEN_SEEN = {'v': ''}
# 默认开启（和 README / start.bat 一致）：显式设 QUICK_AUTO_TOKEN=0 才回到
# 「只用抓包那张」的旧行为，方便排查「凭据里那张令牌还是抓包 URL 有问题」。
AUTO_TOKEN = os.environ.get('QUICK_AUTO_TOKEN') != '0'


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
    _MEM_TOKEN['token'] = token or ''
    try:
        _MEM_TOKEN['exp'] = float(expires_at or 0)
    except Exception:
        _MEM_TOKEN['exp'] = 0.0
    try:
        atomic_write_json(TOKEN_CACHE, {
            'access_token': token, 'expires_at': expires_at, 'saved_at': time.time()
        })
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
        if not force and _MEM_TOKEN['token'] and _MEM_TOKEN['exp'] - now > 600:
            return _MEM_TOKEN['token']
        cache = _token_cache_read()
        cached = cache.get('access_token') or ''
        try:
            cached_exp = float(cache.get('expires_at') or 0)
        except Exception:
            cached_exp = 0.0
        if not force and cached and cached_exp - now > 600:
            _MEM_TOKEN['token'] = cached
            _MEM_TOKEN['exp'] = cached_exp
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
        if tok and exp - now > 300 and (not force or tok != _MEM_TOKEN.get('token')):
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


