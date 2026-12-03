#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Magpie 工具调用协议、流式解析、参数校验与会话存储。"""

import hashlib
import json
import math
import os
import re
import threading
import time
import uuid

from qr_common import _STORE_ON, atomic_write_json, log, nbytes, state_path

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


def _mg_tool_block(m, cap, stats=None, tool_slimmer=None, stale=False):
    """translate.mjs toolBlock"""
    body = mg_text_of(m.get('content'))
    if tool_slimmer is not None and body:
        body = tool_slimmer(m, body)
    if nbytes(body) > cap:
        body = mg_shrink_tool(body, cap)
        _mg_cut(stats, hard=not stale)
        if stale and stats is not None:
            stats['stale_squeezed'] = True
    return {'tool': True, 'head': _mg_tool_head(m), 'body': body}


def _mg_cut(stats, hard=True):
    if stats is not None:
        stats['truncated'] = True
        if hard:
            stats['hard_truncated'] = True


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
        _mg_cut(stats, hard=False)
        if stats is not None:
            stats['reminder_squeezed'] = True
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


def mg_render_transcript(messages, system_text, max_bytes=None, stats=None, tool_slimmer=None, stale_tool_cap=None):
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
    stale_cap = MG_STALE_TOOL_CAP if stale_tool_cap is None else stale_tool_cap
    blocks = []
    for i, m in enumerate(messages):
        if _mg_is_tool(m):
            stale = i < last_asst
            blocks.append(_mg_tool_block(m, stale_cap if stale else fresh_tool_cap,
                                         stats, tool_slimmer, stale=stale))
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


def mg_render_delta(delta, max_bytes=None, stats=None, tool_slimmer=None, stale_tool_cap=None):
    """translate.mjs renderDelta：只渲染这条 thread 还没见过的新消息。

    工具结果用 [tool_result …] 块、用户消息裸文本，块之间空一行。"""
    max_bytes = float('inf') if max_bytes is None else max_bytes
    foreign = any(mg_canon_role(m.get('role')) == 'assistant' for m in delta)
    last_asst = -1
    if foreign:
        last_asst = max(i for i, m in enumerate(delta) if mg_canon_role(m.get('role')) == 'assistant')
    fresh_tool_cap = max_bytes if math.isfinite(max_bytes) else MG_TOOL_RESULT_CAP
    stale_cap = MG_STALE_TOOL_CAP if stale_tool_cap is None else stale_tool_cap
    blocks = []
    for i, m in enumerate(delta):
        if _mg_is_tool(m):
            stale = i < last_asst
            blocks.append(_mg_tool_block(m, stale_cap if stale else fresh_tool_cap,
                                         stats, tool_slimmer, stale=stale))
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
    'filepath': ('path', 'file', 'file_path', 'filename', 'file_name', 'target_file'),
    'file_path': ('path', 'file', 'filepath', 'filename', 'file_name', 'target_file'),
    'oldstring': ('old_string', 'old_str', 'old_text'),
    'old_string': ('oldstring', 'old_str', 'old_text'),
    'newstring': ('new_string', 'new_str', 'new_text'),
    'new_string': ('newstring', 'new_str', 'new_text'),
    'limit': ('max_lines', 'maxlines', 'lines', 'line_count'),
    'offset': ('start_line', 'startline', 'from_line', 'line'),
    'content': ('contents', 'text', 'data', 'body'),
    'command': ('cmd', 'script'),
    'query': ('q', 'search', 'text'),
    'url': ('uri', 'link', 'href'),
}


def _mg_can_rescue_value(prop_spec, val):
    typ = prop_spec.get('type') if isinstance(prop_spec, dict) else None
    if typ == 'string':
        return isinstance(val, str) and bool(val.strip())
    if typ in ('integer', 'number'):
        if isinstance(val, bool):
            return False
        if isinstance(val, (int, float)):
            return True
        return isinstance(val, str) and bool(_MG_NUM_RE.match(val.strip()))
    return False


def _mg_rescue_missing(schema, args):
    """必填或可选字段缺失、但参数里有已知别名的值时，把它挪过去。

    返回 (修好的参数, [(来源键, 目标键), ...])。不确定的情况一律不动：宁可让
    客户端报错，也不能把 old/new 这类成对的参数张冠李戴。
    """
    if not isinstance(args, dict):
        return args, []
    props = _mg_schema_props(schema)
    required = schema.get('required')
    required = [k for k in required if isinstance(k, str)] if isinstance(required, list) else []
    out = dict(args)
    spare = [(k, v) for k, v in out.items() if k not in props]
    moves = []       # [(目标键, (来源键, 值))]

    for key, pk in props.items():
        if out.get(key) is not None or not isinstance(pk, dict):
            continue
        aliases = _MG_ARG_ALIASES.get(key.lower(), ())
        if not aliases:
            continue
        hit = next((x for x in spare if x[0].lower() in aliases and _mg_can_rescue_value(pk, x[1])), None)
        if hit:
            moves.append((key, hit))
            spare.remove(hit)

    still_missing = [k for k in required if out.get(k) is None and all(mk != k for mk, _ in moves)]
    spare_str = [(k, v) for k, v in spare if isinstance(v, str) and v.strip()]
    if len(still_missing) == 1 and len(spare_str) == 1:
        key = still_missing[0]
        pk = props.get(key)
        if isinstance(pk, dict) and pk.get('type') == 'string':
            moves.append((key, spare_str[0]))

    if not moves:
        return args, []
    for key, (src, val) in moves:
        out.pop(src, None)
        out[key] = val
    return out, [(src, key) for key, (src, _) in moves]


def mg_fix_call_arguments(schemas, name, args):
    """按 schema 回修参数，返回 (可发出去的参数, 修不好的问题)。

    先做别名键回救，再按 schema 做类型强转（例如 max_lines:"20" -> limit:20）。
    只有「修完还是不合 schema」的部分才算问题：已经修好的调用客户端能正常执行，
    再让模型重发一轮纯属白烧 token（客户端连续三次非法参数会直接中止整轮）。
    """
    schema = schemas.get(name)
    if not isinstance(schema, dict):
        return args, []
    rescued, moves = _mg_rescue_missing(schema, args)
    if moves:
        log('rescued tool arguments: %s (%s)'
            % (name, ', '.join('%s -> %s' % (s, d) for s, d in moves)))
    fixed = mg_coerce_value(schema, rescued, root=schema)
    if fixed != rescued:
        log('coerced tool arguments: %s' % name)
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
            atomic_write_json(self.file, {k: [r['entry'], r['at']] for k, r in self.map.items()})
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
    """这些错误换一条新 thread 重试也没用：鉴权失败、超时、单帧超限、服务端空闲断开。"""
    s = str(e)
    return ('拒绝了这次连接' in s or 'timeout after' in s or '超过 64 KB' in s
            or 'IDLE_TIMEOUT' in s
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



class _MgThreadDead(Exception):
    """续用的 thread 回了个空回答：按上游的说法，多半是它在服务端已经没了。"""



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

