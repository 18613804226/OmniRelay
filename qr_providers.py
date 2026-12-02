#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Provider 抽象：把上游分成 quick（内置）和 openai（任意兼容 URL）。

配置文件 state/quick-providers.json：
{"default": "quick", "providers": [{"id": "quick", "type": "quick"}]}
请求里的 model 写成 provider/model 时按前缀选；否则用 default。
"""

import copy
import json
import os
import sys
import tempfile
import threading

try:
    import qr_common
    BASE = qr_common.BASE
    FILE = qr_common.state_path('quick-providers.json')
except Exception:
    qr_common = None
    BASE = (os.path.dirname(sys.executable) if getattr(sys, 'frozen', False)
            else os.path.dirname(os.path.abspath(__file__)))
    FILE = os.path.join(BASE, 'quick-providers.json')
try:
    import qr_adapters
except Exception:
    qr_adapters = None

DEFAULT_LIST = (qr_adapters.builtin_provider_entries() if qr_adapters is not None
                else [{'id': 'quick', 'type': 'quick', 'label': 'Amazon Quick',
                       'description': 'Amazon Quick 桌面端（Opus / Sonnet / Haiku）',
                       'models': ['smart', 'balanced', 'fast']}])
DEFAULT = {'default': 'quick', 'providers': copy.deepcopy(DEFAULT_LIST)}

_CACHE_LOCK = threading.Lock()
_CACHE = {'path': '', 'sig': None, 'data': None}


def _merge_builtin_adapters(data):
    builtins = (qr_adapters.builtin_provider_entries() if qr_adapters is not None
                else copy.deepcopy(DEFAULT_LIST))
    plist = list(data.get('providers') or [])
    by_id = {p.get('id'): p for p in plist if isinstance(p, dict) and p.get('id')}
    for b in builtins:
        bid = b['id']
        if bid not in by_id:
            plist.insert(0, copy.deepcopy(b))
        else:
            existing = by_id[bid]
            for k in ('type', 'kind', 'label', 'description', 'models'):
                if not existing.get(k) and b.get(k):
                    existing[k] = copy.deepcopy(b[k])
    data['providers'] = plist
    if not data.get('default'):
        data['default'] = builtins[0]['id'] if builtins else 'quick'
    return data


def load():
    with _CACHE_LOCK:
        try:
            st = os.stat(FILE)
            sig = (st.st_mtime_ns, st.st_size)
            if _CACHE['path'] == FILE and _CACHE['sig'] == sig and _CACHE['data'] is not None:
                return copy.deepcopy(_CACHE['data'])
        except Exception:
            sig = None
        try:
            with open(FILE, 'r', encoding='utf-8') as f:
                data = json.load(f)
            if isinstance(data, dict) and isinstance(data.get('providers'), list):
                _merge_builtin_adapters(data)
                _CACHE['path'] = FILE
                _CACHE['sig'] = sig
                _CACHE['data'] = copy.deepcopy(data)
                return copy.deepcopy(data)
        except Exception:
            pass
        _CACHE['path'] = FILE
        _CACHE['sig'] = None
        _CACHE['data'] = None
    return _merge_builtin_adapters(copy.deepcopy(DEFAULT))


def save(data):
    parent = os.path.dirname(os.path.abspath(FILE))
    if parent:
        os.makedirs(parent, exist_ok=True)
    if qr_common is not None and hasattr(qr_common, 'atomic_write_json'):
        qr_common.atomic_write_json(FILE, data, indent=1)
    else:
        fd, tmp = tempfile.mkstemp(dir=parent or BASE, suffix='.tmp')
        try:
            with os.fdopen(fd, 'w', encoding='utf-8') as f:
                json.dump(data, f, ensure_ascii=False, indent=1)
            os.replace(tmp, FILE)
        except Exception:
            try:
                os.unlink(tmp)
            except Exception:
                pass
            raise
    with _CACHE_LOCK:
        _CACHE['sig'] = None
        _CACHE['data'] = None


def active_provider(data=None):
    """Return the single active client/provider dict (falling back to quick)."""
    d = data if isinstance(data, dict) else load()
    plist = d.get('providers') or []
    target = str(d.get('default') or 'quick').strip()
    for p in plist:
        if p.get('id') == target and p.get('enabled') is not False:
            return p
    for p in plist:
        if p.get('id') == 'quick':
            return p
    return plist[0] if plist else {'id': 'quick', 'type': 'quick', 'label': 'Amazon Quick'}


def resolve(model):
    """Strict single-active routing: only route to the currently active target."""
    active = active_provider()
    m = str(model or '')
    if active.get('type') == 'openai':
        prefix = str(active.get('id') or '').strip() + '/'
        if prefix != '/' and m.startswith(prefix):
            clean = m[len(prefix):]
            return active, clean or m
        return active, m
    return None, m