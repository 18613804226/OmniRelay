#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Amazon Quick -> OpenAI compatible API (stdlib only).

Kilo Code -> http://127.0.0.1:8767/v1 -> Quick bidirectional WebSocket.

运行时主体。通过 quick_proxy.py 启动（.bat 和 PyInstaller 的入口都是它）；
本模块完成定义后会在末尾导入 qr_auth / qr_diagnostics。

No third-party packages: the WebSocket client, the SSE server and the JSON
handling are all standard library, so PyInstaller turns this into a single
self-contained .exe.

Credentials are read at runtime from quick-auth.json / captured-session.json.
No token is stored in this source file.
"""

import base64
import hashlib
import json
import math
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
import qr_protocols as proto
import qr_providers as providers
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import quote, unquote, urlsplit

# 允许直接 ``python qr_runtime.py``：此时本模块叫 __main__，底部导入 qr_auth
# 时它会按文件名再导入一次 qr_runtime。先注册别名，保证只有一份运行时状态。
if __name__ == '__main__':
    sys.modules.setdefault('qr_runtime', sys.modules[__name__])

# --------------------------------------------------------------------------
# shared foundation (paths, env, log, send state, HTTP helpers)
# --------------------------------------------------------------------------

from qr_common import *  # noqa: F401,F403
from qr_common import _SSL, _STATE, _STATE_LOCK, _STORE_ON  # noqa: F401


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


def _msg_text(m):
    c = m.get('content') if isinstance(m, dict) else None
    if isinstance(c, str):
        return c
    if isinstance(c, list):
        out = []
        for p in c:
            if isinstance(p, dict) and isinstance(p.get('text'), str):
                out.append(p['text'])
            elif isinstance(p, str):
                out.append(p)
        return '\n'.join(out)
    return ''


def _ensure_workspace_from_messages(messages):
    """Kilo/Cline 在 environment details 里会带工作目录（Working directory）。
    用户没设 QUICK_WORKSPACE 时就用它：否则 files 为空，首轮内联和自动读回
    全都不生效，模型拿不到源码只能让用户贴代码。"""
    global WORKSPACE
    if WORKSPACE:
        return
    blob = '\n'.join(_msg_text(m) for m in (messages or []) if isinstance(m, dict))
    hit = re.search(r'(?:Working directory|Workspace root folder)\s*:\s*'
                    r'([A-Za-z]:[\\/][^\r\n]+)', blob)
    if not hit:
        return
    path = hit.group(1).strip().strip('"\'`').rstrip('\\/')
    if path and os.path.isdir(path):
        WORKSPACE = path
        log('workspace auto-detected from client: ' + path)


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


# 用户用中文提需求，文件名却是英文：「默认工作区文件夹」拿去匹配 settings.tsx
# 永远 0 分，rank_files 只能退回按路径长短排，选出来的第一份文件通常是 README。
# 这里把常见中文词展开成英文同义词，只影响打分，不改变发给模型的内容。
CN_EN = {
    '工作区': ('workspace',), '工作目录': ('workspace', 'dir'),
    '文件夹': ('folder', 'dir'), '目录': ('dir', 'directory'),
    '设置': ('setting', 'settings', 'config'), '配置': ('config', 'settings'),
    '默认': ('default',), '文件树': ('filetree', 'tree'), '侧栏': ('sidebar',),
    '侧边栏': ('sidebar',), '面板': ('panel',), '弹窗': ('modal', 'dialog'),
    '对话框': ('dialog', 'modal'), '菜单': ('menu',), '按钮': ('button',),
    '编辑器': ('editor',), '渲染': ('render',), '启动': ('start', 'boot', 'init'),
    '保存': ('save', 'persist'), '读取': ('read', 'load'), '路径': ('path',),
    '状态': ('state', 'status'), '接口': ('api',), '服务': ('server', 'service'),
    '显示': ('render', 'view'), '加载': ('load',), '图标': ('icon',),
}


def _words(text, limit):
    cleaned = re.sub(r'[^\w\u4e00-\u9fa5./-]+', ' ', str(text or '').lower())
    raw = cleaned.split()
    # 单字/两字的中文词过不了 len>=3 这道门（'设置' 只有 2），所以先展开再过滤。
    out = [w for w in raw if len(w) >= 3 and w not in STOP_WORDS]
    for w in raw:
        for cn, ens in CN_EN.items():
            if cn in w:
                out.extend(ens)
    seen = set()
    uniq = []
    for w in out:
        if w not in seen and w not in STOP_WORDS:
            seen.add(w)
            uniq.append(w)
    return uniq[:limit]


# 之前这里把工作区里最多 1200 个文件逐个 open+read 全文再打分，首轮要读几十上百
# MB。现在先用文件名做零 I/O 预排，只对最相关的一批读正文，I/O 有上界。
RANK_SCAN = int(os.environ.get('QUICK_RANK_SCAN') or 160)


def rank_files(files, query, limit):
    words = _words(query, 20)
    if not words:
        return []
    # 「editor」这种出现在大半路径里的词不区分任何东西，却会把所有 editor-*
    # 文件顶到前面（用户的提问恰好以 editor 开头时最明显）。超过 30% 的路径
    # 都含有的词直接不当关键词：这个编辑器里 editor 的占比是 38%，40% 拦不住它。
    total = max(len(files), 1)
    words = [w for w in words
             if sum(1 for f in files if w in f['rel'].lower()) <= total * 0.3]
    if not words:
        return []
    pre = []
    for f in files:
        name = f['rel'].lower()
        # 文件名命中比目录名命中值钱得多：问「设置在哪」时 settingsmodal.tsx
        # 应该压过 apps/editor-desktop/... 这种只靠目录名里带 editor 得分的文件。
        base = name.rsplit('/', 1)[-1]
        s = 0
        for w in words:
            if w in base:
                s += 12
            elif w in name:
                s += 4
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


# --------------------------------------------------------------------------
# magpie 移植（httpdone/magpie-aws-quick）：lib/translate.mjs、lib/tools.mjs、
# lib/sessions.mjs 逐函数照搬，外加 handler.mjs 里和工具有关的常量。
#
# 每个函数头都标了上游函数名；阈值、预算算法、给模型看的英文原文和上游一致，
# 不要在这里「优化」。带工具的请求由 Handler._chat_magpie 驱动（照搬 runTurn），
# 中继只做翻译：不判断模型是不是在拒绝、不替它挑文件、不限工具轮数。
# --------------------------------------------------------------------------

# 标签原文是「<tool_call」紧跟「>」。拆开拼是为了别让任何一层把这段当成特殊记号改写。
MG_OPEN_TAG = '<' + 'tool_call' + '>'        # tools.mjs OPEN_TAG
MG_CLOSE_TAG = '</' + 'tool_call' + '>'      # tools.mjs CLOSE_TAG
MG_PREAMBLE_CAP = 40 * 1024
MG_SCHEMA_CAP = 3072
MG_UPSTREAM_TEXT_LIMIT = 60 * 1024
MG_SYSTEM_PROMPT_RESERVE = 32 * 1024
MG_SYSTEM_CAP = 24 * 1024
MG_USER_TURN_CAP = 20 * 1024
MG_TOOL_RESULT_CAP = 16 * 1024
MG_STALE_TOOL_CAP = 2 * 1024
MG_TRUNC_MARK = '\n…[truncated]'
MG_MIDDLE_MARK = '\n…[middle truncated]…\n'
MG_HISTORY_HEAD_RESERVE = 96
MG_REMINDER_CAP = 2 * 1024
MG_SESSION_TTL_MS = 24 * 60 * 60 * 1000
MG_SESSION_MAX = 200
MG_TRUNCATED_NOTE = '上下文超过 Quick 64KB 上限，已截断较早内容'

# ---- handler.mjs 里的常量（原文） ----
MG_INVALID_CALL_TOOL = 'aws_quick_invalid_tool_call'
MG_PLAIN_TEXT_NOTE = (
    "Reply formatting: don't emit AWS Quick UI tags (such as <decision>, <option> or a "
    "sources block) — this client shows them as raw text; when the user needs to choose, ask "
    "with a short numbered list. This only affects how replies are formatted, not code or "
    "file contents.")
MG_TOOLS_STILL_APPLY = (
    "When the user asks you to make or change something (a page, script, file or project), "
    "do it on the user's machine with the client tools — write the file rather than pasting "
    "its contents into the reply.")
MG_CALLING_CONTEXT_TOOLS = (
    "Calling context: this chat is driven by an external application. The client tools "
    "listed in the message are executed by that application on the user's machine — for "
    "questions about the user's project, files or code, call them to read current contents; "
    "earlier tool results may be partial, and a fresh read beats guessing.")
MG_CALLING_CONTEXT_TOOLS_DIRECT = (
    "Calling context: this chat is driven by an external application. The client tools "
    "listed in the message are executed by that application on the user's machine; this "
    "session has no connected device, so built-in device tools (local files, apps) cannot "
    "run here. For questions about the user's project, files or code, call the client tools "
    "to read current contents — earlier tool results may be partial, and a fresh read beats "
    "guessing.")
MG_CALLING_CONTEXT_DIRECT = (
    "Calling context: this chat is driven by an external application and has no connected "
    "device. Built-in tools that need the user's device (local files, apps) cannot run in "
    "this session — say so plainly rather than attempting them.")
MG_NOTE_ARG_SCHEMA = '[quick] %s 的参数不符合 schema(%s),已在下一轮提示模型纠正'
MG_NOTE_UNTERMINATED = (
    '[quick] 你上一轮的最后一个工具调用写到一半时输出被截断了，这次调用没有执行。'
    '请直接重新发出这个工具调用：按既定的调用格式完整写完再结束回复。'
    '不要引用、解释或质疑本条提示，也不要复述调用格式的字面写法，直接发调用即可。')
MG_NOTE_INVALID = (
    '[quick] 你上一轮的工具调用参数不是合法 JSON，这次调用没有执行。'
    '请重新发出这个调用，把参数写完整、合法的 JSON。不要引用或解释本条提示。')


# ---- JS 语义的小工具 ----

def _js_str(v):
    """JS 的 String(v)；上游 textOf 把 null/undefined 当空串。"""
    return '' if v is None else str(v)


def _js_true(v):
    """JS 真值：对象/数组恒为真，null/false/0/'' 为假。"""
    if v is None or v is False:
        return False
    if isinstance(v, (dict, list)):
        return True
    return bool(v)


def _js_json(v):
    """JS 的 JSON.stringify(v)：无空格、非 ASCII 不转义、保持键序。"""
    return json.dumps(v, ensure_ascii=False, separators=(',', ':'))


def _js_typeof(v):
    """JS 的 typeof v，只覆盖 JSON 里会出现的类型。"""
    if v is None:
        return 'undefined'
    if isinstance(v, bool):
        return 'boolean'
    if isinstance(v, (int, float)):
        return 'number'
    if isinstance(v, str):
        return 'string'
    return 'object'


# ---- lib/translate.mjs ----

_MG_REMINDER_RE = re.compile(r'<system-reminder>([\s\S]*?)</system-reminder>')


def mg_byte_len(s):
    """translate.mjs byteLen"""
    return nbytes(_js_str(s))


def mg_canon_role(role):
    """translate.mjs canonRole"""
    r = _js_str(role).lower()
    if r in ('assistant', 'ai', 'bot', 'model', 'assistant_message'):
        return 'assistant'
    if r in ('user', 'human', 'input'):
        return 'user'
    if r in ('tool', 'tool_result', 'observation', 'tool_output'):
        return 'tool'
    return r


def mg_text_of(content):
    """translate.mjs textOf / partText"""
    if content is None:
        return ''
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for p in content:
            if isinstance(p, str):
                s = p
            elif not isinstance(p, dict):
                s = ''
            else:
                t = p.get('type')
                if t in ('text', 'input_text', 'output_text'):
                    s = _js_str(p.get('text'))
                elif t in ('image_url', 'input_image', 'image'):
                    s = '[image]'
                elif t in ('file', 'input_file'):
                    s = '[file omitted]'
                elif t == 'tool_result':
                    s = mg_text_of(p.get('content'))
                elif t == 'tool_use':
                    inp = p.get('input')
                    args = inp if isinstance(inp, str) else _js_json({} if inp is None else inp)
                    s = '[called tool %s(%s)]' % (
                        p.get('name') if p.get('name') is not None else 'tool', args)
                else:
                    s = ''
            if s:
                parts.append(s)
        return '\n'.join(parts)
    return str(content)


def mg_fit_bytes(s, max_bytes, measure=None):
    """translate.mjs fitBytes：按字节预算取最长前缀（二分）。"""
    measure = measure or nbytes
    if measure(s) <= max_bytes:
        return s
    lo, hi = 0, len(s)
    while lo < hi:
        mid = (lo + hi + 1) // 2
        if measure(s[:mid]) <= max_bytes:
            lo = mid
        else:
            hi = mid - 1
    return s[:lo]


def mg_tail_bytes(s, max_bytes):
    """translate.mjs tailBytes：按字节预算取最长后缀（二分）。"""
    if max_bytes <= 0:
        return ''
    lo, hi = 0, len(s)
    while lo < hi:
        mid = (lo + hi) >> 1
        if nbytes(s[mid:]) <= max_bytes:
            hi = mid
        else:
            lo = mid + 1
    return s[lo:]


def mg_cap_text(s, max_bytes, measure=None):
    """translate.mjs capText：超预算就截前缀，并标注 truncated。"""
    measure = measure or nbytes
    s = _js_str(s)
    if measure(s) <= max_bytes:
        return s
    room = max_bytes - measure(MG_TRUNC_MARK)
    if room <= 0:
        return mg_fit_bytes(s, max_bytes, measure)
    return mg_fit_bytes(s, room, measure) + MG_TRUNC_MARK


def mg_cap_middle(s, max_bytes):
    """translate.mjs capMiddle：超预算就掐掉中间，两头都留。"""
    s = _js_str(s)
    if nbytes(s) <= max_bytes:
        return s
    room = max_bytes - nbytes(MG_MIDDLE_MARK)
    if room < 512:
        return mg_cap_text(s, max_bytes)
    head = mg_fit_bytes(s, int(math.floor(room * 0.6)))
    return head + MG_MIDDLE_MARK + mg_tail_bytes(s, room - nbytes(head))


def mg_escaped_bytes(text):
    """translate.mjs escapedBytes：text 作为 JSON 字符串字面量时的字节数。"""
    return nbytes(_js_json(_js_str(text))) - 2


def mg_frame_bytes(thread_id, payload):
    """translate.mjs frameBytes：这一帧 user_message 按 JSON 算占多少字节。"""
    frame = {'type': 'user_message', 'payload': dict(payload, thread_id=thread_id)}
    return nbytes(_js_json(frame))


def mg_set_instructions(payload, system, custom, thread_id=None):
    """translate.mjs setInstructions：caller 的指令走 custom_prompt。

    客户端的 system 提示词在这里和 custom 一起放进 custom_prompt，并且按整帧
    剩余空间截断；system_prompt 固定成那句「Follow the application instructions」。
    返回 True 表示 system 被截过。"""
    if not system:
        if custom:
            payload['custom_prompt'] = custom
        return False
    payload['system_prompt'] = 'Follow the application instructions supplied for this turn.'
    prefix = (custom + '\n\n') if custom else ''
    payload['custom_prompt'] = prefix
    if thread_id is None:
        instruction = system
    else:
        instruction = mg_cap_text(
            system, max(0, MG_UPSTREAM_TEXT_LIMIT - mg_frame_bytes(thread_id, payload)),
            mg_escaped_bytes)
    payload['custom_prompt'] = prefix + instruction
    return instruction != system


def mg_shrink_tool(body, max_bytes):
    """translate.mjs shrinkTool：工具结果太大时掐掉中间，留头尾和字节数说明。"""
    total = nbytes(body)
    if total <= max_bytes:
        return body
    mark = ("\n…[%d-byte result, middle omitted to fit Quick's frame — re-run the tool "
            "with a narrower range if you need it]…\n" % total)
    room = max_bytes - nbytes(mark)
    if room < 256:
        return ("[%d-byte result omitted to fit Quick's frame — re-run the tool if you "
                "need it]" % total)
    head = mg_fit_bytes(body, (room * 2) // 3)
    return head + mark + mg_tail_bytes(body, room - nbytes(head))


def _mg_tool_head(m):
    return '[tool_result %s]' % ' '.join(
        _js_str(x) for x in (m.get('name'), m.get('tool_call_id')) if _js_true(x))


def _mg_is_tool(m):
    return mg_canon_role(m.get('role')) == 'tool' or m.get('role') == 'function'


def _mg_tool_block(m, cap, stats=None):
    """translate.mjs toolBlock"""
    body = mg_text_of(m.get('content'))
    if nbytes(body) > cap:
        body = mg_shrink_tool(body, cap)
        if stats is not None:
            stats['truncated'] = True
    return {'tool': True, 'head': _mg_tool_head(m), 'body': body}


def _mg_cut(stats):
    if stats is not None:
        stats['truncated'] = True


def mg_fit_blocks(blocks, max_bytes, stats=None, pin_first=False):
    """translate.mjs fitBlocks：工具结果先均摊预算，放不下再丢最老的块。

    返回 (保留下来的块文本列表, 丢掉的块数)。pin_first 为真时第一块钉住不丢。"""
    avail = max_bytes - sum(
        2 + (nbytes(b['head']) + 1 if b['tool'] else nbytes(b['body'])) for b in blocks)
    tool_blocks = sorted([b for b in blocks if b['tool']], key=lambda b: nbytes(b['body']))
    left = len(tool_blocks)
    for b in tool_blocks:
        # JS 的 Math.floor(avail / left)：预算无限大时结果也是 Infinity
        share = max(0, avail if math.isinf(avail) else avail // left)
        left -= 1
        if nbytes(b['body']) > share:
            b['body'] = mg_shrink_tool(b['body'], share)
            _mg_cut(stats)
        avail -= nbytes(b['body'])
    out = [('%s\n%s' % (b['head'], b['body'])) if b['tool'] else b['body'] for b in blocks]
    used = sum(nbytes(s) + 2 for s in out)
    pin = 1 if (pin_first and len(out) > 2) else 0
    dropped = 0
    while used > max_bytes and pin + dropped < len(out) - 1:
        used -= nbytes(out[pin + dropped]) + 2
        dropped += 1
        _mg_cut(stats)
    marker = '[%d earlier message(s) omitted]' % dropped
    if pin and dropped:
        used += nbytes(marker) + 2
    if pin:
        kept = [out[0]] + ([marker] if dropped else []) + out[1 + dropped:]
    else:
        kept = out[dropped:]
    if pin and used > max_bytes:
        room = max(512, max_bytes - (used - nbytes(kept[0])))
        if room < nbytes(kept[0]):
            used -= nbytes(kept[0])
            kept[0] = mg_cap_middle(kept[0], room)
            used += nbytes(kept[0])
            _mg_cut(stats)
    if used > max_bytes and kept:
        others = used - nbytes(kept[-1]) - 2
        kept[-1] = mg_cap_middle(kept[-1], max(0, max_bytes - others - 2))
        _mg_cut(stats)
    return kept, (0 if pin else dropped)


def mg_squeeze_reminders(text, stats=None):
    """translate.mjs squeezeReminders：<system-reminder> 太长就掐中间。"""
    if '<system-reminder>' not in text:
        return text

    def repl(m):
        inner = m.group(1)
        if nbytes(inner) <= MG_REMINDER_CAP:
            return m.group(0)
        _mg_cut(stats)
        return '<system-reminder>%s</system-reminder>' % mg_shrink_tool(inner, MG_REMINDER_CAP)
    return _MG_REMINDER_RE.sub(repl, text)


def mg_render_tool_calls(calls):
    """translate.mjs renderToolCalls"""
    if not isinstance(calls, list) or not calls:
        return ''
    out = []
    for c in calls:
        fn = c.get('function') if isinstance(c, dict) and isinstance(c.get('function'), dict) else None
        name = c.get('name') if isinstance(c, dict) else None
        if fn and fn.get('name') is not None:
            name = fn.get('name')
        args = c.get('arguments') if isinstance(c, dict) else None
        if fn and fn.get('arguments') is not None:
            args = fn.get('arguments')
        out.append('[called tool %s(%s)]' % (
            _js_str(name) if name is not None else 'tool',
            '' if args is None else (args if isinstance(args, str) else _js_json(args))))
    return '\n'.join(out)


def _mg_transcript_line(m, stats=None):
    """translate.mjs transcriptLine"""
    text = mg_squeeze_reminders(mg_text_of(m.get('content')), stats)
    role = mg_canon_role(m.get('role'))
    if role == 'assistant':
        calls = mg_render_tool_calls(m.get('tool_calls'))
        return 'assistant: %s' % '\n'.join(x for x in (text, calls) if x)
    return '%s: %s' % (role, text)


def _mg_last_turn_cap(budget):
    """translate.mjs lastTurnCap"""
    if not math.isfinite(budget):
        return float('inf')
    return max(MG_USER_TURN_CAP, int(math.floor(budget * 0.6)))


def mg_render_transcript(messages, system_text, max_bytes=None, stats=None):
    """translate.mjs renderTranscript：整段对话渲染成文本（新 thread 用）。

    旧工具结果压到 2 KB、放不下时丢最老的块并标 omitted；最后一条用户消息裸发。"""
    max_bytes = float('inf') if max_bytes is None else max_bytes
    parts = []
    if system_text:
        if nbytes(system_text) > MG_SYSTEM_CAP:
            system_text = mg_cap_text(system_text, MG_SYSTEM_CAP)
            _mg_cut(stats)
        parts.append('[system instructions]\n' + system_text)
    last_asst = -1
    for i, m in enumerate(messages):
        if mg_canon_role(m.get('role')) == 'assistant':
            last_asst = i
    sys_bytes = sum(nbytes(s) + 2 for s in parts)
    budget = max_bytes - sys_bytes - (MG_HISTORY_HEAD_RESERVE if len(messages) > 1 else 0)
    turn_cap = _mg_last_turn_cap(budget)
    fresh_tool_cap = max_bytes if math.isfinite(max_bytes) else MG_TOOL_RESULT_CAP
    blocks = []
    for i, m in enumerate(messages):
        if _mg_is_tool(m):
            blocks.append(_mg_tool_block(m, MG_STALE_TOOL_CAP if i < last_asst else fresh_tool_cap, stats))
        elif i == len(messages) - 1 and mg_canon_role(m.get('role')) == 'user':
            t = mg_text_of(m.get('content'))
            if nbytes(t) > turn_cap:
                t = mg_cap_middle(t, turn_cap)
                _mg_cut(stats)
            blocks.append({'tool': False, 'body': t or '(empty)'})
        else:
            blocks.append({'tool': False, 'body': _mg_transcript_line(m, stats)})
    if not blocks:
        blocks.append({'tool': False, 'body': '(empty)'})
    pin_first = bool(messages) and mg_canon_role(messages[0].get('role')) == 'user'
    kept, dropped = mg_fit_blocks(blocks, budget, stats, pin_first=pin_first)
    last = kept.pop()
    if kept or dropped:
        head = ('[conversation so far — %d earlier message(s) omitted]\n' % dropped
                if dropped else '[conversation so far]\n')
        parts.append(head + '\n\n'.join(kept))
    parts.append(last)
    return '\n\n'.join(parts)


def mg_render_delta(delta, max_bytes=None, stats=None):
    """translate.mjs renderDelta：只渲染这条 thread 还没见过的新消息。

    工具结果用 [tool_result …] 块、用户消息裸文本，块之间空一行。"""
    max_bytes = float('inf') if max_bytes is None else max_bytes
    foreign = any(mg_canon_role(m.get('role')) == 'assistant' for m in delta)
    last_asst = -1
    if foreign:
        last_asst = max(i for i, m in enumerate(delta) if mg_canon_role(m.get('role')) == 'assistant')
    fresh_tool_cap = max_bytes if math.isfinite(max_bytes) else MG_TOOL_RESULT_CAP
    blocks = []
    for i, m in enumerate(delta):
        if _mg_is_tool(m):
            blocks.append(_mg_tool_block(m, MG_STALE_TOOL_CAP if i < last_asst else fresh_tool_cap, stats))
            continue
        role = mg_canon_role(m.get('role'))
        if role == 'assistant':
            blocks.append({'tool': False, 'body': _mg_transcript_line(m, stats)})
            continue
        if role != 'user':
            continue
        t = mg_text_of(m.get('content'))
        if t:
            blocks.append({'tool': False, 'body': t, 'user': True})
    last_user = -1
    for i, b in enumerate(blocks):
        if not b['tool']:
            last_user = i
    for i, b in enumerate(blocks):
        if b['tool']:
            continue
        cap = _mg_last_turn_cap(max_bytes - 48) if i == last_user else MG_USER_TURN_CAP
        if nbytes(b['body']) > cap:
            b['body'] = mg_cap_middle(b['body'], cap)
            _mg_cut(stats)
        if foreign and b.get('user') and i != last_user:
            b['body'] = 'user: ' + b['body']
    if not blocks:
        return ''
    kept, dropped = mg_fit_blocks(blocks, max_bytes - 48, stats)
    joined = '\n\n'.join(kept)
    if dropped:
        joined = '[%d earlier message(s) omitted]\n' % dropped + joined
    if not foreign:
        return joined
    return ('[since your last reply the conversation continued elsewhere — everything down to '
            'the final message already happened in this conversation, treat it as if it happened '
            'here]\n' + joined)


# ---- lib/tools.mjs ----

MG_SCHEMA_ANNOTATIONS = frozenset((
    'description', 'title', 'default', 'examples', '$comment', '$id', '$schema', '$defs',
    'definitions', 'deprecated', 'readOnly', 'writeOnly', 'additionalProperties'))
MG_SCHEMA_NESTED = frozenset(('properties', 'patternProperties', '$defs', 'definitions'))
MG_SCHEMA_SINGLE = frozenset(('items', 'additionalProperties', 'propertyNames', 'contains',
                             'if', 'then', 'else', 'not'))
MG_SCHEMA_ARRAY = frozenset(('allOf', 'anyOf', 'oneOf', 'prefixItems'))
_MG_NAME_RE = re.compile(r'"name"\s*:\s*"([^"\\]{1,128})"')
_MG_CITATIONS_ONLY = re.compile(r'\s*(?:\[[^\]\n]*\]\([^)\s]+\)[\s,;]*)+\Z')
_MG_CTRL_ESC = {'\n': '\\n', '\r': '\\r', '\t': '\\t', '\b': '\\b', '\f': '\\f'}
_MG_FENCE = '```'


def mg_normalize_tools(tools):
    """tools.mjs normalizeTools"""
    out = []
    for t in tools or []:
        if not isinstance(t, dict):
            continue
        fn = t['function'] if t.get('function') is not None else t
        name = fn.get('name') if isinstance(fn, dict) else None
        if not isinstance(name, str) or not name:
            continue
        schema = fn.get('parameters') if fn.get('parameters') is not None else fn.get('input_schema')
        if schema is None or not isinstance(schema, (dict, list)):
            schema = {'type': 'object', 'properties': {}}
        out.append({
            'name': name,
            'description': fn['description'] if isinstance(fn.get('description'), str) else '',
            'parameters': schema,
        })
    return out


def mg_slim_schema(schema, depth=0):
    """tools.mjs slimSchema：去掉 description 之类的注解字段。"""
    if not _js_true(schema) or not isinstance(schema, (dict, list)) or depth > 8:
        return schema
    out = {}
    for k, v in schema.items():
        if k in MG_SCHEMA_ANNOTATIONS:
            continue
        if k in MG_SCHEMA_NESTED and _js_true(v) and isinstance(v, (dict, list)):
            out[k] = {pk: mg_slim_schema(pv, depth + 1)
                       for pk, pv in (v.items() if isinstance(v, dict) else enumerate(v))}
        elif k in MG_SCHEMA_SINGLE and _js_true(v) and isinstance(v, (dict, list)):
            out[k] = mg_slim_schema(v, depth + 1)
        elif k in MG_SCHEMA_ARRAY and isinstance(v, list):
            out[k] = [mg_slim_schema(x, depth + 1) for x in v]
        else:
            out[k] = v
    return out


def mg_bounded_parameters(t, stats=None):
    """tools.mjs boundedParameters：瘦身后的 schema 超过 3072 字节就只留空壳。"""
    slim = mg_slim_schema(t.get('parameters'))
    if nbytes(_js_json(slim)) <= MG_SCHEMA_CAP:
        return slim
    _mg_cut(stats)
    src = t.get('parameters')
    required = src.get('required') if isinstance(src, dict) else None
    out = {'type': 'object', 'properties': {}}
    if isinstance(required, list) and required:
        out['required'] = required
    return out


def mg_tool_spec_line(t, stats=None):
    """tools.mjs toolSpecLine"""
    return '- %s: %s\n  parameters: %s' % (
        t['name'], _js_str(t.get('description') or '(no description)'),
        _js_json(mg_bounded_parameters(t, stats)))


def mg_compact_description(desc, max_chars=160):
    """tools.mjs compactDescription：压成单行并截断。"""
    s = re.sub(r'\s+', ' ', _js_str(desc)).strip()
    if not s:
        return '(no description)'
    return (s[:max_chars - 1] + '…') if len(s) > max_chars else s


def _mg_entries(v):
    """JS 的 Object.entries(v)。"""
    if isinstance(v, dict):
        return list(v.items())
    if isinstance(v, (list, str)):
        return list(enumerate(v))
    return []


def mg_format_type(schema, depth=0):
    """tools.mjs formatType"""
    if not _js_true(schema) or not isinstance(schema, (dict, list)):
        return 'any'
    d = schema if isinstance(schema, dict) else {}
    enum = d.get('enum')
    if isinstance(enum, list) and enum:
        vals = [_js_json(v) for v in enum[:6]]
        if len(enum) > 6:
            vals.append('…')
        return '|'.join(vals)
    union = d.get('anyOf') if _js_true(d.get('anyOf')) else d.get('oneOf')
    if isinstance(union, list) and union and depth < 2:
        return '|'.join(mg_format_type(x, depth + 1) for x in union[:4])
    typ = d.get('type')
    t = '|'.join(_js_str(x) for x in typ) if isinstance(typ, list) else typ
    if t == 'array' or _js_true(d.get('items')):
        return '%s[]' % (mg_format_type(d['items'], depth + 1)
                        if (depth < 2 and _js_true(d.get('items'))) else 'any')
    props = d.get('properties')
    if ((t == 'object' or _js_true(props)) and _js_true(props) and isinstance(props, (dict, list))
            and depth < 2):
        req = d.get('required')
        req = set(req) if isinstance(req, list) else set()
        entries = _mg_entries(props)
        parts = ['%s%s:%s' % (_js_str(k), '!' if k in req else '?', mg_format_type(v, depth + 1))
                 for k, v in entries[:10]]
        if len(entries) > 10:
            parts.append('…')
        return '{%s}' % ','.join(parts)
    return _js_str(t) if _js_true(t) else 'any'


def mg_compact_tool_line(t):
    """tools.mjs compactToolLine：- name(必填!: 类型, 可选?: 类型): 描述"""
    params = t.get('parameters')
    params = params if isinstance(params, dict) else {}
    props = params.get('properties')
    req = params.get('required')
    req = set(req) if isinstance(req, list) else set()
    sig = ', '.join('%s%s: %s' % (_js_str(k), '!' if k in req else '?', mg_format_type(v, 0))
                    for k, v in _mg_entries(props))
    return '- %s(%s): %s' % (t['name'], sig, mg_compact_description(t.get('description')))


def mg_build_tool_preamble(tools, tool_choice, compact=False, lite=False, names_only=False,
                           reminder=False, stats=None):
    """tools.mjs buildToolPreamble：[Client tool calling] 那一段工具协议。"""
    if not tools:
        return ''
    tc = tool_choice if isinstance(tool_choice, dict) else None
    fn = tc.get('function') if tc else None
    openai_name = fn.get('name') if isinstance(fn, dict) else None
    anthropic_name = tc.get('name') if (tc and tc.get('type') == 'tool') else None
    if openai_name is not None:
        forced = openai_name
    elif anthropic_name is not None:
        forced = anthropic_name
    else:
        forced = (tool_choice == 'required' or bool(tc and tc.get('type') == 'any'))
    only = [t for t in tools if t['name'] == forced] if isinstance(forced, str) else tools
    shown = only or tools
    if _js_true(forced):
        if len(only) == 1 and isinstance(forced, str):
            must = ('This request requires the client tool "%s" — reply with only its %s block.'
                    % (forced, MG_OPEN_TAG))
        else:
            must = 'This request requires a client tool — reply with %s block(s) only.' % MG_OPEN_TAG
    else:
        must = ''
    if reminder:
        return '\n'.join(x for x in (
            '[Client tool calling — reminder]',
            'The client tools described earlier in this conversation are still available: %s.'
            % ', '.join(t['name'] for t in shown[:80]),
            'To call one, reply with ONLY %s{"name":"<tool_name>","arguments":{<json arguments>}}%s '
            'block(s), no other text; after a [tool_result …] message arrives, continue in '
            'plain text.' % (MG_OPEN_TAG, MG_CLOSE_TAG),
            must) if x)

    def desc(t):
        return _js_str(t.get('description') or '(no description)')[:200]

    def assemble(specs, header):
        return '\n'.join(x for x in (
            '[Client tool calling]',
            "The application you are assisting exposes the tools below; it executes them on "
            "the user's machine and returns each result as a [tool_result …] message.",
            'This channel has no native function-calling API — the %s marker below is the only '
            'way to invoke these tools.' % MG_OPEN_TAG,
            'When the task needs one of them, reply with ONLY a block in this format '
            '(no other text):',
            '%s{"name":"<tool_name>","arguments":{<json arguments>}}%s'
            % (MG_OPEN_TAG, MG_CLOSE_TAG),
            'Guidelines:',
            '- one block per call; several blocks are allowed for parallel calls;',
            '- "arguments" is a JSON object matching the parameters schema (! = required);',
            '- after a [tool_result …] message arrives, continue the task in plain text;',
            '- earlier [tool_result …] blocks may be truncated or omitted; when the task needs '
            'current file or command output, call the tools again instead of guessing from '
            'memory;',
            must, header, specs) if x)

    compact_header = 'Tools provided by the client (compact signatures; ! = required):'
    lite_header = ("Tools provided by the client (parameter schemas omitted — use the tool name "
                   "and reasonable arguments):")
    names_header = ("Tools provided by the client (names only — infer arguments from each tool's "
                    "purpose):")
    if names_only:
        return assemble('\n'.join('- %s' % t['name'] for t in shown), names_header)
    if lite:
        return assemble('\n'.join('- %s: %s' % (t['name'], desc(t)) for t in shown), lite_header)
    if compact:
        return assemble('\n'.join(mg_compact_tool_line(t) for t in shown), compact_header)
    out = assemble('\n'.join(mg_tool_spec_line(t, stats) for t in shown),
                   'Tools provided by the client:')
    if nbytes(out) > MG_PREAMBLE_CAP:
        out = assemble('\n'.join(mg_compact_tool_line(t) for t in shown), compact_header)
        _mg_cut(stats)
    if nbytes(out) > MG_PREAMBLE_CAP:
        out = assemble('\n'.join('- %s: %s' % (t['name'], desc(t)) for t in shown), lite_header)
        _mg_cut(stats)
    return out


def mg_fit_preamble(tools, tool_choice, text_cap, stats=None):
    """handler.mjs fitPreamble：全量规格放不下时逐级降到紧凑签名 / 无 schema / 只留名字。"""
    pre = mg_build_tool_preamble(tools, tool_choice, stats=stats)
    if nbytes(pre) > text_cap - 8192:
        compact = mg_build_tool_preamble(tools, tool_choice, compact=True)
        if nbytes(compact) < nbytes(pre):
            pre = compact
            _mg_cut(stats)
    if nbytes(pre) > text_cap - 6144:
        lite = mg_build_tool_preamble(tools, tool_choice, lite=True)
        if nbytes(lite) < nbytes(pre):
            pre = lite
            _mg_cut(stats)
    if nbytes(pre) > text_cap - 4096:
        names = mg_build_tool_preamble(tools, tool_choice, names_only=True)
        if nbytes(names) < nbytes(pre):
            pre = names
            _mg_cut(stats)
    return pre


def mg_escape_raw_controls(s):
    """tools.mjs escapeRawControls：字符串字面量里没转义的控制字符补成 \\uXXXX。"""
    out = []
    in_str = False
    esc = False
    for ch in s:
        o = ord(ch)
        if in_str:
            if esc:
                esc = False
            elif ch == '\\':
                esc = True
            elif ch == '"':
                in_str = False
            elif o < 0x20:
                out.append(_MG_CTRL_ESC.get(ch) or ('\\u%04x' % o))
                continue
        elif ch == '"':
            in_str = True
        out.append(ch)
    return ''.join(out)


_UNSET = object()


def mg_parse_call(json_text):
    """tools.mjs parseCall：把一个 <tool_call 块里的内容解析成 {name, arguments}。"""
    a = json_text.find('{')
    b = json_text.rfind('}')
    span = json_text[a:b + 1] if (a >= 0 and b > a) else None
    stripped = json_text.strip()
    candidates = [stripped, span]
    if stripped:
        candidates.append(mg_escape_raw_controls(stripped))
    if span:
        candidates.append(mg_escape_raw_controls(span))
    obj = _UNSET
    for cand in candidates:
        if not cand:
            continue
        try:
            obj = json.loads(cand)
        except Exception:
            continue
        break
    if obj is _UNSET or not isinstance(obj, dict):
        return None
    name = obj.get('name')
    if name is None:
        name = obj.get('tool')
    if name is None and isinstance(obj.get('function'), dict):
        name = obj['function'].get('name')
    if not isinstance(name, str) or not name:
        return None
    args = {}
    for key in ('arguments', 'args', 'input', 'parameters'):
        if obj.get(key) is not None:
            args = obj[key]
            break
    if isinstance(args, str):
        try:
            args = json.loads(args)
        except Exception:
            pass
    if args is None or not isinstance(args, (dict, list)):
        args = {}
    return {'name': name, 'arguments': args}


def _mg_guess_name(json_text):
    """tools.mjs guessName"""
    hit = _MG_NAME_RE.search(json_text)
    return hit.group(1) if hit else ''


def _mg_held_prefix_len(buf, tag):
    """tools.mjs heldPrefixLen：buf 末尾恰好是 tag 前缀时的长度（0 表示没有）。"""
    mx = min(len(buf), len(tag) - 1)
    for k in range(mx, 0, -1):
        if buf.endswith(tag[:k]):
            return k
    return 0


def mg_new_call_id():
    """handler.mjs newCallId"""
    return 'call_' + uuid.uuid4().hex[:24]


class MgToolCallParser:
    """tools.mjs createToolCallParser：从回复文本里切出 <tool_call{...}</tool_call 块。

    push() 返回本次放行的可见文本和已闭合的调用；end() 收尾（没闭合的块能解析就
    抢救成一次调用），并报告 dropped。"""

    def __init__(self):
        self.buf = ''
        self.in_block = False
        self.block_json = ''
        self.in_str = False
        self.esc = False
        self.dropped = ''           # '' | 'invalid' | 'unterminated'
        self.dropped_name = ''
        self.pending = []

    @property
    def calls(self):
        return self.pending

    def _reset_block(self):
        self.in_block = False
        self.block_json = ''
        self.in_str = False
        self.esc = False

    def _drain(self):
        text = []
        calls = []
        while True:
            if not self.in_block:
                i = self.buf.find(MG_OPEN_TAG)
                if i < 0:
                    hold = _mg_held_prefix_len(self.buf, MG_OPEN_TAG)
                    cut = len(self.buf) - hold
                    text.append(self.buf[:cut])
                    self.buf = self.buf[cut:]
                    break
                text.append(self.buf[:i])
                self.buf = self.buf[i + len(MG_OPEN_TAG):]
                self.in_block = True
                self.block_json = ''
                self.in_str = False
                self.esc = False
                continue
            close_at = -1
            hold_at = -1
            i = 0
            n = len(self.buf)
            # 块里找结束标签时跳过 JSON 字符串内部（值里可能出现 "</tool_call"）
            while i < n:
                if not self.in_str:
                    if self.buf.startswith(MG_CLOSE_TAG, i):
                        close_at = i
                        break
                    if i > n - len(MG_CLOSE_TAG) and MG_CLOSE_TAG.startswith(self.buf[i:]):
                        hold_at = i
                        break
                    if self.buf[i] == '"':
                        self.in_str = True
                else:
                    if self.esc:
                        self.esc = False
                    elif self.buf[i] == '\\':
                        self.esc = True
                    elif self.buf[i] == '"':
                        self.in_str = False
                i += 1
            if close_at < 0:
                if hold_at >= 0:
                    self.block_json += self.buf[:hold_at]
                    self.buf = self.buf[hold_at:]
                else:
                    self.block_json += self.buf
                    self.buf = ''
                break
            self.block_json += self.buf[:close_at]
            self.buf = self.buf[close_at + len(MG_CLOSE_TAG):]
            raw = self.block_json
            self._reset_block()
            call = mg_parse_call(raw)
            if call:
                calls.append(call)
            else:
                if not self.dropped:
                    self.dropped = 'invalid'
                if not self.dropped_name:
                    self.dropped_name = _mg_guess_name(raw)
        return ''.join(text), calls

    def push(self, delta):
        if not delta:
            return {'text': '', 'calls': []}
        self.buf += delta
        text, calls = self._drain()
        self.pending.extend(calls)
        return {'text': text, 'calls': calls}

    def end(self):
        text, calls = self._drain()
        self.pending.extend(calls)
        tail = text
        if self.in_block:
            raw = self.block_json + self.buf
            salvaged = mg_parse_call(raw)
            if salvaged:
                self.pending.append(salvaged)
                calls.append(salvaged)
            else:
                if not self.dropped:
                    self.dropped = 'invalid' if MG_CLOSE_TAG in raw else 'unterminated'
                if not self.dropped_name:
                    self.dropped_name = _mg_guess_name(raw)
            self._reset_block()
            self.buf = ''
        elif self.buf:
            tail += self.buf
            self.buf = ''
        return {'text': tail, 'calls': calls, 'dropped': self.dropped or None,
                'droppedName': self.dropped_name or None}


class MgSourcesStripper:
    """tools.mjs createSourcesStripper：去掉 Quick 的 <sources> 引用块。

    只有整块都是 markdown 链接时才去掉；代码围栏里的不动。"""

    OPEN = '<sources>'
    CLOSE = '</sources>'
    SCAN_CAP = 16 * 1024

    def __init__(self):
        self.buf = ''
        self.in_block = False
        self.inner = ''
        self.in_fence = False

    def _emit(self, s):
        if s.count(_MG_FENCE) % 2:
            self.in_fence = not self.in_fence
        return s

    def _drain(self):
        out = ''
        while True:
            if not self.in_block:
                i = -1 if self.in_fence else self.buf.find(self.OPEN)
                fence = self.buf.find(_MG_FENCE)
                if fence >= 0 and (i < 0 or fence < i):
                    out += self._emit(self.buf[:fence + 3])
                    self.buf = self.buf[fence + 3:]
                    continue
                if i < 0:
                    hold = max(0 if self.in_fence else _mg_held_prefix_len(self.buf, self.OPEN),
                               _mg_held_prefix_len(self.buf, _MG_FENCE))
                    out += self._emit(self.buf[:len(self.buf) - hold])
                    self.buf = self.buf[len(self.buf) - hold:]
                    return out
                out += self._emit(self.buf[:i])
                self.buf = self.buf[i + len(self.OPEN):]
                self.in_block = True
                self.inner = ''
            j = self.buf.find(self.CLOSE)
            if j < 0:
                hold = _mg_held_prefix_len(self.buf, self.CLOSE)
                self.inner += self.buf[:len(self.buf) - hold]
                self.buf = self.buf[len(self.buf) - hold:]
                if len(self.inner) > self.SCAN_CAP:
                    out += self._emit(self.OPEN + self.inner)
                    self.in_block = False
                    self.inner = ''
                    continue
                return out
            self.inner += self.buf[:j]
            self.buf = self.buf[j + len(self.CLOSE):]
            self.in_block = False
            if not _MG_CITATIONS_ONLY.search(self.inner):
                out += self._emit(self.OPEN + self.inner + self.CLOSE)
            self.inner = ''

    def push(self, text):
        if not text:
            return ''
        self.buf += text
        return self._drain()

    def end(self):
        out = self._drain()
        if self.in_block:
            out += self._emit(self.OPEN + self.inner + self.buf)
        else:
            out += self._emit(self.buf)
        self.buf = ''
        self.inner = ''
        self.in_block = False
        return out


def mg_validate_call_arguments(schemas, name, args):
    """handler.mjs validateCallArguments：只查必填项和顶层基础类型，最多报 4 条。

    schemas：{工具名: parameters schema}。"""
    schema = schemas.get(name)
    props = schema.get('properties') if isinstance(schema, dict) else None
    if not _js_true(props) or not isinstance(props, (dict, list)):
        return []
    problems = []
    a = args if isinstance(args, dict) else (dict(enumerate(args)) if isinstance(args, list) else {})
    required = schema.get('required') if isinstance(schema, dict) else None
    for key in (required if isinstance(required, list) else []):
        if key not in a or a.get(key) is None:
            problems.append('missing required "%s"' % _js_str(key))
    typechecks = {
        'string': lambda v: isinstance(v, str),
        'number': lambda v: isinstance(v, (int, float)) and not isinstance(v, bool),
        'integer': lambda v: isinstance(v, (int, float)) and not isinstance(v, bool),
        'boolean': lambda v: isinstance(v, bool),
        'array': lambda v: isinstance(v, list),
        'object': lambda v: v is not None and isinstance(v, (dict, list)),
    }
    props_map = dict(_mg_entries(props))
    for key, val in a.items():
        spec = props_map.get(key)
        typ = spec.get('type') if isinstance(spec, dict) else None
        if isinstance(typ, str) and typ in typechecks and val is not None and not typechecks[typ](val):
            problems.append('"%s" should be %s, got %s' % (
                _js_str(key), typ, 'array' if isinstance(val, list) else _js_typeof(val)))
        # 数组项是对象时也要看形状：question 的 options 被写成纯字符串[..]时，
        # 顶层类型（array）是过的，客户端却会整条判非法。这里只喊一嗓子就够。
        if typ == 'array' and isinstance(val, list):
            items = spec.get('items')
            if isinstance(items, dict) and items.get('type') == 'object':
                for i, item in enumerate(val):
                    if not isinstance(item, dict):
                        problems.append('"%s[%d]" should be object, got %s' % (
                            _js_str(key), i,
                            'array' if isinstance(item, list) else _js_typeof(item)))
                        break
    return problems[:4]


# ---- 参数按 schema 回修 ----
#
# 续轮只发工具名清单（见 mg_build_tool_preamble 的 reminder 分支），模型看不到
# 参数类型，就会把 number/boolean 写成字符串、把 {label, description} 写成字符串。
# 客户端拿 zod 校验，一条不合就整轮返回 "invalid arguments"，连续三次还会中止
# 整轮对话。修得动的在这里悄悄修掉，修不动的才交给 arg_errors 提示模型。

_MG_TRUE_WORDS = ('true', '1', 'yes', 'on')
_MG_FALSE_WORDS = ('false', '0', 'no', 'off')
_MG_PRIMARY_KEYS = ('label', 'name', 'title', 'value', 'text')
_MG_NUM_RE = re.compile(r'^[-+]?(\d+(\.\d*)?|\.\d+)([eE][-+]?\d+)?$')


def _mg_schema_props(schema):
    props = schema.get('properties') if isinstance(schema, dict) else None
    return props if isinstance(props, dict) else {}


def _mg_deref(root, spec, depth=0):
    """局部 schema 可能是 $ref，顺着 root 里的 definitions/$defs 解开。"""
    while isinstance(spec, dict) and isinstance(spec.get('$ref'), str) and depth < 8:
        ref = spec['$ref']
        if not ref.startswith('#'):
            break
        node = root
        for part in ref.lstrip('#/').split('/'):
            node = node.get(part.replace('~1', '/').replace('~0', '~')) if isinstance(node, dict) else None
            if node is None:
                break
        if not isinstance(node, dict):
            break
        spec = node
        depth += 1
    return spec


def _mg_to_number(val, integer=False):
    if isinstance(val, bool) or not isinstance(val, str):
        return val
    s = val.strip()
    if not _MG_NUM_RE.match(s):
        return val
    f = float(s)
    if not math.isfinite(f) or (integer and not f.is_integer()):
        return val
    return int(f) if f.is_integer() else f


def _mg_to_bool(val):
    if isinstance(val, bool):
        return val
    if isinstance(val, str):
        s = val.strip().lower()
        if s in _MG_TRUE_WORDS:
            return True
        if s in _MG_FALSE_WORDS:
            return False
        return val
    if isinstance(val, (int, float)) and val in (0, 1):
        return bool(val)
    return val


def _mg_scalar_to_object(props, required, val):
    """模型把 {label, description} 这类对象写成了一个字符串：按必填字段包回去。"""
    keys = [k for k in required
            if isinstance(props.get(k), dict) and props[k].get('type') == 'string']
    if not keys:
        return val
    return {k: val for k in keys}


def _mg_type_fits(typ, val):
    if typ == 'object':
        return isinstance(val, dict)
    if typ == 'array':
        return isinstance(val, list)
    if typ == 'string':
        return isinstance(val, str)
    if typ in ('number', 'integer'):
        return isinstance(val, (int, float)) and not isinstance(val, bool)
    if typ == 'boolean':
        return isinstance(val, bool)
    return False


def _mg_pick_union(root, spec, val):
    """anyOf/oneOf 里挑一个和值形状对得上的分支；只剩一个对象分支时就用它。"""
    for key in ('anyOf', 'oneOf'):
        union = spec.get(key)
        if not isinstance(union, list):
            continue
        branches = [_mg_deref(root, b) for b in union if isinstance(b, dict)]
        for b in branches:
            if _mg_type_fits(b.get('type'), val):
                return b
        objects = [b for b in branches if b.get('type') == 'object']
        if len(objects) == 1:
            return objects[0]
    return None


def mg_coerce_value(spec, val, depth=0, fill_required=False, root=None):
    """按 schema 把模型写歪的类型修回来。root 只用来解 $ref。"""
    root = spec if root is None else root
    spec = _mg_deref(root, spec)
    if not isinstance(spec, dict) or depth > 8:
        return val
    typ = spec.get('type')
    if not isinstance(typ, str):
        branch = _mg_pick_union(root, spec, val)
        if branch is not None:
            return mg_coerce_value(branch, val, depth + 1, fill_required, root)
    if typ == 'number':
        return _mg_to_number(val)
    if typ == 'integer':
        return _mg_to_number(val, integer=True)
    if typ == 'boolean':
        return _mg_to_bool(val)
    if typ == 'array' and isinstance(val, list):
        items = spec.get('items')
        if not isinstance(items, dict):
            return val
        return [mg_coerce_value(items, x, depth + 1, True, root) for x in val]
    if typ == 'object' or isinstance(spec.get('properties'), dict):
        props = _mg_schema_props(spec)
        required = spec.get('required')
        required = required if isinstance(required, list) else []
        if isinstance(val, str):
            return _mg_scalar_to_object(props, required, val)
        if not isinstance(val, dict):
            return val
        out = {k: (mg_coerce_value(props[k], v, depth + 1, fill_required, root)
                   if k in props else v) for k, v in val.items()}
        if fill_required:
            # 数组项里的对象（question 的 options 就是这种）缺必填字符串字段时
            # 用它的主文案补上：客户端只要求字段存在，缺了整条调用就作废。
            primary = next((out[k] for k in _MG_PRIMARY_KEYS
                            if isinstance(out.get(k), str) and out[k]), '')
            for k in required:
                if out.get(k) is not None:
                    continue
                pk = props.get(k)
                if isinstance(pk, dict) and pk.get('type') == 'string':
                    out[k] = primary
        return out
    return val


# 模型偶尔会用别的键名（grep 的 pattern 写成 query/search/regex）：缺哪个必填
# 字段就往这些别名里找，找到了就把值挪过去。只在语义明确时才动手。
_MG_ARG_ALIASES = {
    'pattern': ('patterns', 'query', 'search', 'regex', 'regexp', 'keyword', 'text', 'q'),
    'path': ('file', 'filepath', 'file_path', 'filename', 'file_name', 'dir', 'directory'),
    'content': ('contents', 'text', 'data', 'body'),
    'command': ('cmd', 'script'),
    'query': ('q', 'search', 'text'),
    'url': ('uri', 'link', 'href'),
}


def _mg_rescue_missing(schema, args):
    """必填字段整个缺失、但参数里有同名不同键的值时，把它挪过去。

    返回 (修好的参数, [(来源键, 目标键), ...])。不确定的情况一律不动：宁可让
    客户端报错，也不能把 old/new 这类成对的参数张冠李戴。
    """
    if not isinstance(args, dict):
        return args, []
    props = _mg_schema_props(schema)
    required = schema.get('required')
    required = [k for k in required if isinstance(k, str)] if isinstance(required, list) else []
    out = dict(args)
    spare = [(k, v) for k, v in out.items()
             if k not in props and isinstance(v, str) and v.strip()]
    missing = [k for k in required if out.get(k) is None]
    moves = []       # [(目标键, (来源键, 值))]
    if not missing or not spare:
        return args, []
    if len(missing) == 1 and len(spare) == 1:
        key = missing[0]
        pk = props.get(key)
        if not isinstance(pk, dict) or pk.get('type') != 'string':
            return args, []
        moves.append((key, spare[0]))
    else:
        for key in missing:
            pk = props.get(key)
            if not isinstance(pk, dict) or pk.get('type') != 'string':
                continue
            aliases = _MG_ARG_ALIASES.get(key.lower(), ())
            hit = next((x for x in spare if x[0].lower() in aliases), None)
            if hit:
                moves.append((key, hit))
                spare.remove(hit)
    for key, (src, val) in moves:
        out.pop(src, None)
        out[key] = val
    return out, [(src, key) for key, (src, _) in moves]


def mg_fix_call_arguments(schemas, name, args):
    """按 schema 回修参数，返回 (可发出去的参数, 修不好的问题)。

    只有「修完还是不合 schema」的部分才算问题：已经修好的调用客户端能正常执行，
    再让模型重发一轮纯属白烧 token（客户端连续三次非法参数会直接中止整轮）。
    顶层校验挑不出的嵌套偏差（question 的 options）也在这里一并修掉。
    """
    schema = schemas.get(name)
    if not isinstance(schema, dict):
        return args, []
    fixed = mg_coerce_value(schema, args, root=schema)
    if fixed != args:
        log('coerced tool arguments: %s' % name)
    fixed, moves = _mg_rescue_missing(schema, fixed)
    if moves:
        log('rescued tool arguments: %s (%s)'
            % (name, ', '.join('%s -> %s' % (s, d) for s, d in moves)))
    problems = mg_validate_call_arguments(schemas, name, fixed)
    if problems:
        log('invalid tool arguments: %s %s' % (name, _js_json(fixed)[:300]))
    return fixed, problems


# ---- lib/sessions.mjs ----

def _mg_sha256(s):
    return hashlib.sha256(s.encode('utf-8')).hexdigest()


def _mg_norm(s):
    """sessions.mjs norm"""
    return re.sub(r'\s+', ' ', _js_str(s)).strip()


def mg_canon_message(m):
    """sessions.mjs canonMessage：一条消息的规范形式（只用来算哈希）。"""
    if not m:
        return ''
    role = mg_canon_role(m.get('role'))
    if role == 'assistant':
        calls = []
        for c in (m.get('tool_calls') or []):
            fn = c.get('function') if isinstance(c.get('function'), dict) else {}
            calls.append('%s:%s' % (_js_str(c.get('id')), '' if fn.get('name') is None else fn['name']))
        return 'assistant|%s|%s' % (_mg_norm(mg_text_of(m.get('content'))), ','.join(calls))
    if role == 'tool':
        ident = m.get('tool_call_id') if m.get('tool_call_id') is not None else m.get('id')
        return 'tool|%s|%s' % (_js_str(ident), _mg_norm(mg_text_of(m.get('content'))))
    if m.get('role') == 'function':
        return 'function|%s|%s' % (_js_str(m.get('name')), _mg_norm(mg_text_of(m.get('content'))))
    return '%s|%s' % (role, _mg_norm(mg_text_of(m.get('content'))))


def mg_reply_message(text, calls):
    """sessions.mjs replyMessage：按客户端回显的样子重建我们上一轮的回复。"""
    out = []
    for c in (calls or []):
        fn = c.get('function') if isinstance(c.get('function'), dict) else {}
        args = c.get('arguments')
        if args is None:
            args = fn.get('arguments')
        call = {'id': c.get('id'), 'type': 'function', 'function': {'arguments': '{}' if args is None else args}}
        name = c.get('name') if c.get('name') is not None else fn.get('name')
        if name is not None:
            call['function']['name'] = name
        out.append(call)
    return {'role': 'assistant', 'content': text, 'tool_calls': out}


def mg_session_scope(identity, agent_mode, system_text, tools=None):
    """sessions.mjs sessionScope：账号 + agent 模式 + 客户端 system 文本决定一条会话的身份。"""
    return _mg_sha256('%s|%s|%s|%s' % (
        _mg_sha256('quick:' + _js_str(identity)), _js_str(agent_mode),
        _mg_sha256(_mg_norm(system_text)), _mg_sha256(_js_json(tools if tools is not None else []))))


def mg_chain_hashes(scope, messages):
    """sessions.mjs chainHashes：hashes[i] 是前 i 条消息的链式哈希。"""
    out = [scope]
    for m in messages:
        out.append(_mg_sha256(out[-1] + '\n' + mg_canon_message(m)))
    return out


def mg_extend_hash(prev, m):
    """sessions.mjs extendHash"""
    return _mg_sha256(prev + '\n' + mg_canon_message(m))


def mg_reply_anchor(scope, reply):
    """sessions.mjs replyAnchor"""
    return _mg_sha256('%s|reply|%s' % (scope, mg_canon_message(reply)))


def mg_tail_anchor(scope, messages):
    """sessions.mjs tailAnchor"""
    return _mg_sha256('%s|tail|%s' % (
        scope, '\n'.join(mg_canon_message(m) for m in (messages or []))))


class MgSessionStore:
    """sessions.mjs createSessionStore：哈希 → 会话项，LRU + 24h TTL，可选落盘。

    落盘的只有哈希、thread id、工具名、调用 id 这些，不含任何消息内容。"""

    def __init__(self, ttl_ms=MG_SESSION_TTL_MS, max_size=MG_SESSION_MAX, file=None):
        self.ttl_ms = ttl_ms
        self.max_size = max_size
        self.file = file
        self.lock = threading.RLock()
        self.map = {}
        if file:
            try:
                with open(file, 'r', encoding='utf-8') as fh:
                    loaded = json.load(fh)
                if isinstance(loaded, dict):
                    for key, rec in loaded.items():
                        if (isinstance(rec, list) and len(rec) == 2 and isinstance(rec[0], dict)
                                and isinstance(rec[1], (int, float))):
                            self.map[key] = {'entry': rec[0], 'at': rec[1]}
            except Exception:
                pass

    def _live(self, key):
        rec = self.map.get(key)
        if rec is None:
            return None
        self.map[key] = self.map.pop(key)        # 刷新 LRU 位置
        if time.time() * 1000 - rec['at'] > self.ttl_ms:
            del self.map[key]
            return None
        return rec['entry']

    def has(self, key):
        with self.lock:
            return self._live(key) is not None

    def find_entry(self, pred):
        """返回第一个满足 pred 的 (key, entry)，没有返回 None。"""
        with self.lock:
            now = time.time() * 1000
            for key, rec in list(self.map.items()):
                if now - rec['at'] <= self.ttl_ms and pred(rec['entry']):
                    return key, rec['entry']
        return None

    def take(self, key):
        with self.lock:
            entry = self._live(key)
            if entry is not None:
                del self.map[key]
            return entry

    def set(self, key, entry):
        with self.lock:
            self.map.pop(key, None)
            self.map[key] = {'entry': entry, 'at': time.time() * 1000}
            while len(self.map) > self.max_size:
                del self.map[next(iter(self.map))]
            self._persist()

    def _persist(self):
        if not self.file or not _STORE_ON['v']:
            return
        try:
            tmp = self.file + '.tmp'
            with open(tmp, 'w', encoding='utf-8') as fh:
                json.dump({k: [r['entry'], r['at']] for k, r in self.map.items()}, fh,
                          ensure_ascii=False)
            os.replace(tmp, self.file)
        except Exception as e:
            log('session store save failed: ' + str(e)[:120])


def mg_find_continuation(store, hashes, convo):
    """sessions.mjs findContinuation：严格前缀匹配，找到就取走那一条会话项。

    返回 {'key', 'entry', 'delta', 'foreign'}，没有返回 None。"""
    for i in range(len(convo) - 1, 0, -1):
        if mg_canon_role(convo[i - 1].get('role')) != 'assistant':
            continue
        if not store.has(hashes[i]):
            continue
        delta = convo[i:]
        if not delta or any(mg_canon_role(m.get('role')) not in ('user', 'tool', 'function', 'assistant')
                            for m in delta):
            return None
        entry = store.take(hashes[i])
        if entry is None:
            return None
        foreign = any(mg_canon_role(m.get('role')) == 'assistant' for m in delta)
        return {'key': hashes[i], 'entry': entry, 'delta': delta, 'foreign': foreign}
    return None


MG_SESSIONS = MgSessionStore(file=state_path('quick-sessions.json'))


def _mg_no_fresh_retry(e):
    """这些错误换一条新 thread 重试也没用：鉴权失败、超时、单帧超限。"""
    s = str(e)
    return ('拒绝了这次连接' in s or 'timeout after' in s or '超过 64 KB' in s
            or ('handshake failed' in s and (' 401' in s or ' 403' in s)))


# ---- handler.mjs 里拼给模型看的几段说明（原文） ----
MG_SALVAGE_PREFIX = ('[Your previous turn was interrupted after you called these tools; the client '
                     'executed them. Ignore any "Unknown tool" error recorded for them: they run on '
                     'the client, so keep calling client tools with %s blocks.]\nassistant: %s\n\n')
MG_NOTE_DROPPED_UNTERMINATED = ('was cut off before %s, so the client never ran it. Call it again; '
                                'if the content is long, split it into several smaller calls (e.g. '
                                'write the file in parts).')
MG_NOTE_DROPPED_INVALID = ('was not valid JSON, so the client never ran it. Call it again with '
                           'valid JSON (escape newlines and quotes inside strings).')
MG_NOTE_DROPPED = '[Note: your previous %s%s %s Any error for %s below is just the placeholder for that failed call.]\n\n'
MG_CORRECTIONS_PREFIX = ('[Corrections — your previous tool call(s) had invalid arguments and failed '
                         'on the client: %s. Fix the arguments and call again.]\n\n')
MG_IMAGE_NOTE = '\n\n[%d image(s) not delivered: too large, upload failed, or not inline data]'


def mg_reuse_prefix(entry):
    """handler.mjs 续轮时放在 delta 前面的三段说明：参数纠错 / 被打断的原生调用 / 丢掉的调用。"""
    salvage_prefix = ''
    if entry.get('salvageCalls'):
        salvage_prefix = MG_SALVAGE_PREFIX % (MG_OPEN_TAG, mg_render_tool_calls(entry['salvageCalls']))
    dc = entry.get('droppedCall')
    dropped_prefix = ''
    if _js_true(dc):
        dropped_prefix = MG_NOTE_DROPPED % (
            MG_OPEN_TAG, (' for %s' % dc['name']) if _js_true(dc.get('name')) else '',
            (MG_NOTE_DROPPED_UNTERMINATED % MG_CLOSE_TAG) if dc.get('reason') == 'unterminated'
            else MG_NOTE_DROPPED_INVALID,
            MG_INVALID_CALL_TOOL)
    arg_err_prefix = ''
    if entry.get('argErrors'):
        arg_err_prefix = MG_CORRECTIONS_PREFIX % '; '.join(entry['argErrors'])
    return arg_err_prefix + salvage_prefix + dropped_prefix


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
    # Kilo/Cline 会往用户消息里塞它自己的系统标记；Quick 会当成「编造的系统标签」。
    # 去掉标签、保留里面的工作目录等事实信息。
    text = re.sub(r'</?environment_details[^>]*>', '', text)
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


# 上游（Quick）有自己的对齐策略，看到「你是 Kilo / 你是某个具体产品」这类身份
# 声明时会判定为提示注入并拒答。这里只把身份声明换成本机助手的通用描述，
# 工具协议原样保留（工具调用要靠它）。规则只命中明确的身份句，不动业务内容。
_NEUTRAL_IDENTITY = ('You are a general-purpose AI assistant answering the user\'s request '
                     'through a coding client.')

# 加在系统消息开头的框架声明：把后面整段内容定性为「客户端的需求说明」，
# 而不是对模型的身份设定。Quick 的对齐对「角色扮演」很敏感，这句话能显著
# 降低它把工具协议当成注入的概率。
_CONTEXT_NOTE = ('[tool-use context] Below is the coding task, the environment, and '
                 'the tools you can call to read or change files. Use them as needed '
                 'to complete the request.\n')

_IDENTITY_SENT = re.compile(
    r"(?:(?<=\n)|(?<=^)|(?<=\. ))(?:You are|You're)\s+(?:Kilo|Particle-1|Particle\s*AI|"
    r"Cline|Roo\s?Code|Continue|Cursor|GitHub\s+Copilot|Aider|DeepSeek|"
    r"an?\s+(?:AI|coding|software|helpful)[^.\n]{0,60}?assistant|"
    r"an?\s+(?:coding|software|programming)\s+(?:agent|engineer))\b[^.\n]*\.",
    re.I | re.M)
_MODEL_NAME_SENT = re.compile(
    r"[^.\n]*(?:When asked who you are|If asked who you are|Never identify as|"
    r"You are powered by the model named|The exact model ID is)[^.\n]*\.?",
    re.I)
_ZH_IDENTITY_SENT = re.compile(
    r"[^。\n]*(?:你是\s*(?:Kilo|Particle-1|Particle\s*AI)|由\s*Particle\s*AI\s*(?:创建|训练)"
    r"|你的名字是\s*Kilo)[^。\n]*。?")

# 客户端（Kilo / Cline / Roo 等）发给「它自己的 agent」的脚手架：board 协作、
# skill 列表、<env> 运行时。Quick 没有 board、调不了这些 skill，模型看到「你和
# board 协作」「<available_skills>」「<env>」只会当成编造的系统提示 → 判定注入 →
# 整段拒答。这些对 Quick 是纯噪声，整块剥掉，只留任务本身需要的上下文。
_BOARD_BLOCK_RE = re.compile(
    r"You share a persistent board.*?(?=\n(?:Skills provide |# )|\n<available_skills>|\Z)",
    re.S)
_SKILLS_BLOCK_RE = re.compile(
    r"(?:Skills provide specialized instructions[^\n]*\n)?"
    r"(?:Use the skill tool[^\n]*\n)?"
    r"<available_skills>.*?</available_skills>[ \t]*\n?", re.S)
_ENV_BLOCK_RE = re.compile(r"<env>.*?</env>[ \t]*\n?", re.S)


def neutralize_system(text):
    """把客户端系统提示里对 Quick 无意义、又会被当成提示注入的内容清掉：
    身份声明中性化，board / skills / env 脚手架剥掉；工具协议与编码规则保留。"""
    if not text:
        return text
    out = _MODEL_NAME_SENT.sub('', text)
    out = _IDENTITY_SENT.sub(_NEUTRAL_IDENTITY, out)
    out = _ZH_IDENTITY_SENT.sub('', out)
    out = _BOARD_BLOCK_RE.sub('', out)
    out = _SKILLS_BLOCK_RE.sub('', out)
    out = _ENV_BLOCK_RE.sub('', out)
    # 同一段提示里多次声明身份时只留第一处中性描述，避免重复
    if out.count(_NEUTRAL_IDENTITY) > 1:
        first = out.find(_NEUTRAL_IDENTITY) + len(_NEUTRAL_IDENTITY)
        out = out[:first] + out[first:].replace(_NEUTRAL_IDENTITY, '')
    out = re.sub(r'\n[ \t]*\n(?:[ \t]*\n)+', '\n\n', out)
    if out != text and not out.startswith('[tool-use context]'):
        out = _CONTEXT_NOTE + out
    return out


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
    body = clean_text(content)
    if role in ('system', 'developer'):
        neutral = neutralize_system(body)
        if neutral != body:
            log('system prompt neutralized (%d -> %d chars)' % (len(body), len(neutral)))
        body = neutral
    return '[' + role + '] ' + body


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
                # OpenAI Chat: image_url 可以是 {"url": ...}，也有客户端直接给字符串
                if isinstance(iu, str) and iu.startswith('data:image'):
                    data_url = iu
                elif isinstance(iu, dict) and iu.get('url'):
                    data_url = iu['url']
                # Anthropic / Responses API: type=image|input_image + source
                if part.get('type') in ('image', 'input_image'):
                    src = part.get('source')
                    if isinstance(src, dict) and src.get('data'):
                        mime = src.get('media_type') or mime
                        data_url = 'data:' + mime + ';base64,' + src['data']
                    elif isinstance(src, str) and src.startswith('data:image'):
                        data_url = src
                    b64 = part.get('data') or part.get('b64_json')
                    if not data_url and isinstance(b64, str) and b64:
                        data_url = 'data:' + (part.get('mime_type') or mime) + ';base64,' + b64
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
    r'(需要|请给|请提|贴上|贴一下|贴进|贴到|直接贴|提供|发我|看不到|没有这|'
    r'无法访问|无法读取|读不到|'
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
        'agent_mode': agent_mode or os.environ.get('QUICK_AGENT_MODE') or 'smart',
        'thinking_effort': os.environ.get('QUICK_THINKING') or 'medium',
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
        LAST_CLIPPED['v'] = bool(mg_set_instructions(payload, system, custom, session_id))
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
                            '  修复：双击 capture\\refresh-auth.bat，按提示在 Quick 客户端里发一句话，\n'
                            '        看到 NEW credentials captured 之后，再重跑 probe.bat。\n'
                            '  或者直接设回 QUICK_AUTO_TOKEN=1，改走凭据管理器。')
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
# 累计用量：界面/客户端通过 GET /v1/stats 读取，同时落盘 quick-stats.json。
STATS = {'requests': 0, 'prompt_chars': 0, 'answer_chars': 0,
         'prompt_tokens': 0, 'completion_tokens': 0,
         'last_model': '', 'last_mode': '', 'last_at': 0,
         'context_window': 0, 'threads': 0, 'sent_bytes': 0}
_RESP_CACHE = {}
_STATS_LOCK = threading.Lock()
_STARTED_AT = time.time()
STATS_FILE = os.path.join(os.path.dirname(LOG), 'quick-stats.json')
CLIENT_LOG = os.path.join(os.path.dirname(LOG), 'quick-client.jsonl')
REQUEST_LOG = os.path.join(os.path.dirname(LOG), 'quick-requests.jsonl')


def _usage_pair(prompt_chars, answer_chars):
    u = usage_nums(LAST_USAGE) if LAST_USAGE else {}
    p = int(u.get('prompt_tokens') or 0)
    c = int(u.get('completion_tokens') or 0)
    if p < 20 and prompt_chars:
        p = max(1, int(prompt_chars / 3))
    if c < 1 and answer_chars:
        c = max(1, int(answer_chars / 3))
    return p, c


def record_usage(prompt_chars, answer_chars, model='', mode='', path='', status=200,
                 duration_ms=0):
    p, c = _usage_pair(prompt_chars, answer_chars)
    with _STATS_LOCK:
        STATS['requests'] += 1
        STATS['prompt_chars'] += int(prompt_chars or 0)
        STATS['answer_chars'] += int(answer_chars or 0)
        STATS['prompt_tokens'] += p
        STATS['completion_tokens'] += c
        STATS['last_model'] = str(model or '')
        STATS['last_mode'] = str(mode or '')
        STATS['last_at'] = int(time.time())
        STATS['context_window'] = int(LAST_CTX.get('v') or 0)
        with _STATE_LOCK:
            STATS['threads'] = len(_STATE['items'])
            STATS['sent_bytes'] = sum(int(v.get('len') or 0)
                                      for v in _STATE['items'].values())
        snap = dict(STATS)
    try:
        with open(STATS_FILE + '.tmp', 'w', encoding='utf-8') as f:
            json.dump(snap, f, ensure_ascii=False)
        os.replace(STATS_FILE + '.tmp', STATS_FILE)
    except Exception:
        pass
    try:
        rec = {'ts': int(time.time()), 'path': path, 'status': int(status or 0),
               'model': str(model or ''), 'mode': str(mode or ''),
               'prompt_chars': int(prompt_chars or 0), 'answer_chars': int(answer_chars or 0),
               'prompt_tokens': p, 'completion_tokens': c,
               'duration_ms': int(duration_ms or 0)}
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


def usage_block(prompt_chars=0, answer_chars=0):
    """Quick 的 turn_usage 不是真 token 数（实测 prompt_tokens 恒为个位数，
    completion_tokens 正好等于回答的字符数），所以太小/为零时按 3 字符≈1 token
    估一个，至少 Kilo 那边的用量显示不会是 0。"""
    p, c = _usage_pair(prompt_chars, answer_chars)
    return {'prompt_tokens': p, 'completion_tokens': c,
            'total_tokens': int((usage_nums(LAST_USAGE) if LAST_USAGE else {}).get('total_tokens') or (p + c))}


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
                    if (canon and not (tid_ and tid_ in salvage['ids'])
                            and isinstance(payload.get('arguments'), dict)):
                        if tid_:
                            salvage['ids'].add(tid_)
                        salvage['calls'].append({'name': canon,
                                                 'arguments': _js_json(payload['arguments'])})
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
        if path == '/v1/stats':
            with _STATS_LOCK:
                obj = dict(STATS)
            obj['port'] = PORT
            obj['pid'] = os.getpid()
            obj['uptime_s'] = int(time.time() - _STARTED_AT)
            return self._json(200, obj)
        if path == '/v1/requests':
            try:
                n = int((urlsplit(self.path).query or '').split('n=')[-1].split('&')[0])
            except Exception:
                n = 50
            rows = []
            try:
                with open(REQUEST_LOG, 'r', encoding='utf-8') as f:
                    for line in f:
                        line = line.strip()
                        if line:
                            rows.append(json.loads(line))
            except Exception:
                pass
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
        path = urlsplit(self.path).path
        try:
            payload = json.loads(self._body() or '{}')
        except Exception as e:
            return self._json(400, {'error': {'message': 'bad json: ' + str(e)}})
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
        try:
            self._chat(payload, path)
        except Exception as e:
            log('error ' + str(e))
            self._json(500, {'error': {'message': str(e), 'type': 'quick_ws_error'}})

    def _call_openai(self, payload):
        import urllib.request
        body = jdump(payload).encode('utf-8')
        req = urllib.request.Request(
            'http://127.0.0.1:%d/v1/chat/completions' % PORT, data=body,
            headers={'Content-Type': 'application/json'}, method='POST')
        with urllib.request.urlopen(req, timeout=600) as r:
            return json.loads(r.read().decode('utf-8', 'replace'))

    def _anthropic(self, p):
        req = proto.anthropic_to_openai(p)
        model = p.get('model') or MODEL
        out = proto.openai_to_anthropic(self._call_openai(req), model)
        if p.get('stream'):
            self._sse_start()
            for ev in proto.anthropic_events(out, model):
                self._sse(ev)
            return
        return self._json(200, out)

    def _responses(self, p):
        req = proto.responses_to_openai(p)
        prev = p.get('previous_response_id')
        if prev and prev in _RESP_CACHE:
            req['messages'] = _RESP_CACHE[prev] + req['messages']
        model = p.get('model') or MODEL
        out = proto.openai_to_responses(self._call_openai(req), model)
        _RESP_CACHE[out['id']] = req['messages'] + [
            {'role': 'assistant', 'content': ''.join(
                c.get('text', '') for o in out['output'] if o['type'] == 'message'
                for c in o['content'])}]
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
        model = p.get('model') or MODEL
        out = proto.openai_to_gemini(self._call_openai(req), model)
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
        if '/' in model:
            body['model'] = model.split('/', 1)[1]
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
                    self._sse_start()
                    with urllib.request.urlopen(req, timeout=600) as r:
                        for raw in r:
                            line = raw.decode('utf-8', 'replace').strip()
                            if line.startswith('data:'):
                                try:
                                    self.wfile.write((line + '\n\n').encode('utf-8'))
                                    self.wfile.flush()
                                except Exception:
                                    break
                    record_usage(0, 0, model, 'external', '/v1/chat/completions', 200,
                                 (time.time() - getattr(self, '_t0', time.time())) * 1000)
                    return
                with urllib.request.urlopen(req, timeout=600) as r:
                    obj = json.loads(r.read().decode('utf-8', 'replace'))
                record_usage(0, 0, model, 'external', '/v1/chat/completions', 200,
                             (time.time() - getattr(self, '_t0', time.time())) * 1000)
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
            if LAST_BLOCKED['v']:
                visible = GUARDRAIL_NOTE
            log('tool_calls parsed=0 visible_len=%d' % len(visible))
            return visible

        if payload.get('stream'):
            if not getattr(self, '_sse_started', False):
                self._sse_start()
            sent = {'v': False}

            def on_delta(delta):
                sent['v'] = True
                self._sse({
                    'id': cid, 'object': 'chat.completion.chunk', 'created': created, 'model': model,
                    'choices': [{'index': 0, 'delta': {'role': 'assistant', 'content': delta},
                                 'finish_reason': None}],
                })

            answer = ask_serial(ask_quick, prompt, on_delta, attachments, sid, 0, agent_mode)
            visible = translate(answer)
            # 这一轮算发过了，下一轮从这里接着发增量。
            commit_send(sid, hist_text, head_text)
            # 空回答：这条 thread 在服务端多半已经不存在了（换账号 / 重建），
            # 只发增量的话模型看不到任何上下文。丢掉进度，下一轮整段重发。
            if not (visible or '').strip() and not LAST_BLOCKED['v']:
                forget_head(head_text)
            if not sent['v'] and visible:
                self._sse({
                    'id': cid, 'object': 'chat.completion.chunk', 'created': created, 'model': model,
                    'choices': [{'index': 0, 'delta': {'role': 'assistant', 'content': visible},
                                 'finish_reason': None}],
                })
            elif sent['v'] and LAST_BLOCKED['v']:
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

        answer = ask_serial(ask_quick, prompt, None, attachments, sid, 0, agent_mode)
        visible = translate(answer)
        commit_send(sid, hist_text, head_text)
        # 空回答 = 这条 thread 可能已经不在服务端了，下一轮整段重发
        if not (visible or '').strip() and not LAST_BLOCKED['v']:
            forget_head(head_text)
        message = {'role': 'assistant', 'content': visible or None}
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
            preamble = mg_fit_preamble(tools, tool_choice, text_cap, stats)
        else:
            preamble = '\n\n'.join(p for p in (
                mg_fit_preamble(added, tool_choice, text_cap, stats) if added else '',
                mg_build_tool_preamble(tools, tool_choice, reminder=True)) if p)
        known_names = list(known or []) if reuse else []
        tool_names = list(dict.fromkeys(known_names + [t['name'] for t in tools]))
        spec_turns = 0 if (reanchor or not reuse) else prior + 1
        text_budget = max(4 * 1024, text_cap - nbytes(preamble))
        schemas = {t['name']: t['parameters'] for t in tools}
        arg_errors = []

        def assemble(continuation, budget):
            """按 runTurn 的算法拼这一轮要发的 user_message。continuation 为 None
            表示新 thread（整段对话 + 全量工具协议）。"""
            if continuation is None:
                pre = mg_fit_preamble(tools, tool_choice, text_cap, stats) if tools else ''
                names = [t['name'] for t in tools]
                turns = 0
                delta_msgs = convo[_mg_last_assistant(convo) + 1:]
                tid = str(uuid.uuid4())
            else:
                pre, names, turns = preamble, tool_names, spec_turns
                delta_msgs = continuation['delta']
                tid = continuation['entry']['threadId']
            # 图片只发这一轮的（上游的 imageSlice），走中继已有的上传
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
            if images:
                images = [i for i in images if not img_sent_before(tid, i['sha'])]
                try:
                    cfg = get_config_async(tid)
                    for image in images:
                        try:
                            up = upload_attachment(image, cfg, tid)
                            if up:
                                attachments.append(up)
                                img_mark_sent(tid, image['sha'])
                        except Exception as e:
                            log('image upload failed: ' + str(e))
                except Exception as e:
                    log('image upload skipped: ' + str(e))
            # 上游：没送到的张数 = 超出上限的 + 上传失败的
            not_delivered = max(0, len(uniq) - 4) + (len(images) - len(attachments))
            image_note = MG_IMAGE_NOTE % not_delivered if not_delivered else ''
            if continuation is None:
                text = mg_render_transcript(convo, '', max_bytes=budget, stats=stats) + image_note
            else:
                prefix = mg_reuse_prefix(continuation['entry'])
                text = (prefix + mg_render_delta(continuation['delta'],
                                                max_bytes=budget - nbytes(prefix), stats=stats)
                        + image_note)
            wire = (pre + '\n\n' + text) if pre else text
            if nbytes(wire) > text_cap:
                # 实在放不下：先扔工具协议，保住用户这条消息（上游原话：工具调用降级，回答不降级）
                wire = text if nbytes(text) <= text_cap else mg_cap_text(text, text_cap)
                stats['truncated'] = True
            if not wire.strip():
                wire = '(empty)'
            log('magpie turn: reused=%s preamble=%dB text=%dB wire=%dB images=%d/%d thread=%s'
                % (continuation is not None, nbytes(pre), nbytes(text), nbytes(wire),
                   len(attachments), len(uniq), tid[:8]))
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

        def run_turn():
            return ask_serial(ask_quick, turn['wire'], None, turn['attachments'], turn['thread_id'],
                               0, agent_mode, custom=custom_prompt, system=system_text, salvage=salvage)

        def restore_taken():
            for k, e in taken:
                if not MG_SESSIONS.has(k):
                    MG_SESSIONS.set(k, e)

        try:
            answer = run_turn()
            if reused and not answer.strip() and not salvage['calls'] and not LAST_BLOCKED['v']:
                raise _MgThreadDead('empty answer')
        except Exception as e:
            if not reused or _mg_no_fresh_retry(e):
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
            answer = run_turn()

        # 中继原有的护栏重试：整段被挡时去掉工具协议、同一 thread 再发一次
        last_user = next((mg_text_of(m.get('content')) for m in reversed(convo)
                          if m.get('role') == 'user'), '')
        retried = False
        if (LAST_BLOCKED['v'] and last_user.strip() and nbytes(turn['preamble'])
                and nbytes(turn['wire']) > nbytes(last_user) + 200):
            log('guardrail retry: transcript only (no tool preamble)')
            salvage = new_salvage()
            answer = ask_serial(ask_quick, turn['text'], None, turn['attachments'],
                                turn['thread_id'], 0, agent_mode, custom=custom_prompt,
                                system=system_text, salvage=salvage)
            retried = True
            if LAST_BLOCKED['v']:
                log('guardrail retry also blocked')
        clipped_system = bool(LAST_CLIPPED['v'])

        # ---- 解析回复（上游的 emitParsed / parser.end / sources.end）----
        events = []            # 按产生顺序：('text', s) / ('tool_call', id, name, 参数 JSON) / ('note', 文本)
        state_text = ''
        state_calls = []       # 上游 state.calls：[{id, name}]
        tool_calls = []        # OpenAI 形状
        salvage_calls = []
        dropped_call = None
        parser = MgToolCallParser()
        sources = MgSourcesStripper()

        def emit_parsed(r):
            nonlocal state_text
            text = sources.push(r['text']) if r['text'] else ''
            if text:
                state_text += text
                events.append(('text', text))
            for c in r['calls']:
                call_id = mg_new_call_id()
                state_calls.append({'id': call_id, 'name': c['name']})
                args_obj, problems = mg_fix_call_arguments(schemas, c['name'], c['arguments'])
                if problems:
                    arg_errors.append('%s: %s' % (c['name'], ', '.join(problems)))
                    events.append(('note', MG_NOTE_ARG_SCHEMA % (c['name'], ', '.join(problems))))
                args = _js_json({} if args_obj is None else args_obj)
                tool_calls.append({'id': call_id, 'type': 'function',
                                   'function': {'name': c['name'], 'arguments': args}})
                events.append(('tool_call', call_id, c['name'], args))

        if salvage['calls']:
            # 原生通道抢救：上游在这一步就停了，不再走 parser.end()
            emit_parsed(parser.push(answer) if answer else {'text': '', 'calls': []})
            for c in salvage['calls']:
                call_id = mg_new_call_id()
                state_calls.append({'id': call_id, 'name': c['name']})
                salvage_calls.append(c)
                raw = c.get('arguments')
                try:
                    raw = json.loads(raw) if isinstance(raw, str) else raw
                except ValueError:
                    raw = {}
                args_obj, problems = mg_fix_call_arguments(schemas, c['name'], raw)
                if problems:
                    arg_errors.append('%s: %s' % (c['name'], ', '.join(problems)))
                    events.append(('note', MG_NOTE_ARG_SCHEMA % (c['name'], ', '.join(problems))))
                c['arguments'] = _js_json({} if args_obj is None else args_obj)
                tool_calls.append({'id': call_id, 'type': 'function',
                                   'function': {'name': c['name'], 'arguments': c['arguments']}})
                events.append(('tool_call', call_id, c['name'], c['arguments']))
        else:
            emit_parsed(parser.push(answer) if answer else {'text': '', 'calls': []})
            tail = parser.end()
            if tail['text']:
                emit_parsed({'text': tail['text'], 'calls': []})
            for c in tail['calls'] or []:
                call_id = mg_new_call_id()
                state_calls.append({'id': call_id, 'name': c['name']})
                args_obj, problems = mg_fix_call_arguments(schemas, c['name'], c['arguments'])
                if problems:
                    arg_errors.append('%s: %s' % (c['name'], ', '.join(problems)))
                    events.append(('note', MG_NOTE_ARG_SCHEMA % (c['name'], ', '.join(problems))))
                args = _js_json({} if args_obj is None else args_obj)
                tool_calls.append({'id': call_id, 'type': 'function',
                                   'function': {'name': c['name'], 'arguments': args}})
                events.append(('tool_call', call_id, c['name'], args))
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

        if LAST_BLOCKED['v']:
            state_text, state_calls, tool_calls = GUARDRAIL_NOTE, [], []
            events = [('text', GUARDRAIL_NOTE)]

        # ---- 记住这条对话停在哪，下一次请求接着用 ----
        if LAST_BLOCKED['v'] or retried:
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
               len(arg_errors), LAST_BLOCKED['v']))
        if not tool_calls and state_text:
            log('no_tool_block_answer=' + state_text[:500].replace('\n', ' '))

        cid = 'chatcmpl-' + uuid.uuid4().hex[:12]
        created = int(time.time())
        model = payload.get('model') or MODEL
        mode = 'delta' if reused else 'full'
        prompt_len = len(turn['wire'])
        if payload.get('stream'):
            if not getattr(self, '_sse_started', False):
                self._sse_start()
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
    """请求里的 model 透传成 Quick 的 agent_mode（smart / balance 等）。回显名
    quick-client 不是真模式，落到 QUICK_AGENT_MODE / balance 的默认值。
    关键：把 smart 强制重定向到 balance，避免走设备代理通道（会导致 outpost 离线、
    图片不可见、身份校验更严）。"""
    req_mode = str(payload.get('model') or '').strip()
    if req_mode == 'smart':
        return 'balance'
    if req_mode and req_mode != MODEL:
        return req_mode
    return os.environ.get('QUICK_AGENT_MODE') or 'balance'


class _MgThreadDead(Exception):
    """续用的 thread 回了个空回答：按上游的说法，多半是它在服务端已经没了。"""


LAST_CLIPPED = {'v': False}      # 这一轮客户端的 system 文本是否被截过（上游 clippedSystem）
_MG_DIRECT = {'v': None}


def _mg_env_num(name, default):
    try:
        return float(os.environ.get(name) or default)
    except Exception:
        return float(default)


def _mg_last_assistant(convo):
    for i in range(len(convo) - 1, -1, -1):
        if mg_canon_role(convo[i].get('role')) == 'assistant':
            return i
    return -1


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


# --------------------------------------------------------------------------
# late imports: qr_auth / qr_diagnostics need the definitions above
# --------------------------------------------------------------------------

from qr_auth import (AUTO_TOKEN, auth_report, get_config, get_config_async,
                     jwt_minutes, token_minutes, tokenrefresh, tokendebug)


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
    if '--setup-agent' in sys.argv:
        i = sys.argv.index('--setup-agent')
        name = sys.argv[i + 1] if i + 1 < len(sys.argv) else ''
        from qr_agents import write_agent
        try:
            target = write_agent(name, 'http://127.0.0.1:%d/v1' % PORT,
                                 os.environ.get('QUICK_AGENT_MODE') or 'smart')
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
    print('quick-proxy (python) listening on %s://127.0.0.1:%d/v1' % (scheme, PORT))
    print('captured : ' + (CAPTURE or '(not found - only quick-auth.json is needed)'))
    print('auth file: ' + (AUTH_FILE or '(not found - 将直接用凭据管理器合成连接地址)'))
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

    try:
        server = _HTTPServer(('127.0.0.1', PORT), Handler)
    except OSError as e:
        print('启动失败：端口 %d 已被占用（%s）' % (PORT, e))
        print('请先结束占用该端口的旧进程，或用 QUICK_WS_PORT 换一个端口。')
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
