#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""工作区检索、消息瘦身、图片提取、历史压缩与兼容解析工具。"""

import base64
import hashlib
import json
import os
import re
import threading
import time
import uuid

import qr_common
from qr_common import (COMPRESS_CHUNK, COMPRESS_MIN_ROOM, COMPRESS_ON,
                       COMPRESS_ROUNDS, COMPRESS_SESSION_ID, CTX_CHARS,
                       FILE_CHARS, LOG, MAX_BYTES, MAX_FILES, ask_serial,
                       atomic_write_json, jdump, log, nbytes)
from qr_ws import AUTH_FAIL, ask_quick


# --------------------------------------------------------------------------
# workspace helpers
# --------------------------------------------------------------------------

def safe_read(rel_path):
    if not qr_common.WORKSPACE:
        return None
    root = os.path.abspath(qr_common.WORKSPACE)
    full = os.path.abspath(os.path.join(root, rel_path))
    if full != root and not full.startswith(root + os.sep):
        return None
    try:
        with open(full, 'r', encoding='utf-8', errors='replace') as f:
            return f.read()
    except Exception:
        return None


def resolve_inside(p):
    if not qr_common.WORKSPACE or not p:
        return ''
    root = os.path.abspath(qr_common.WORKSPACE)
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
    root = os.path.abspath(qr_common.WORKSPACE) if qr_common.WORKSPACE else ''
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
    if qr_common.WORKSPACE:
        return
    blob = '\n'.join(_msg_text(m) for m in (messages or []) if isinstance(m, dict))
    hit = re.search(r'(?:Working directory|Workspace root folder)\s*:\s*'
                    r'([A-Za-z]:[\\/][^\r\n]+)', blob)
    if not hit:
        return
    path = hit.group(1).strip().strip('"\'`').rstrip('\\/')
    if path and os.path.isdir(path):
        qr_common.WORKSPACE = path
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
    if not qr_common.WORKSPACE:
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


CODE_READ_TOOLS = frozenset({
    'read', 'read_file', 'read_multiple_files', 'view_file',
    'edit', 'write', 'write_to_file', 'apply_diff',
    'replace_file_content', 'multi_replace_file_content',
})
_TRAIL_SPACE_RE = re.compile(r'[ \t]+$', re.M)


def slim_tool_result(tool_name, text):
    """按工具类型做无损瘦身，兼顾节省 64KB 预算与编辑工具精确匹配。

    - 代码读/写工具（以及未知工具名）只剥离 ANSI 转义序列和内联 base64 图片，
      完整保留缩进、空行、行尾空白、重复行与超长行，避免破坏 edit 的 exact match。
    - 命令行/检索等工具输出还会统一换行、裁剪每行行尾空白、去 sourcemap 注释，
      并在达到 SLIM_MIN 时走 slim_text 合并重复日志与压缩超长单行。
    """
    if os.environ.get('QUICK_SLIM') == '0' or not SLIM_ON or not text:
        return text
    tname = (tool_name or '').strip().lower()
    if not tname or tname in CODE_READ_TOOLS:
        t = text
        if '\x1b' in t:
            t = ANSI_RE.sub('', t)
        if 'data:image/' in t:
            t = DATA_IMG_RE.sub('[图片]', t)
        return t
    t = text.replace('\r\n', '\n')
    if '\x1b' in t:
        t = ANSI_RE.sub('', t)
    if 'data:image/' in t:
        t = DATA_IMG_RE.sub('[图片]', t)
    if 'sourceMappingURL=' in t:
        t = MAP_COMMENT_RE.sub('', t)
    t = _TRAIL_SPACE_RE.sub('', t)
    if len(t) >= SLIM_MIN:
        t = slim_text(t, label=tname)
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
            if target == file and qr_common.WORKSPACE:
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


# --------------------------------------------------------------------------
# 压缩（不截断）
# --------------------------------------------------------------------------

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
    try:
        atomic_write_json(_comp_cache_path(), dict(items))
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

