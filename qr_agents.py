#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""把 quickrelay 写进各 Agent 的配置（只改一个键，保留注释/顺序）。

目前支持 Kilo Code（kilocode.*）和 Cline（cline.*），都是 VS Code 系
settings.json（JSONC）；找不到时用默认的 Code 用户设置路径。
"""

import json
import os
import re
import tempfile

AGENTS = {
    'kilo': {'ext': 'kilocode', 'label': 'Kilo Code'},
    'cline': {'ext': 'cline', 'label': 'Cline'},
}


def _candidates():
    appdata = os.environ.get('APPDATA') or ''
    for d in ('Code', 'Code - Insiders', 'VSCodium', 'Cursor'):
        if appdata:
            yield os.path.join(appdata, d, 'User', 'settings.json')
    home = os.path.expanduser('~')
    yield os.path.join(home, '.config', 'kilo', 'kilo.json')
    yield os.path.join(home, '.kilo', 'kilo.json')


def _insert_kv(text, key, value):
    """在最后一个 } 前插入一个键，尽量保持缩进。"""
    i = text.rfind('}')
    if i < 0:
        return '{\n  %s: %s\n}\n' % (json.dumps(key), json.dumps(value, ensure_ascii=False))
    head = text[:i].rstrip()
    sep = ',' if head and not head.endswith('{') else ''
    line = '%s\n  %s: %s\n' % (sep, json.dumps(key), json.dumps(value, ensure_ascii=False))
    return head + line + text[i:]


def patch_jsonc(text, updates):
    """只替换已有键的值；缺失的键插到末尾。保留注释、顺序和缩进。"""
    for key, value in updates.items():
        pat = re.compile(r'("%s"\s*:\s*)"(?:[^"\\]|\\.)*"' % re.escape(key))
        repl = json.dumps(value, ensure_ascii=False)
        if pat.search(text):
            text = pat.sub(lambda m: m.group(1) + repl, text, count=1)
        else:
            text = _insert_kv(text, key, value)
    return text


def write_agent(name, base_url, model, key='quickrelay', path=None):
    """写入一个 Agent 的配置，返回实际改动的文件。"""
    if name not in AGENTS:
        raise ValueError('unknown agent: ' + name + '（支持 ' + '/'.join(AGENTS) + '）')
    ext = AGENTS[name]['ext']
    updates = {
        ext + '.apiProvider': 'openai',
        ext + '.apiBaseUrl': base_url,
        ext + '.apiKey': key,
        ext + '.apiModelId': model,
    }
    target = path
    if not target:
        for c in _candidates():
            if os.path.exists(c):
                target = c
                break
    if not target:
        appdata = os.environ.get('APPDATA') or os.path.expanduser('~')
        target = os.path.join(appdata, 'Code', 'User', 'settings.json')
    os.makedirs(os.path.dirname(target), exist_ok=True)
    try:
        with open(target, 'r', encoding='utf-8') as f:
            text = f.read()
    except Exception:
        text = '{\n}\n'
    new = patch_jsonc(text, updates)
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(target), suffix='.tmp')
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as f:
            f.write(new)
        os.replace(tmp, target)
    except Exception:
        try:
            os.unlink(tmp)
        except Exception:
            pass
        raise
    return target