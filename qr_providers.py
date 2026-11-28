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
DEFAULT = {'default': 'quick',
           'providers': [{'id': 'quick', 'type': 'quick', 'label': 'Quick 桌面端'}]}

_CACHE_LOCK = threading.Lock()
_CACHE = {'path': '', 'sig': None, 'data': None}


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
                data.setdefault('default', 'quick')
                _CACHE['path'] = FILE
                _CACHE['sig'] = sig
                _CACHE['data'] = copy.deepcopy(data)
                return data
        except Exception:
            pass
        _CACHE['path'] = FILE
        _CACHE['sig'] = None
        _CACHE['data'] = None
    return copy.deepcopy(DEFAULT)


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


def resolve(model):
    """返回 (provider, model)；没有匹配的 openai provider 时返回 (None, model)。"""
    data = load()
    pid, rest = (model or '').split('/', 1) if '/' in (model or '') else (data.get('default'), model)
    for p in data['providers']:
        if p.get('id') == pid:
            if p.get('enabled') is False:
                return None, model
            if p.get('type') == 'openai':
                return p, rest or model
            return None, model
    return None, model