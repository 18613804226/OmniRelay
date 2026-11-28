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


def _split_line_comment(line):
    """在字符串外部查找 // 注释位置，返回 (代码部分, 注释部分)。"""
    in_str = False
    esc = False
    n = len(line)
    for idx in range(n - 1):
        ch = line[idx]
        if in_str:
            if esc:
                esc = False
            elif ch == '\\':
                esc = True
            elif ch == '"':
                in_str = False
        else:
            if ch == '"':
                in_str = True
            elif ch == '/' and line[idx + 1] == '/':
                return line[:idx], line[idx:]
    return line, ''


def _insert_kv(text, key, value):
    """在最后一个 } 前插入一个键，兼容 JSONC 尾逗号和 // 行注释。"""
    i = text.rfind('}')
    if i < 0:
        return '{\n  %s: %s\n}\n' % (json.dumps(key), json.dumps(value, ensure_ascii=False))
    head = text[:i]
    lines = head.splitlines(keepends=True)
    need_comma = False
    target_idx = -1
    for idx in range(len(lines) - 1, -1, -1):
        code, _cmt = _split_line_comment(lines[idx])
        stripped = code.rstrip()
        if not stripped:
            continue
        target_idx = idx
        need_comma = not (stripped.endswith('{') or stripped.endswith(','))
        break
    if need_comma and target_idx >= 0:
        raw_line = lines[target_idx]
        nl = '\n' if raw_line.endswith('\n') else ''
        body = raw_line[:-1] if nl else raw_line
        code, cmt = _split_line_comment(body)
        code_r = code.rstrip()
        ws = code[len(code_r):]
        lines[target_idx] = code_r + ',' + ws + cmt + nl
        head = ''.join(lines)
    head_r = head.rstrip('\r\n')
    tail = text[i:]
    return '%s\n  %s: %s\n%s' % (head_r, json.dumps(key), json.dumps(value, ensure_ascii=False), tail)


def patch_jsonc(text, updates):
    """只替换已有键的值；缺失的键插到末尾。保留注释、顺序和缩进。"""
    val_pat = r'(?:"(?:[^"\\]|\\.)*"|true|false|null|-?\d+(?:\.\d+)?)'
    for key, value in updates.items():
        pat = re.compile(r'^([ \t]*"%s"\s*:\s*)%s' % (re.escape(key), val_pat))
        repl = json.dumps(value, ensure_ascii=False)
        lines = text.splitlines(keepends=True)
        replaced = False
        for idx, line in enumerate(lines):
            code, cmt = _split_line_comment(line.rstrip('\r\n'))
            m = pat.match(code)
            if m:
                nl = '\r\n' if line.endswith('\r\n') else ('\n' if line.endswith('\n') else '')
                lines[idx] = m.group(1) + repl + code[m.end():] + cmt + nl
                replaced = True
                break
        if replaced:
            text = ''.join(lines)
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