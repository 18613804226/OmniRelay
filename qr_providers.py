#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Provider 抽象：把上游分成 quick（内置）和 openai（任意兼容 URL）。

配置文件 state/quick-providers.json：
{"default": "quick", "providers": [{"id": "quick", "type": "quick"}]}
请求里的 model 写成 provider/model 时按前缀选；否则用 default。
"""

import json
import os
import sys
import tempfile

try:
    import qr_common
    BASE = qr_common.BASE
    FILE = qr_common.state_path('quick-providers.json')
except Exception:
    BASE = (os.path.dirname(sys.executable) if getattr(sys, 'frozen', False)
            else os.path.dirname(os.path.abspath(__file__)))
    FILE = os.path.join(BASE, 'quick-providers.json')
DEFAULT = {'default': 'quick',
           'providers': [{'id': 'quick', 'type': 'quick', 'label': 'Quick 桌面端'}]}


def load():
    try:
        with open(FILE, 'r', encoding='utf-8') as f:
            data = json.load(f)
        if isinstance(data, dict) and isinstance(data.get('providers'), list):
            data.setdefault('default', 'quick')
            return data
    except Exception:
        pass
    return json.loads(json.dumps(DEFAULT))


def save(data):
    fd, tmp = tempfile.mkstemp(dir=BASE, suffix='.tmp')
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