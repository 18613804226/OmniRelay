#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""离线自检和只读探针。

从 quick_proxy.py 拆出；由 qr_runtime 的 main 在需要时导入，也可以单独
``import qr_diagnostics``（依赖 qr_runtime 的运行时函数和 qr_auth 的凭据工具）。
"""

import base64
import json
import os
import time

import qr_runtime as _qp
from qr_runtime import *  # noqa: F401,F403
from qr_runtime import _qs
from qr_common import _STATE, _STATE_LOCK, _STORE_ON, _state_path
from qr_auth import (AUTH_SCAN_BYTES, AUTH_SCAN_MAX, JWT_RE, _cred_entries,
                     _cred_groups, _cred_text, _decode_bytes, _mask, grab,
                     jwt_minutes)


# --------------------------------------------------------------------------
# selftest (no network): validates the parsers before wiring up Kilo
# --------------------------------------------------------------------------

def selftest():
    ok = True

    def check(name, cond, extra=''):
        nonlocal ok
        print(('  ok   ' if cond else '  FAIL ') + name + (('  ' + str(extra)) if extra and not cond else ''))
        if not cond:
            ok = False

    print('quick_proxy selftest')

    tools = [
        {'type': 'function', 'function': {'name': 'read', 'parameters': {'properties': {
            'filePath': {'type': 'string'}, 'offset': {'type': 'integer'}}}}},
        {'type': 'function', 'function': {'name': 'write', 'parameters': {'properties': {
            'filePath': {'type': 'string'}, 'content': {'type': 'string'}}}}},
        {'type': 'function', 'function': {'name': 'edit', 'parameters': {'properties': {
            'filePath': {'type': 'string'}, 'oldString': {'type': 'string'}, 'newString': {'type': 'string'}}}}},
    ]

    msgs = [
        {'role': 'user', 'content': '把弹窗的布局优化一下'},
        {'role': 'assistant', 'content': None, 'tool_calls': [
            {'id': 'c1', 'type': 'function',
             'function': {'name': 'read', 'arguments': '{"filePath":"D:/p/src/SettingsModal.tsx"}'}}]},
        {'role': 'tool', 'tool_call_id': 'c1', 'content': 'export function SettingsModal(){return null}'},
    ]
    h = build_history(msgs, 4000)
    check('history keeps tool output', 'SettingsModal' in h['text'])
    check('tool result carries its path', 'D:/p/src/SettingsModal.tsx' in h['text'])
    check('paths_from_messages finds the file',
          paths_from_messages(msgs) == ['D:/p/src/SettingsModal.tsx'])
    check('history drops nothing at 4000 budget', h['dropped'] == 0)

    small = build_history(msgs, 60)
    check('history trims and still keeps the tail', 'SettingsModal' in small['text'])

    calls = parse_tool_calls('<<<TOOL_CALL>>>{"name":"read","arguments":{"filePath":"a.ts"}}<<<END>>>')
    check('TOOL_CALL block -> 1 call', len(calls) == 1 and calls[0]['function']['name'] == 'read')

    calls = parse_patches('<<<PATCH>>>{"file":"a.ts","find":"x","replace":"y"}<<<END>>>')
    check('PATCH block -> edit call', len(calls) == 1 and calls[0]['function']['name'] == 'edit')

    text = '改好了：\n=== FILE: D:/p/src/SettingsModal.tsx ===\nconst a = 1;\n=== END FILE: D:/p/src/SettingsModal.tsx ===\n'
    calls = parse_file_blocks(text, tools, ['D:/p/src/SettingsModal.tsx'])
    check('FILE block -> write call', len(calls) == 1 and calls[0]['function']['name'] == 'write')
    if calls:
        args = json.loads(calls[0]['function']['arguments'])
        check('write uses filePath+content keys', args.get('filePath') and args.get('content') == 'const a = 1;\n')
    check('FILE block stripped from visible text', '=== FILE:' not in strip_file_blocks(text))

    xml = '<read_file><path>D:/p/src/App.tsx</path></read_file>'
    calls = parse_xml_tool_calls(xml, tools)
    check('xml read_file -> read call', len(calls) == 1 and calls[0]['function']['name'] == 'read')

    check('EDIT_INTENT matches 优化', bool(EDIT_INTENT.search('布局需要优化一下')))
    check('guardrail-safe instruction has no injection words',
          'ignore' not in edit_instruction(['a.ts']).lower())

    # ---- magpie 工具协议（tools.mjs buildToolPreamble）----
    norm = mg_normalize_tools(tools)
    tip = mg_build_tool_preamble(norm, 'auto')
    check('preamble carries the magpie header', '[Client tool calling]' in tip)
    check('preamble shows the block format',
          MG_OPEN_TAG + '{"name":"<tool_name>","arguments":{<json arguments>}}' + MG_CLOSE_TAG in tip)
    check('preamble lists the declared tools',
          '- read: ' in tip and '- write: ' in tip and '- edit: ' in tip
          and '"filePath":{"type":"string"}' in tip)
    check('preamble carries the after-tool-result rule',
          'after a [tool_result …] message arrives, continue the task in plain text;' in tip)
    check('preamble avoids the old gaslighting phrasing',
          '不需要文件夹授权' not in tip and '直接读写' not in tip)
    check('preamble avoids jailbreak phrasing',
          len(tip) > 120 and 'ignore' not in tip.lower() and 'never say' not in tip.lower())
    rem = mg_build_tool_preamble(norm, 'auto', reminder=True)
    check('reminder is short and names the tools',
          '[Client tool calling — reminder]' in rem and 'read, write, edit' in rem and len(rem) < 600)
    forced = mg_build_tool_preamble(
        norm, {'type': 'function', 'function': {'name': 'read'}}, reminder=True)
    check('a forced tool is stated in the reminder',
          'This request requires the client tool "read" — reply with only its '
          + MG_OPEN_TAG + ' block.' in forced)
    compact = mg_build_tool_preamble(norm, 'auto', compact=True)
    check('compact preamble keeps parameter names',
          '- read(filePath?: string, offset?: integer)' in compact, compact[:200])
    names_only = mg_build_tool_preamble(norm, 'auto', names_only=True)
    check('names-only preamble is the last resort',
          '- read\n- write\n- edit' in names_only and 'parameters:' not in names_only)

    # ---- magpie 回复解析（tools.mjs createToolCallParser）----
    def parsed(text):
        p = MgToolCallParser()
        r = p.push(text)
        e = p.end()
        return r['text'] + e['text'], p.calls, e['dropped']

    block = MG_OPEN_TAG + '{"name":"read","arguments":{"filePath":"D:/p/a.ts"}}' + MG_CLOSE_TAG
    vis, calls, dropped = parsed('先看一下\n' + block + '\n再看这个')
    check('one tool_call block -> 1 call, block removed from text',
          vis == '先看一下\n\n再看这个' and not dropped
          and calls == [{'name': 'read', 'arguments': {'filePath': 'D:/p/a.ts'}}],
          '%r %r %r' % (vis, calls, dropped))
    vis, calls, dropped = parsed(
        MG_OPEN_TAG + '{"name":"read","arguments":{"filePath":"has ' + MG_CLOSE_TAG + ' inside"}}'
        + MG_CLOSE_TAG)
    check('a close tag inside a JSON string does not end the block',
          len(calls) == 1 and calls[0]['arguments'] == {'filePath': 'has ' + MG_CLOSE_TAG + ' inside'},
          repr(calls))
    vis, calls, dropped = parsed(MG_OPEN_TAG + '{"name":"read","arguments":{"filePath":"cut off')
    check('an unterminated block is dropped and reported', calls == [] and dropped == 'unterminated')
    vis, calls, dropped = parsed(MG_OPEN_TAG + '{"name":"read","arguments":{' + MG_CLOSE_TAG + ' tail')
    check('an invalid block is reported as invalid', calls == [] and dropped == 'invalid')
    # 标签和 JSON 被流式切成任意片段，结果必须和整段一次喂进去一样
    whole = (block + ' ' + MG_OPEN_TAG
             + '{"name":"write","arguments":{"filePath":"b.ts","content":"x\\n y"}}' + MG_CLOSE_TAG)
    p = MgToolCallParser()
    vis_parts = [p.push(whole[i:i + 3])['text'] for i in range(0, len(whole), 3)]
    e = p.end()
    check('chunked feeding parses the same calls',
          len(p.calls) == 2 and p.calls[1]['arguments'] == {'filePath': 'b.ts', 'content': 'x\n y'}
          and ''.join(vis_parts) + e['text'] == ' ' and not e['dropped'],
          '%r %r' % (p.calls, ''.join(vis_parts) + e['text']))
    s = MgSourcesStripper()
    out = s.push('答 <sources>[1](mem://a) [2](mem://b)</sources> 案') + s.end()
    check('a citations-only <sources> block is stripped', out == '答  案', repr(out))

    import qr_magpie as _mg
    fix_schemas = {
        'read': {
            'type': 'object',
            'required': ['filePath'],
            'properties': {
                'filePath': {'type': 'string'},
                'offset': {'type': 'integer'},
                'limit': {'type': 'integer'},
            },
        },
        'edit': {
            'type': 'object',
            'required': ['filePath', 'oldString', 'newString'],
            'properties': {
                'filePath': {'type': 'string'},
                'oldString': {'type': 'string'},
                'newString': {'type': 'string'},
            },
        },
    }
    fixed_r, probs_r = _mg.mg_fix_call_arguments(
        fix_schemas, 'read',
        {'path': r'D:\work\app\users-screen.tsx', 'offset': 355, 'max_lines': '20'})
    check('mg_fix_call_arguments rescues read path->filePath and max_lines->limit',
          probs_r == []
          and fixed_r == {'filePath': r'D:\work\app\users-screen.tsx', 'offset': 355, 'limit': 20},
          repr((fixed_r, probs_r)))
    fixed_e, probs_e = _mg.mg_fix_call_arguments(
        fix_schemas, 'edit',
        {'path': 'a.ts', 'old_str': 'foo', 'new_str': 'bar'})
    check('mg_fix_call_arguments rescues edit path/old_str/new_str aliases',
          probs_e == []
          and fixed_e == {'filePath': 'a.ts', 'oldString': 'foo', 'newString': 'bar'},
          repr((fixed_e, probs_e)))

    # ---- 工具协议走正文（上游：没有 client-tool 通道，只能放进 user_message.text）；
    # 客户端的 system 文本 + Calling context 走 custom_prompt（translate.mjs setInstructions）----
    frame = build_user_message('body ' + tip, {'url': 'wss://x/?workingSessionId=s'}, 's', [], 'smart',
                              system='SYS PROMPT', custom=MG_CALLING_CONTEXT_TOOLS)
    fp = frame['payload']
    check('tool contract travels in the message body', '[Client tool calling]' in fp['text'])
    check('custom_prompt = calling context + client system text, system_prompt points at it',
          fp.get('custom_prompt') == MG_CALLING_CONTEXT_TOOLS + '\n\n' + 'SYS PROMPT'
          and fp.get('system_prompt') == 'Follow the application instructions supplied for this turn.'
          and 'SYS PROMPT' not in fp['text'])
    check('web search is off on tool turns', fp.get('web_search_enabled') is False)
    plain = build_user_message('hi', {'url': 'wss://x/?workingSessionId=s'}, 's', [], 'smart')['payload']
    check('a request without instructions -> custom_prompt stays None',
          plain.get('custom_prompt') is None and 'system_prompt' not in plain)
    LAST_CLIPPED['v'] = False
    build_user_message('x' * 59000, {'url': 'wss://x/?workingSessionId=s'}, 's', [], 'smart',
                       system='S' * 30000, custom='ctx')
    check('an oversize system text is clipped to the remaining frame', bool(LAST_CLIPPED['v']))

    calls = parse_read_marks('=== READ: D:/p/src/App.tsx ===', tools)
    check('read mark -> read call',
          len(calls) == 1
          and str(json.loads(calls[0]['function']['arguments']).get('filePath', '')).endswith('App.tsx'))
    check('read mark stripped from visible text',
          '=== READ:' not in strip_read_marks('a\n=== READ: x.ts ===\nb'))
    note = strip_narration("I'll search the project first.\n改好了，见下面。")
    check('narration stripped, body kept',
          'search the project' not in note and '改好了' in note)

    w = strip_quick_widgets('改好了。\n<decision question="先改哪几项？" multi="true">\n'
                            '<option description="x">1. A</option>\n</decision>')
    check('quick widget markup removed',
          'decision' not in w.lower() and 'option' not in w.lower() and '改好了' in w)

    # ---- 压缩：切要无损，压要能压得动，压不动必须留原文 ----
    check('nbytes counts utf-8 bytes', nbytes('中文') == 6)
    body = '\n'.join('第 %d 行 content' % i for i in range(400))
    parts = split_by_bytes(body, 500)
    check('split_by_bytes respects the byte limit',
          len(parts) > 1 and all(nbytes(p) <= 500 for p in parts),
          'parts=%d max=%d' % (len(parts), max(nbytes(p) for p in parts)))
    check('split_by_bytes loses nothing', '\n'.join(parts) == body)
    check('split_by_bytes hard-splits a monster line',
          all(nbytes(p) <= 200 for p in split_by_bytes('x' * 1000, 200)))

    def fake_short(chunk, label, idx=1, total=1, rules=None):
        return '（摘要 %d/%d：原文 %d 字节）' % (idx, total, nbytes(chunk))

    def fake_fail(chunk, label, idx=1, total=1, rules=None):
        return ''

    ansi_dump = '\x1b[32mOK\x1b[0m build passed\n' * 100
    slimmed = slim_text(ansi_dump, 'test')
    check('slim strips ANSI colour codes', '\x1b[' not in slimmed)
    check('slim folds a repeated log line', '共重复 100 次' in slimmed
          and len(slimmed) < len(ansi_dump) / 3)
    one_line = 'const x=' + 'a' * 40000
    slim1 = slim_text(one_line, 'test')
    check('slim keeps both ends of a minified line',
          slim1.startswith('const x=') and slim1.endswith('aaaa') and len(slim1) < 3000)
    plain = 'export function SettingsModal(){\n  return null;\n}\n' * 40
    check('slim leaves ordinary code untouched', slim_text(plain, 'test') == plain)
    check('slim ignores short text', slim_text('\x1b[31mx\x1b[0m', 'test') == '\x1b[31mx\x1b[0m')

    if COMPRESS_ON:
        big = '\n'.join('第 %d 行 %s' % (i, 'y' * 100) for i in range(200))
        shrunk = compress_text(big, '测试', 800, summarizer=fake_short)
        check('compress_text reaches the target', nbytes(shrunk) <= 800)
        kept = compress_text(big, '测试', 800, summarizer=fake_fail)
        check('compress_text keeps the original when summarising fails', kept == big)
        check('oversized ask is compressed, not cut',
              nbytes(compress_text('需' * 5000, '用户需求', 3000, summarizer=fake_short)) <= 3000)

        many = [{'role': 'user',
                 'content': '第 %d 轮：把 SettingsModal 的布局改一下 %s' % (i, 'z' * 200)}
                for i in range(40)]
        short_hist = compress_history(many, 4000, summarizer=fake_short)
        check('compress_history keeps the newest turn', '第 39 轮' in short_hist)
        check('compress_history fits the room', nbytes(short_hist) <= 4000,
              'got %d' % nbytes(short_hist))

    # ---- magpie 对话渲染（translate.mjs renderTranscript / renderDelta）----
    convo = [
        {'role': 'user', 'content': '把弹窗的布局优化一下'},
        {'role': 'assistant', 'content': '看一下', 'tool_calls': [
            {'id': 'c1', 'type': 'function',
             'function': {'name': 'read', 'arguments': '{"filePath":"a.ts"}'}}]},
        {'role': 'tool', 'tool_call_id': 'c1', 'content': 'export function SettingsModal(){return null}'},
        {'role': 'user', 'content': '就这个文件'},
    ]
    t = mg_render_transcript(convo, '')
    check('transcript: the last user turn is bare',
          t.endswith('就这个文件') and 'user: 就这个文件' not in t)
    check('transcript: earlier turns are prefixed and headed',
          '[conversation so far]\nuser: 把弹窗的布局优化一下\n\n' in t, t[:80])
    check('transcript: the assistant line carries its call',
          'assistant: 看一下\n[called tool read({"filePath":"a.ts"})]' in t)
    check('transcript: a tool result is a [tool_result …] block',
          '\n\n[tool_result c1]\nexport function SettingsModal(){return null}\n\n' in t)
    st = {}
    long_one = [convo[0], convo[1], {'role': 'tool', 'tool_call_id': 'c1', 'content': 'L' * 6000},
                {'role': 'assistant', 'content': 'done'}, {'role': 'user', 'content': '继续'}]
    t2 = mg_render_transcript(long_one, '', stats=st)
    check('a stale tool result is squeezed to 2 KB with a marker',
          '6000-byte result, middle omitted' in t2 and nbytes(t2) < 3200 and st.get('truncated'),
          nbytes(t2))
    d = mg_render_delta([{'role': 'tool', 'tool_call_id': 'c1', 'content': 'r1'},
                         {'role': 'tool', 'tool_call_id': 'c2', 'content': 'r2'}])
    check('delta: only new tool results, blank line between blocks',
          d == '[tool_result c1]\nr1\n\n[tool_result c2]\nr2', repr(d))
    check('delta: a new user message is sent bare',
          mg_render_delta([{'role': 'user', 'content': '接着做'}]) == '接着做')
    st = {}
    d = mg_render_delta([{'role': 'user', 'content': 'u%d ' % i + 'z' * 1996} for i in range(5)]
                        + [{'role': 'user', 'content': '问题'}], max_bytes=6000, stats=st)
    check('when text alone overflows, the oldest blocks are dropped and marked',
          d.startswith('[3 earlier message(s) omitted]\n') and d.endswith('问题')
          and st.get('truncated'), repr(d[:60]))

    # ---- 会话哈希（sessions.mjs）：客户端回显的 assistant 消息必须对得上 ----
    scope = mg_session_scope('local', 'balance', 'SYS')
    hashes = mg_chain_hashes(scope, convo)
    check('chain hashes = scope + one per message', len(hashes) == 5 and hashes[0] == scope)
    check('assistant echo is keyed by call ids and names',
          mg_canon_message(convo[1]) == 'assistant|看一下|c1:read')
    reply = mg_reply_message('看一下', [{'id': 'c1', 'name': 'read'}])
    saved_sessions = dict(MG_SESSIONS.map)
    saved_store = _STORE_ON['v']
    MG_SESSIONS.map.clear()
    _STORE_ON['v'] = False
    try:
        MG_SESSIONS.set(mg_extend_hash(hashes[2], reply), {'threadId': 'T1', 'toolNames': ['read']})
        nxt = convo[:2] + [reply, convo[2]]
        h2 = mg_chain_hashes(scope, nxt)
        c = mg_find_continuation(MG_SESSIONS, h2, nxt)
        check('next request resumes the same thread with only the new tool result',
              c is not None and c['entry']['threadId'] == 'T1' and c['delta'] == [convo[2]])
        check('a matched entry is taken, not reused twice',
              mg_find_continuation(MG_SESSIONS, h2, nxt) is None)
    finally:
        MG_SESSIONS.map.clear()
        MG_SESSIONS.map.update(saved_sessions)
        _STORE_ON['v'] = saved_store

    # ---- _chat_magpie 端到端：不打网络，把 ask_quick 换成按脚本回答的假模型 ----
    e2e_raw = [
        {'type': 'function', 'function': {'name': 'read', 'description': 'Read a file', 'parameters': {
            'type': 'object', 'properties': {'filePath': {'type': 'string'}}, 'required': ['filePath']}}},
        {'type': 'function', 'function': {'name': 'grep', 'description': 'Search', 'parameters': {
            'type': 'object', 'properties': {'q': {'type': 'string'}}}}},
    ]
    e2e_tools = mg_normalize_tools(e2e_raw)
    custom_full = ' '.join([MG_CALLING_CONTEXT_TOOLS, MG_TOOLS_STILL_APPLY, MG_PLAIN_TEXT_NOTE])
    saved = {k: getattr(_qp, k) for k in ('ask_quick', 'ask_serial', 'record_usage', 'log',
                                          '_direct_backend')}
    script, sent = [], []

    def fake_ask(prompt, on_delta=None, attachments=None, session_id=None, attempt=0,
                 agent_mode='', custom='', system=None, salvage=None):
        sent.append({'text': prompt, 'custom': custom, 'sid': session_id, 'attachments': attachments})
        step = script.pop(0)
        if isinstance(step, Exception):
            raise step
        return step

    class FakeHandler(Handler):
        def __init__(self):
            self.out = []
            self._t0 = time.time()

        def _json(self, status, obj):
            self.out.append((status, obj))

    def call(name, args):
        return MG_OPEN_TAG + json.dumps({'name': name, 'arguments': args}) + MG_CLOSE_TAG

    def block_of(message, i, text):
        return '[tool_result %s]\n%s' % (message['tool_calls'][i]['id'], text)

    def echo(m):
        return {'role': 'assistant', 'content': m['content'], 'tool_calls': m.get('tool_calls')}

    def result(m, i, text):
        return {'role': 'tool', 'tool_call_id': m['tool_calls'][i]['id'], 'content': text}

    def turn(messages):
        sent.clear()
        h = FakeHandler()
        h._chat_magpie({'model': 'quick-client', 'messages': messages, 'tools': e2e_raw},
                       '/v1/chat/completions', messages, e2e_tools, 'auto')
        _st, obj = h.out[-1]
        return obj['choices'][0]['message'], obj['choices'][0]['finish_reason'], list(sent)

    reminder = mg_build_tool_preamble(e2e_tools, 'auto', reminder=True)
    sysm = {'role': 'system', 'content': 'SYS PROMPT'}
    u1 = {'role': 'user', 'content': '把弹窗的布局优化一下'}
    saved_sessions = dict(MG_SESSIONS.map)
    saved_store = _STORE_ON['v']
    MG_SESSIONS.map.clear()
    _STORE_ON['v'] = False
    try:
        def passthrough(fn, *args, **kwargs):
            return fn(*args, **kwargs)

        _qp.ask_quick = fake_ask
        _qp.ask_serial = passthrough
        _qp.record_usage = lambda *a, **k: None
        _qp.log = lambda *a, **k: None
        _qp._direct_backend = lambda: False
        script[:] = ['先看文件' + call('read', {'filePath': 'a.ts'})]
        m1, f1, s1 = turn([sysm, u1])
        check('turn 1: new thread sends the full spec + bare question',
              s1[0]['text'].startswith('[Client tool calling]\n')
              and s1[0]['text'].endswith('\n\n' + u1['content'])
              and 'conversation so far' not in s1[0]['text'], repr(s1[0]['text'][-60:]))
        # 客户端 system 文本由 build_user_message 里的 setInstructions 追加（前面已单测），
        # 这里传给 ask_quick 的 custom 只是上游的 customPrompt 三段原文。
        check('turn 1: the calling-context custom prompt is verbatim',
              s1[0]['custom'] == custom_full, repr((s1[0]['custom'] or '')[-120:]))
        check('turn 1: the block becomes a tool call and leaves the visible text',
              f1 == 'tool_calls' and [x['function']['name'] for x in m1['tool_calls']] == ['read']
              and json.loads(m1['tool_calls'][0]['function']['arguments']) == {'filePath': 'a.ts'}
              and m1['content'] == '先看文件')
        t1 = s1[0]['sid']
        a1, r1 = echo(m1), result(m1, 0, 'r1')
        script[:] = ['看完了。' + call('read', {'filePath': 'b.ts'})]
        m2, f2, s2 = turn([sysm, u1, a1, r1])
        check('turn 2: same thread, only a reminder + the new tool result',
              s2[0]['sid'] == t1 and s2[0]['text'] == reminder + '\n\n' + block_of(m1, 0, 'r1'),
              repr(s2[0]['text'][:160]))
        # 连着几个提醒轮之后必须重锚（上游默认 6 轮）
        hist = [sysm, u1, a1, r1, echo(m2), result(m2, 0, 'r2')]
        last = m2
        reanchored = False
        for n in range(3, 9):
            script[:] = ['第 %d 次\n' % n + call('read', {'filePath': 'p%d.ts' % n})]
            m, _f, s = turn(hist)
            body = block_of(last, 0, 'r%d' % (n - 1))
            head = s[0]['text'][:-len('\n\n' + body)] if s[0]['text'].endswith('\n\n' + body) else ''
            if head.startswith('[Client tool calling]\n') and 'reminder' not in head:
                check('turn %d: the full spec re-anchors after the reminder turns' % n,
                      s[0]['sid'] == t1)
                reanchored = True
            else:
                check('turn %d: reminder + one tool result' % n,
                      s[0]['sid'] == t1 and head == reminder, repr(s[0]['text'][:120]))
            hist += [echo(m), result(m, 0, 'r%d' % n)]
            last = m
        check('a full re-anchor happened within 6 turns', reanchored)
        # 客户端改写了更旧的工具结果：严格哈希断了，按最后一条回复锚定，thread 不变
        fz = list(hist)
        fz[3] = dict(r1, content='（客户端压缩过的旧结果）')
        script[:] = ['第九次\n' + call('read', {'filePath': 'i.ts'})]
        m9, _f9, s9 = turn(fz)
        check('a rewritten old tool result still resumes by the reply anchor',
              s9[0]['sid'] == t1 and s9[0]['text'].endswith('\n\n' + block_of(last, 0, 'r8')))
        # 另一条对话：缓存的 thread 在服务端没了 -> 换新 thread 整段重发一次
        u2 = {'role': 'user', 'content': '另一条对话'}
        script[:] = ['ok' + call('grep', {'q': 'z'})]
        mx, _fx, _sx = turn([sysm, u2])
        hx = [sysm, u2, echo(mx), result(mx, 0, 'r')]
        script[:] = [RuntimeError('WebSocket closed by peer'), '重发成功']
        _m, _f, sr = turn(hx)
        check('a dead reused thread retries once on a fresh thread with the full transcript',
              len(sr) == 2 and sr[1]['sid'] != sr[0]['sid']
              and sr[1]['text'].startswith('[Client tool calling]\n')
              and 'conversation so far' in sr[1]['text'], repr(sr[-1]['text'][:100]))
        # 真实客户端会把中继发出的 note 也累加进 assistant 回显，严格/模糊哈希都断。
        # 这时由 magpie 的 session-keyed fallback 认出同一条对话，thread 不变。
        u3 = {'role': 'user', 'content': '第三条对话'}
        script[:] = ['查' + call('read', {'filePath': 'z.ts'})]
        mz, _fz, sz = turn([sysm, u3])
        polluted = {'role': 'assistant', 'content': '查\n\n> ' + MG_TRUNCATED_NOTE,
                    'tool_calls': mz.get('tool_calls')}
        hz = [sysm, u3, polluted, result(mz, 0, 'z')]
        script[:] = ['查到了']
        _m, _f, sp = turn(hz)
        check('a polluted assistant echo still resumes via the session-keyed fallback',
              len(sp) == 1 and sp[0]['sid'] == sz[0]['sid']
              and sp[0]['text'].startswith('[Client tool calling — reminder]'),
              repr(sp[0]['text'][:120]))

        # ---- 超长文本转云端 txt 附件 & 失败降级 ----
        saved_att = (_qp.upload_attachment, _qp.get_config_async)
        uploaded_txt = []
        fail_txt_upload = {'v': False}

        def mock_cfg_att(sid=None):
            return {'tenant': 'https://example.quick', 'jwt': 'tok', 'url': 'wss://example.quick/ws'}

        def mock_up_att(item, cfg, sid):
            if fail_txt_upload['v']:
                raise RuntimeError('upload down')
            uploaded_txt.append(dict(item))
            return {
                'type': item.get('type') or 'file',
                'name': item['name'],
                'size': len(item['buffer']),
                'mimeType': item['mime'],
                'path': '/data/s3files/u/sessions/%s/workspace/attached_files/%s' % (sid, item['name']),
                'attachmentId': 'att-txt-1',
                'contentSha256': '00',
            }

        try:
            import io as _io_att

            class StreamCapHandler(Handler):
                def __init__(self):
                    self.wfile = _io_att.BytesIO()
                    self._t0 = time.time()
                    self._sse_started = False
                    self.close_connection = False
                    self.seen_mid_stream = 0

                def send_response(self, code, message=None):
                    pass

                def send_header(self, keyword, value):
                    pass

                def end_headers(self):
                    pass

                def _json(self, status, obj):
                    pass

            def stream_turn(messages):
                sent.clear()
                sh = StreamCapHandler()
                sh._chat_magpie({'model': 'quick-client', 'messages': messages,
                                 'tools': e2e_raw, 'stream': True},
                                '/v1/chat/completions', messages, e2e_tools, 'auto')
                return sh.wfile.getvalue().decode('utf-8', 'replace'), list(sent)

            _qp.get_config_async = mock_cfg_att
            _qp.upload_attachment = mock_up_att
            ubig = {'role': 'user', 'content': '分析超长输出'}
            script[:] = ['查一下' + call('read', {'filePath': 'big.log'})]
            mb, _fb, _sb = turn([sysm, ubig])
            big_out = 'LINE_' + ('0123456789abcdef' * 5000)
            script[:] = ['分析完成']
            raw_att, s_att = stream_turn([sysm, ubig, echo(mb), result(mb, 0, big_out)])
            check('magpie offloads >64KB tool output to cloud text/plain attachment',
                  len(uploaded_txt) == 1
                  and uploaded_txt[0]['mime'] == 'text/plain'
                  and uploaded_txt[0]['type'] == 'file'
                  and len(uploaded_txt[0]['buffer']) > 75000
                  and len(s_att[0]['attachments'] or []) == 1
                  and s_att[0]['attachments'][0]['type'] == 'file'
                  and nbytes(s_att[0]['text']) <= 60000
                  and uploaded_txt[0]['name'] in s_att[0]['text']
                  and MG_TRUNCATED_NOTE not in raw_att)

            fail_txt_upload['v'] = True
            script[:] = ['降级完成']
            raw_fb, s_fb = stream_turn([sysm, {'role': 'user', 'content': '长消息\n' + big_out}])
            check('magpie falls back to inline truncation when text attachment upload fails',
                  nbytes(s_fb[0]['text']) <= 60000
                  and not (s_fb[0]['attachments'] or [])
                  and MG_TRUNCATED_NOTE in raw_fb)

            # 工具 schema 较多导致 preamble 降级成紧凑签名时，不应误报「已截断较早内容」
            compact_props = {'arg_%d' % j: {'type': 'string'} for j in range(40)}
            compact_raw = [
                {'type': 'function', 'function': {
                    'name': 'tool_%d' % i,
                    'description': 'Tool %d for testing compact preamble' % i,
                    'parameters': {'type': 'object', 'properties': compact_props},
                }}
                for i in range(45)
            ]
            compact_tools = mg_normalize_tools(compact_raw)
            compact_pre_stats = {'truncated': False}
            mg_fit_preamble(compact_tools, 'auto', 58000, compact_pre_stats)
            sent.clear()
            script[:] = ['收到']
            sh_cmp = StreamCapHandler()
            sh_cmp._chat_magpie({'model': 'quick-client', 'messages': [sysm, {'role': 'user', 'content': '短问题'}],
                                 'tools': compact_raw, 'stream': True},
                                '/v1/chat/completions', [sysm, {'role': 'user', 'content': '短问题'}],
                                compact_tools, 'auto')
            raw_compact = sh_cmp.wfile.getvalue().decode('utf-8', 'replace')
            check('magpie does not emit truncation note when only tool preamble is compacted',
                  compact_pre_stats['truncated']
                  and len(sent) == 1
                  and nbytes(sent[0]['text']) < 40000
                  and 'parameters:' not in sent[0]['text']
                  and MG_TRUNCATED_NOTE not in raw_compact)

            # 旧工具结果被常规压缩到 2KB 但整帧未超 64KB 时，不应误报截断且不上传附件；
            # 真正超 64KB 上传云端附件时，附件内保留完整旧工具结果（不压成 2KB）
            fail_txt_upload['v'] = False
            uploaded_txt.clear()
            stale_call = {'role': 'assistant', 'content': '看下旧文件', 'tool_calls': [
                {'id': 'call_stale_1', 'type': 'function',
                 'function': {'name': 'read', 'arguments': '{"filePath":"old.ts"}'}}]}
            stale_mid = 'STALE_' + ('a' * 3000) + 'STALE_MARKER_MIDDLE' + ('b' * 3000)
            msgs_stale = [
                {'role': 'user', 'content': '先看旧文件'},
                stale_call,
                {'role': 'tool', 'tool_call_id': 'call_stale_1', 'content': stale_mid},
                {'role': 'assistant', 'content': '看完了'},
                {'role': 'user', 'content': '继续改一下'},
            ]
            script[:] = ['继续改']
            raw_stale, s_stale = stream_turn([sysm] + msgs_stale)
            check('magpie does not emit truncation note or upload when only stale tool result is squeezed under 64KB',
                  len(uploaded_txt) == 0
                  and nbytes(s_stale[0]['text']) < 60000
                  and MG_TRUNCATED_NOTE not in raw_stale)

            uploaded_txt.clear()
            fresh_call = {'role': 'assistant', 'content': '再看大文件', 'tool_calls': [
                {'id': 'call_fresh_1', 'type': 'function',
                 'function': {'name': 'read', 'arguments': '{"filePath":"big.ts"}'}}]}
            msgs_overflow = [
                {'role': 'user', 'content': '先看旧文件再看大文件'},
                stale_call,
                {'role': 'tool', 'tool_call_id': 'call_stale_1', 'content': stale_mid},
                {'role': 'assistant', 'content': '看完了旧文件'},
                {'role': 'user', 'content': '再读大文件'},
                fresh_call,
                {'role': 'tool', 'tool_call_id': 'call_fresh_1', 'content': 'FRESH_' + ('z' * 70000)},
            ]
            script[:] = ['分析完成']
            raw_full_hist, s_full_hist = stream_turn([sysm] + msgs_overflow)
            check('magpie preserves full stale tool output in cloud attachment when transcript overflows 64KB',
                  len(uploaded_txt) == 1
                  and 'STALE_MARKER_MIDDLE' in uploaded_txt[0]['buffer'].decode('utf-8')
                  and len(s_full_hist[0]['attachments'] or []) == 1
                  and MG_TRUNCATED_NOTE not in raw_full_hist)
        finally:
            _qp.upload_attachment, _qp.get_config_async = saved_att

        # ---- Phase 2: _chat_magpie 真流式输出 + 安全重试 ----
        import io as _io

        class FakeStreamHandler(Handler):
            def __init__(self):
                self.wfile = _io.BytesIO()
                self._t0 = time.time()
                self._sse_started = False
                self.close_connection = False
                self.seen_mid_stream = 0

            def send_response(self, code, message=None):
                pass

            def send_header(self, keyword, value):
                pass

            def end_headers(self):
                pass

        def sse_events_of(raw_bytes):
            evs = []
            for line in raw_bytes.decode('utf-8').splitlines():
                if line.startswith('data: ') and line != 'data: [DONE]':
                    evs.append(json.loads(line[6:]))
            return evs

        stream_steps = []

        def fake_stream_ask(prompt, on_delta=None, attachments=None, session_id=None, attempt=0,
                            agent_mode='', custom='', system=None, salvage=None):
            sent.append({'text': prompt, 'custom': custom, 'sid': session_id})
            step = stream_steps.pop(0)
            if isinstance(step, Exception):
                raise step
            if on_delta and isinstance(step, list):
                for ch in step:
                    on_delta(ch)
                hs_cur = getattr(fake_stream_ask, 'handler', None)
                if hs_cur is not None:
                    hs_cur.seen_mid_stream = len(hs_cur.wfile.getvalue())
                return ''.join(step)
            return step

        _qp.ask_quick = fake_stream_ask
        hs1 = FakeStreamHandler()
        fake_stream_ask.handler = hs1
        u_st = {'role': 'user', 'content': '流式测试'}
        tc_full = call('read', {'filePath': 's.ts'})
        stream_steps[:] = [['先看', '看 ', tc_full[:8], tc_full[8:]]]
        hs1._chat_magpie({'model': 'quick-client', 'stream': True, 'messages': [sysm, u_st], 'tools': e2e_raw},
                         '/v1/chat/completions', [sysm, u_st], e2e_tools, 'auto')
        evs1 = sse_events_of(hs1.wfile.getvalue())
        txt1 = ''.join((e['choices'][0].get('delta') or {}).get('content', '') for e in evs1)
        tcs1 = [tc for e in evs1 for tc in ((e['choices'][0].get('delta') or {}).get('tool_calls') or [])]
        check('magpie stream emits text before ask_quick finishes without leaking tool_call',
              hs1.seen_mid_stream > 0 and txt1 == '先看看 ' and MG_OPEN_TAG not in txt1
              and len(tcs1) == 1 and tcs1[0]['function']['name'] == 'read'
              and evs1[-1]['choices'][0]['finish_reason'] == 'tool_calls')

        # 复用 thread 未吐字前报错 -> 仍可安全切新 thread 重试
        m_st = {'role': 'assistant', 'content': txt1, 'tool_calls': [
            {'id': tcs1[0]['id'], 'type': 'function', 'function': tcs1[0]['function']}]}
        hs2 = FakeStreamHandler()
        fake_stream_ask.handler = hs2
        sent.clear()
        stream_steps[:] = [RuntimeError('WebSocket closed by peer'), ['重试', '成功']]
        hist_st = [sysm, u_st, m_st, result(m_st, 0, 'ok')]
        hs2._chat_magpie({'model': 'quick-client', 'stream': True, 'messages': hist_st, 'tools': e2e_raw},
                         '/v1/chat/completions', hist_st, e2e_tools, 'auto')
        evs2 = sse_events_of(hs2.wfile.getvalue())
        txt2 = ''.join((e['choices'][0].get('delta') or {}).get('content', '') for e in evs2)
        check('magpie stream retries on fresh thread when error occurs before any text is sent',
              len(sent) == 2 and sent[1]['sid'] != sent[0]['sid'] and txt2 == '重试成功')

        # 上游只回 text_complete（无 on_delta）时仍正常输出
        hs3 = FakeStreamHandler()
        fake_stream_ask.handler = hs3
        stream_steps[:] = ['整段返回']
        hs3._chat_magpie({'model': 'quick-client', 'stream': True, 'messages': [sysm, {'role': 'user', 'content': '非delta'}], 'tools': e2e_raw},
                         '/v1/chat/completions', [sysm, {'role': 'user', 'content': '非delta'}], e2e_tools, 'auto')
        evs3 = sse_events_of(hs3.wfile.getvalue())
        txt3 = ''.join((e['choices'][0].get('delta') or {}).get('content', '') for e in evs3)
        check('magpie stream handles text_complete-only upstream', txt3 == '整段返回')

        # thinking_delta -> reasoning_content 实时流式转发（不混入正文或工具）
        hs4 = FakeStreamHandler()

        def fake_reason_ask(prompt, on_delta=None, attachments=None, session_id=None, attempt=0,
                            agent_mode='', custom='', system=None, salvage=None):
            _qp._TL.active = True
            rcb = getattr(_qp._TL, 'on_reasoning', None)
            if callable(rcb):
                rcb('思考中')
            if on_delta:
                on_delta('正文')
            return '正文'

        _qp.ask_quick = fake_reason_ask
        hs4._chat_magpie({'model': 'quick-client', 'stream': True, 'messages': [sysm, {'role': 'user', 'content': '推理测试'}], 'tools': e2e_raw},
                         '/v1/chat/completions', [sysm, {'role': 'user', 'content': '推理测试'}], e2e_tools, 'auto')
        evs4 = sse_events_of(hs4.wfile.getvalue())
        r_idx = next((i for i, e in enumerate(evs4) if (e['choices'][0].get('delta') or {}).get('reasoning_content') == '思考中'), -1)
        c_idx = next((i for i, e in enumerate(evs4) if (e['choices'][0].get('delta') or {}).get('content') == '正文'), -1)
        check('magpie stream forwards thinking_delta as reasoning_content before content',
              0 <= r_idx < c_idx)

        # ---- 图片云端上传（DLP + qbs-event path + inline_attachment）与 _agent_mode_for ----
        import qr_common as _cm
        check('parse_uploaded_path reads nested api_response json',
              _cm.parse_uploaded_path(json.dumps({
                  'eventResponse': {'invokeAgentResponse': json.dumps({
                      'api_response': json.dumps({'status': 200, 'body': json.dumps({'files': [{'path': '/data/s3files/a.png'}]})})
                  })}
              })) == '/data/s3files/a.png')
        bad_status_err = False
        try:
            _cm.parse_uploaded_path(json.dumps({
                'eventResponse': {'invokeAgentResponse': {'api_response': {'status': 500, 'body': {}}}}
            }))
        except RuntimeError:
            bad_status_err = True
        check('parse_uploaded_path raises on non-2xx api_response status', bad_status_err)

        saved_http = (_cm.http_post, _cm.http_get)
        http_calls = []
        dlp_polls = [
            {'status': 200, 'body': '{"dlpJobStatus":"IN_PROGRESS"}'},
            {'status': 200, 'body': '{"dlpJobStatus":"COMPLETED","policyAction":"ALLOW"}'},
        ]

        def fake_post(url, body, headers, cfg, timeout=60):
            http_calls.append(('POST', url, body, headers))
            if 'upload-attachment' in url:
                if cfg.get('jwt') == 'expired-tok':
                    return {'status': 401, 'body': '{"Message":"Token verification failed"}'}
                return {'status': 200, 'body': '{"attachmentId":"11111111-2222-3333-4444-555555555555"}'}
            return {'status': 200, 'body': json.dumps({'eventResponse': {'invokeAgentResponse': {
                'api_response': {'status': 200, 'body': {'path': '/data/s3files/u/img.png'}}
            }}})}

        def fake_get(url, headers, cfg, timeout=30):
            http_calls.append(('GET', url, headers))
            return dlp_polls.pop(0)

        try:
            _cm.http_post = fake_post
            _cm.http_get = fake_get
            up_att = _cm.upload_attachment(
                {'name': 'a.png', 'mime': 'image/png', 'buffer': b'PNGDATA'},
                {'tenant': 'https://example.quick', 'jwt': 'tok', 'url': 'wss://example.quick/ws'},
                'sid-123')
            qbs_body = json.loads(http_calls[-1][2])['eventBody']['invokeAgent']
            check('upload_attachment completes 4-step flow and returns cloud path',
                  len(http_calls) == 4
                  and up_att['path'] == '/data/s3files/u/img.png'
                  and up_att['type'] == 'image'
                  and bool(qbs_body.get('outpostId'))
                  and bool(qbs_body.get('workingSessionId')))
            dlp_polls.append({'status': 200, 'body': '{"dlpJobStatus":"COMPLETED","policyAction":"ALLOW"}'})
            up_txt = _cm.upload_attachment(
                {'name': 'ctx.txt', 'mime': 'text/plain', 'type': 'file', 'buffer': b'TEXTDATA'},
                {'tenant': 'https://example.quick', 'jwt': 'tok', 'url': 'wss://example.quick/ws'},
                'sid-123')
            check('upload_attachment returns type=file for text/plain',
                  up_txt['type'] == 'file'
                  and up_txt['mimeType'] == 'text/plain'
                  and up_txt['path'] == '/data/s3files/u/img.png')
            dlp_polls.append({'status': 200, 'body': '{"dlpJobStatus":"COMPLETED","policyAction":"ALLOW"}'})
            cfg_401 = {'tenant': 'https://example.quick', 'jwt': 'expired-tok', 'url': 'wss://example.quick/ws'}
            up_retry = _cm.upload_attachment(
                {'name': 'retry.png', 'mime': 'image/png', 'buffer': b'PNGDATA'},
                cfg_401,
                'sid-123',
                on_401=lambda: 'fresh-tok')
            check('upload_attachment retries on HTTP 401 with refreshed token',
                  up_retry['path'] == '/data/s3files/u/img.png' and cfg_401['jwt'] == 'fresh-tok')
        finally:
            _cm.http_post, _cm.http_get = saved_http

        import qr_auth as _qa
        saved_qa = (dict(_qa.LAST_GOOD_CFG), dict(_qa._TOKEN_SEEN), _qa.AUTO_TOKEN,
                    _qa.read_if_exists, _qa._cred_json, _qa._fresh_token)
        try:
            _qa.LAST_GOOD_CFG.clear()
            _qa.LAST_GOOD_CFG.update({'tenant': '', 'wsPath': '', 'jwt': '', 'jwtFromCred': False})
            _qa._TOKEN_SEEN.clear()
            _qa.AUTO_TOKEN = True
            _qa.read_if_exists = lambda _p: ''
            _qa._cred_json = lambda: {'tenant_url': 'https://example.quick'}
            tok_seq = iter(['tok-v1', 'tok-v2'])
            _qa._fresh_token = lambda force=False: next(tok_seq)
            c1 = _qa.get_config('sid-a')
            c2 = _qa.get_config('sid-b')
            check('get_config keeps bearer jwt synced across LAST_GOOD_CFG credential refreshes',
                  c1['jwt'] == 'tok-v1' and c1['token'] == 'tok-v1'
                  and c2['jwt'] == 'tok-v2' and c2['token'] == 'tok-v2')
        finally:
            _qa.LAST_GOOD_CFG.clear()
            _qa.LAST_GOOD_CFG.update(saved_qa[0])
            _qa._TOKEN_SEEN.clear()
            _qa._TOKEN_SEEN.update(saved_qa[1])
            _qa.AUTO_TOKEN, _qa.read_if_exists, _qa._cred_json, _qa._fresh_token = saved_qa[2:]

        inl = _cm.inline_attachment({'name': 's.png', 'mime': 'image/png', 'buffer': b'abc'})
        check('inline_attachment encodes base64 data',
              inl['data'] == base64.b64encode(b'abc').decode('ascii') and inl['mimeType'] == 'image/png')

        old_am = os.environ.get('QUICK_AGENT_MODE')
        try:
            os.environ.pop('QUICK_AGENT_MODE', None)
            check('_agent_mode_for normalizes case, aliases balance->balanced, and defaults quick-client to smart',
                  _qp._agent_mode_for({'model': 'smart'}) == 'smart'
                  and _qp._agent_mode_for({'model': 'Smart'}) == 'smart'
                  and _qp._agent_mode_for({'model': 'balanced'}) == 'balanced'
                  and _qp._agent_mode_for({'model': 'Balanced'}) == 'balanced'
                  and _qp._agent_mode_for({'model': 'balance'}) == 'balanced'
                  and _qp._agent_mode_for({'model': 'Fast'}) == 'fast'
                  and _qp._agent_mode_for({'model': 'quick-client'}) == 'smart')
            os.environ['QUICK_AGENT_MODE'] = 'Balance'
            check('_agent_mode_for normalizes QUICK_AGENT_MODE env fallback',
                  _qp._agent_mode_for({'model': 'quick-client'}) == 'balanced')
            check('build_user_message normalizes agent_mode casing and balance alias',
                  build_user_message('hi', {'url': 'wss://x/?workingSessionId=s'}, 's', [], 'Balanced')['payload']['agent_mode'] == 'balanced'
                  and build_user_message('hi', {'url': 'wss://x/?workingSessionId=s'}, 's', [], 'balance')['payload']['agent_mode'] == 'balanced')
        finally:
            if old_am is not None:
                os.environ['QUICK_AGENT_MODE'] = old_am
            else:
                os.environ.pop('QUICK_AGENT_MODE', None)

        # ---- 客户端断开联动 stop_generation ----
        class BrokenWFile:
            def write(self, _data):
                raise BrokenPipeError('client closed')

            def flush(self):
                pass

        class BrokenStreamHandler(Handler):
            def __init__(self):
                self.wfile = BrokenWFile()
                self._t0 = time.time()
                self._sse_started = False
                self._client_gone = False
                self.close_connection = False

            def send_response(self, code, message=None):
                pass

            def send_header(self, keyword, value):
                pass

            def end_headers(self):
                pass

        hb = BrokenStreamHandler()
        disc_calls = [0]

        def fake_disc_ask(prompt, on_delta=None, attachments=None, session_id=None, attempt=0,
                          agent_mode='', custom='', system=None, salvage=None):
            disc_calls[0] += 1
            on_delta('这句发不出去')
            return '这句发不出去'

        _qp.ask_quick = fake_disc_ask
        got_disc = False
        try:
            hb._chat_magpie({'model': 'quick-client', 'stream': True,
                              'messages': [sysm, {'role': 'user', 'content': '断连测试'}], 'tools': e2e_raw},
                             '/v1/chat/completions', [sysm, {'role': 'user', 'content': '断连测试'}],
                             e2e_tools, 'auto')
        except _qp.ClientDisconnected:
            got_disc = True
        check('client disconnect raises ClientDisconnected without retrying',
              got_disc and disc_calls[0] == 1)

        import qr_ws as _qws
        stopped = []

        class MockWS:
            def __init__(self):
                self.sock = None

            def connect(self):
                pass

            def send(self, _data, opcode=2):
                pass

            def recv_message(self):
                return encode_input({'type': 'text_delta', 'payload': {'delta': 'hi'}}).encode('utf-8')

            def close(self):
                pass

        # 用 fake WS 验证 ask_quick 收到 ClientDisconnected 时会发 stop_generation
        _qws_saved = (_qws.WSClient, _qws.get_config_async, _qws._stop_turn, _qws._warm_take, _qws._warm_put, _qws._warm_drop, _qws.PING_INTERVAL_S)
        try:
            class FakeWS(MockWS):
                def __init__(self, url, timeout_s):
                    super().__init__()
                    self._frames = [
                        b'{"payload":"' + base64.b64encode(b'{"type":"session_established","payload":{}}') + b'"}',
                        b'{"payload":"' + base64.b64encode(b'{"type":"text_delta","payload":{"delta":"hi"}}') + b'"}',
                    ]

                def recv_message(self):
                    return self._frames.pop(0)

            _qws.WSClient = FakeWS
            _qws.get_config_async = lambda sid=None: {'url': 'wss://h/s?token=t', 'jwt': '', 'token': 't', 'tenant': 'https://h'}
            _qws._stop_turn = lambda ws, sid: stopped.append(sid)
            _qws._warm_take = lambda cfg, sid: None
            _qws._warm_put = lambda cfg, sid, ws: None
            _qws._warm_drop = lambda sid=None: None

            def abort_on_delta(_d):
                raise _qws.ClientDisconnected('bye')

            ask_disc = False
            try:
                _qws.ask_quick('hello', on_delta=abort_on_delta, session_id='sid-abort-1')
            except _qws.ClientDisconnected:
                ask_disc = True
            check('ask_quick sends stop_generation on ClientDisconnected',
                  ask_disc and stopped == ['sid-abort-1'])

            # 验证长耗时等待期间定时发送 ping 心跳帧
            sent_frames = []
            _qws.PING_INTERVAL_S = 0.02

            class PingFakeWS(MockWS):
                def __init__(self, url, timeout_s):
                    super().__init__()
                    self._frames = [
                        (0.0, b'{"payload":"' + base64.b64encode(b'{"type":"session_established","payload":{}}') + b'"}'),
                        (0.03, b'{"payload":"' + base64.b64encode(b'{"type":"thinking_delta","payload":{"delta":"... "}}') + b'"}'),
                        (0.0, b'{"payload":"' + base64.b64encode(b'{"type":"text_complete","payload":{"text":"ok"}}') + b'"}'),
                    ]

                def send(self, data, opcode=2):
                    sent_frames.append(data)

                def recv_message(self):
                    delay, frame = self._frames.pop(0)
                    if delay > 0:
                        time.sleep(delay)
                    return frame

            _qws.WSClient = PingFakeWS
            ping_ans = _qws.ask_quick('hello', session_id='sid-ping-1')
            decoded_sent = [
                json.loads(base64.b64decode(json.loads(f)['payload']['payload']).decode('utf-8'))
                for f in sent_frames
            ]
            ping_frames = [x for x in decoded_sent if x.get('type') == 'ping']
            check('ask_quick sends periodic ping keepalive frame',
                  ping_ans == 'ok'
                  and len(ping_frames) >= 1
                  and isinstance((ping_frames[0].get('payload') or {}).get('timestamp'), int))

            # 验证上游 error 帧（如 IDLE_TIMEOUT）会直接抛出明确错误而不是静默空回复
            class ErrFakeWS(MockWS):
                def __init__(self, url, timeout_s):
                    super().__init__()
                    err_raw = b'{"type":"error","code":"IDLE_TIMEOUT","message":"Client sent no frames for >95 seconds"}'
                    self._frames = [
                        b'{"payload":"' + base64.b64encode(b'{"type":"session_established","payload":{}}') + b'"}',
                        b'{"payload":"' + base64.b64encode(err_raw) + b'"}',
                    ]

                def recv_message(self):
                    return self._frames.pop(0)

            _qws.WSClient = ErrFakeWS
            raised_err = None
            try:
                _qws.ask_quick('hello', session_id='sid-err-1')
            except Exception as ex:
                raised_err = ex
            check('ask_quick surfaces upstream error instead of empty answer',
                  isinstance(raised_err, RuntimeError)
                  and 'IDLE_TIMEOUT' in str(raised_err)
                  and '95 seconds' in str(raised_err)
                  and _qp._mg_no_fresh_retry(raised_err))

            # 验证云端附件路径上的 read 不会被 salvage 误抢救为客户端工具调用
            _salv_calls = []
            salvage_cfg = {
                'canon': lambda n: n if n in ('read', 'bash') else None,
                'calls': _salv_calls,
                'pending': set(),
                'ids': set(),
            }
            stopped.clear()

            class SalvageAttFakeWS(MockWS):
                def __init__(self, url, timeout_s):
                    super().__init__()
                    t_start = json.dumps({'type': 'tool_start', 'payload': {'tool_id': 'ts1', 'tool_name': 'read'}}).encode()
                    t_args = json.dumps({'type': 'tool_arguments', 'payload': {
                        'tool_id': 'ts1', 'tool_name': 'read',
                        'arguments': {'filePath': '/data/s3files/u/sessions/s1/workspace/attached_files/context-abc.txt'},
                    }}).encode()
                    t_res = json.dumps({'type': 'tool_result', 'payload': {'tool_id': 'ts1', 'content': 'ok'}}).encode()
                    t_done = json.dumps({'type': 'text_complete', 'payload': {'text': 'done'}}).encode()
                    self._frames = [
                        b'{"payload":"' + base64.b64encode(b'{"type":"session_established","payload":{}}') + b'"}',
                        b'{"payload":"' + base64.b64encode(t_start) + b'"}',
                        b'{"payload":"' + base64.b64encode(t_args) + b'"}',
                        b'{"payload":"' + base64.b64encode(t_res) + b'"}',
                        b'{"payload":"' + base64.b64encode(t_done) + b'"}',
                    ]

                def recv_message(self):
                    return self._frames.pop(0)

            _qws.WSClient = SalvageAttFakeWS
            _qws.PING_INTERVAL_S = 25.0
            salv_ans = _qws.ask_quick('read attached', session_id='sid-salv-att', salvage=salvage_cfg)
            check('salvage ignores Quick internal reads of cloud /attached_files/',
                  salv_ans == 'done' and _salv_calls == [] and stopped == [])
        finally:
            (_qws.WSClient, _qws.get_config_async, _qws._stop_turn,
             _qws._warm_take, _qws._warm_put, _qws._warm_drop, _qws.PING_INTERVAL_S) = _qws_saved

        # ---- resolved_model 与 cache_read/write_tokens 统计 ----
        import tempfile as _tf
        with _tf.TemporaryDirectory() as td:
            saved_st = (_qp.STATS_FILE, _qp.REQUEST_LOG, dict(_qp.STATS), list(_qp._REQ_RING), _qp._REQ_LOADED['v'], _qp.record_usage)
            try:
                _qp.STATS_FILE = os.path.join(td, 'stats.json')
                _qp.REQUEST_LOG = os.path.join(td, 'req.jsonl')
                _qp._REQ_RING.clear()
                _qp._REQ_LOADED['v'] = True
                # 临时恢复真实 record_usage 来测试
                import importlib
                orig_ru = saved.get('record_usage') or _qp.record_usage
                orig_ru(120, 30, 'smart', 'delta', '/v1/chat/completions', 200, 500,
                        usage={'resolved_model_id': 'us.anthropic.claude-sonnet-5',
                               'cache_read_tokens': 80000, 'cache_write_tokens': 20000})
                check('record_usage tracks resolved_model and cache tokens',
                      _qp.STATS['resolved_model'] == 'us.anthropic.claude-sonnet-5'
                      and _qp.STATS['cache_read_tokens'] >= 80000
                      and _qp._REQ_RING[-1]['cache_read_tokens'] == 80000
                      and _qp._REQ_RING[-1]['resolved_model'] == 'us.anthropic.claude-sonnet-5')

                # ── slim_tool_result & Magpie tool_slimmer ──
                read_sample = ('    def foo():\n\n\n\n    pass  \n'
                               + '    x = 1\n' * 10
                               + '    long = "' + ('a' * 1500) + '"\n')
                check('slim_tool_result preserves read code verbatim',
                      slim_tool_result('read', read_sample) == read_sample)

                bash_sample = '\x1b[32mOK\x1b[0m   \r\n' + ('WARN duplicate line entry from build step   \r\n' * 60)
                slimmed_bash = slim_tool_result('bash', bash_sample)
                check('slim_tool_result slims bash ANSI, trailing spaces and repeats',
                      '\x1b[' not in slimmed_bash
                      and '\r' not in slimmed_bash
                      and '   \n' not in slimmed_bash
                      and '共重复 60 次' in slimmed_bash)

                meta_map = {'call_r': {'name': 'read'}, 'call_b': {'name': 'bash'}}
                delta_msgs = [
                    {'role': 'tool', 'tool_call_id': 'call_r', 'content': read_sample},
                    {'role': 'tool', 'tool_call_id': 'call_b', 'content': bash_sample},
                ]
                rendered_delta = mg_render_delta(
                    delta_msgs,
                    tool_slimmer=lambda mm, b: slim_tool_result(
                        mm.get('name') or (meta_map.get(mm.get('tool_call_id') or '') or {}).get('name') or '', b
                    ),
                )
                check('mg_render_delta applies tool_slimmer to bash but keeps read verbatim',
                      read_sample in rendered_delta
                      and '共重复 60 次' in rendered_delta
                      and '\x1b[' not in rendered_delta)
            finally:
                _qp.STATS_FILE, _qp.REQUEST_LOG = saved_st[0], saved_st[1]
                _qp.STATS.clear()
                _qp.STATS.update(saved_st[2])
                _qp._REQ_RING.clear()
                _qp._REQ_RING.extend(saved_st[3])
                _qp._REQ_LOADED['v'] = saved_st[4]
                _qp.record_usage = saved_st[5]
    finally:
        for k, v in saved.items():
            setattr(_qp, k, v)
        MG_SESSIONS.map.clear()
        MG_SESSIONS.map.update(saved_sessions)
        _STORE_ON['v'] = saved_store

    check('encode/decode roundtrip',
          decode_output(encode_input({'type': 'text_delta', 'payload': {'delta': 'hi'}}).encode('utf-8'))
          == {'type': 'text_delta', 'payload': {'delta': 'hi'}})

    # ---- 令牌塞进 query 前必须 percent-encode ----
    # Quick 的 access token 里含 `+` `/` `:`。直接拼进 URL 的话，服务端按表单规则
    # 解码会把 `+` 变成空格，令牌只差一个字符 → 握手 401（真机踩过）。
    from urllib.parse import unquote_plus
    tok = 'aoaAAAA:x+y/z='
    ok_url = 'wss://h/s?surfaceType=Q&token=' + quote(tok, safe='') + '&outpostId=1'
    check('encoded token survives the query string', _qs(ok_url, 'token') == tok,
          _qs(ok_url, 'token'))
    raw = 'wss://h/s?token=' + tok
    check('a raw token gets mangled by the server (+ becomes a space)',
          unquote_plus(raw.split('token=', 1)[1]) != tok)

    # ---- 增量发送：前缀对得上只发新增，对不上就换线程，绝不重复灌 ----
    saved_state = dict(_STATE)
    _STORE_ON['v'] = False
    try:
        if DELTA_ON:
            with _STATE_LOCK:
                _STATE['items'] = {}
                _STATE['last'] = '11111111-2222-3333-4444-555555555555'
            m, d, s = plan_send('SYS\n\nhello world', 'SYS')
            check('first send is the full history', m == 'full' and 'hello world' in d)
            commit_send(s, 'SYS\n\nhello world', 'SYS')
            m, d, s = plan_send('SYS\n\nhello world\n[tool] more', 'SYS')
            check('appended history sends only the new part',
                  m == 'delta' and d == '\n[tool] more', '%s / %r' % (m, d))
            m, d, s2 = plan_send('SYS\n\nhello WORLD\n[tool] more', 'SYS')
            check('rewritten history opens a new thread', m == 'reset' and s2 != s)
            commit_send(s2, 'SYS\n\nhello WORLD\n[tool] more', 'SYS')
            m, d, _s = plan_send('SYS\n\nhello WORLD\n[tool] more\nnew line', 'SYS')
            check('after a reset, deltas resume', m == 'delta' and d == '\nnew line')
            # 生成标题那种旁路请求：完全不同的开头，必须落到自己的 thread 上
            m, d, s3 = plan_send('Write a title for this task', 'Write a title for this task')
            check('a side request gets its own thread',
                  m == 'full' and s3 not in (s, s2))
            commit_send(s3, 'Write a title for this task', 'Write a title for this task')
            m, d, _s = plan_send('SYS\n\nhello WORLD\n[tool] more\nnew line\nmore', 'SYS')
            check('a side request did not disturb the main thread',
                  m == 'delta' and d == '\nnew line\nmore')
            check('no state was written to disk by the selftest',
                  not os.path.exists(_state_path()) or
                  json.load(open(_state_path(), encoding='utf-8')).get('last') != _STATE['last'])
    finally:
        with _STATE_LOCK:
            _STATE.clear()
            _STATE.update(saved_state)
        _STORE_ON['v'] = True

    # ---- _ws_xor 掩码加解密往返 ----
    mask4 = b'\x12\x34\x56\x78'
    for nlen in (0, 1, 3, 4, 5, 1025, 65536):
        raw_b = bytes((i * 31) & 0xFF for i in range(nlen))
        enc_b = _qp._ws_xor(raw_b, mask4)
        check('_ws_xor roundtrip len=%d' % nlen,
              len(enc_b) == nlen and _qp._ws_xor(enc_b, mask4) == raw_b)

    # ---- qr_protocols 协议翻译（图片、工具调用、路径模型）----
    import qr_protocols as _proto
    ant_in = _proto.anthropic_to_openai({
        'model': 'claude',
        'stream': True,
        'messages': [{
            'role': 'user',
            'content': [
                {'type': 'text', 'text': '看图'},
                {'type': 'image', 'source': {'type': 'base64', 'media_type': 'image/png', 'data': 'AAAA'}},
                {'type': 'image', 'source': {'type': 'url', 'url': 'https://example.com/x.png'}},
            ],
        }],
    })
    ant_parts = ant_in['messages'][0]['content']
    check('anthropic preserves image parts',
          isinstance(ant_parts, list) and len(ant_parts) == 3
          and ant_parts[1]['image_url']['url'] == 'data:image/png;base64,AAAA'
          and ant_parts[2]['image_url']['url'] == 'https://example.com/x.png')

    gem_in = _proto.gemini_to_openai({
        'systemInstruction': {'parts': [{'text': 'SYSTEM GEMINI'}]},
        'contents': [{
            'role': 'user',
            'parts': [
                {'text': '图在哪'},
                {'inlineData': {'mimeType': 'image/jpeg', 'data': 'BBBB'}},
                {'inline_data': {'mime_type': 'image/png', 'data': 'CCCC'}},
            ],
        }, {
            'role': 'model',
            'parts': [{'functionCall': {'name': 'read', 'args': {'filePath': 'a.py'}}}],
        }, {
            'role': 'user',
            'parts': [{'functionResponse': {'name': 'read', 'response': {'ok': True}}}],
        }],
    })
    check('gemini systemInstruction dict extracted',
          gem_in['messages'][0] == {'role': 'system', 'content': 'SYSTEM GEMINI'})
    check('gemini preserves inlineData and inline_data images',
          isinstance(gem_in['messages'][1]['content'], list)
          and len(gem_in['messages'][1]['content']) == 3)
    check('gemini converts functionCall and functionResponse',
          gem_in['messages'][2]['tool_calls'][0]['function']['name'] == 'read'
          and gem_in['messages'][3]['role'] == 'tool')
    check('gemini_model_from_path extracts model',
          _proto.gemini_model_from_path('/v1beta/models/gemini-2.5-pro:streamGenerateContent') == 'gemini-2.5-pro')

    resp_in = _proto.responses_to_openai({
        'input': [
            {'role': 'user', 'content': [
                {'type': 'input_text', 'text': '看这张'},
                {'type': 'input_image', 'image_url': 'https://example.com/r.png'},
            ]},
            {'type': 'function_call', 'call_id': 'fc_1', 'name': 'read', 'arguments': '{"filePath":"x.py"}'},
            {'type': 'function_call_output', 'call_id': 'fc_1', 'output': 'done'},
        ],
    })
    check('responses preserves input_image + function_call + output',
          isinstance(resp_in['messages'][0]['content'], list)
          and resp_in['messages'][1]['role'] == 'assistant'
          and resp_in['messages'][1]['tool_calls'][0]['id'] == 'fc_1'
          and resp_in['messages'][2] == {'role': 'tool', 'tool_call_id': 'fc_1', 'content': 'done'})

    # ---- qr_agents.patch_jsonc 兼容尾逗号和 // 注释 ----
    import qr_agents as _agents
    jsonc_src = (
        '{\n'
        '  // "kilocode.apiBaseUrl": "http://commented-out/v1",\n'
        '  "kilocode.apiProvider": "openai", // trailing comment\n'
        '  "editor.tabSize": 2,\n'
        '}\n'
    )
    patched = _agents.patch_jsonc(jsonc_src, {
        'kilocode.apiProvider': 'openai',
        'kilocode.apiBaseUrl': 'http://127.0.0.1:8767/v1',
        'kilocode.apiModelId': 'smart',
    })
    stripped_lines = [_agents._split_line_comment(ln)[0] for ln in patched.splitlines()]
    parsed_jsonc = json.loads('\n'.join(stripped_lines))
    check('patch_jsonc keeps valid json + ignores commented key',
          parsed_jsonc.get('kilocode.apiBaseUrl') == 'http://127.0.0.1:8767/v1'
          and parsed_jsonc.get('kilocode.apiModelId') == 'smart'
          and 'commented-out' in patched)

    # ---- qr_providers 临时目录 save/load ----
    import tempfile
    import qr_providers as _prov
    old_prov_file = _prov.FILE
    with tempfile.TemporaryDirectory() as td:
        try:
            _prov.FILE = os.path.join(td, 'providers.json')
            with _prov._CACHE_LOCK:
                _prov._CACHE['sig'] = None
                _prov._CACHE['data'] = None
            _prov.save({'default': 'ds', 'providers': [
                {'id': 'ds', 'type': 'openai', 'base_url': 'https://api.deepseek.com/v1', 'key': 'sk-1'}
            ]})
            got_p, got_m = _prov.resolve('ds/deepseek-chat')
            check('qr_providers save/load/resolve roundtrip',
                  got_p is not None and got_p.get('key') == 'sk-1' and got_m == 'deepseek-chat')
            import qr_adapters as _qa_adp
            adp_ids = [a.id for a in _qa_adp.list_adapters()]
            det_map = _qa_adp.detect_all()
            check('qr_adapters registers quick and detect_all returns status',
                  'quick' in adp_ids
                  and isinstance(det_map.get('quick', {}).get('ready'), bool)
                  and bool(det_map.get('quick', {}).get('status')))
            _prov.save({'default': 'quick', 'providers': [
                {'id': 'quick', 'type': 'quick'},
                {'id': 'ds', 'type': 'openai', 'base_url': 'https://api.deepseek.com/v1', 'key': 'sk-1'},
                {'id': 'openrouter', 'type': 'openai', 'base_url': 'https://openrouter.ai/api/v1',
                 'key': 'sk-or', 'models': ['anthropic/claude-sonnet-4']},
            ]})
            p_idle, m_idle = _prov.resolve('ds/deepseek-chat')
            _prov.save({'default': 'openrouter', 'providers': _prov.load()['providers']})
            p_or, m_or = _prov.resolve('anthropic/claude-sonnet-4')
            check('qr_providers strict single-active routing & slash model preservation',
                  p_idle is None and m_idle == 'ds/deepseek-chat'
                  and p_or is not None and p_or.get('id') == 'openrouter'
                  and m_or == 'anthropic/claude-sonnet-4')
            import qr_ui as _qui
            _prov.save({'default': 'quick', 'providers': [{'id': 'quick', 'type': 'quick'}]})
            added = _qui.STATE.add_provider({
                'id': 'ds', 'type': 'openai', 'base_url': 'https://api.deepseek.com/v1',
                'key': 'sk-1, sk-2', 'models': ['deepseek-chat'],
            })
            pub = _qui.STATE.providers_public()
            ds_pub = next((x for x in pub['providers'] if x['id'] == 'ds'), {})
            qk_pub = next((x for x in pub['providers'] if x['id'] == 'quick'), {})
            _qui.STATE.add_provider({
                'id': 'ds', 'type': 'openai', 'base_url': 'https://api.deepseek.com/v1',
                'key': '', 'models': ['deepseek-chat', 'deepseek-reasoner'],
            })
            _qui.STATE.set_default_provider('ds')
            after_def = _prov.load()
            _qui.STATE.del_provider('ds')
            after_del = _prov.load()
            check('qr_ui provider multi-key split, mask, preserve on edit, detect, and default fallback',
                  len(added.get('accounts') or []) == 2
                  and ds_pub.get('key_count') == 2
                  and not ds_pub.get('key')
                  and all(not a.get('key') for a in ds_pub.get('accounts') or [])
                  and isinstance((qk_pub.get('detect') or {}).get('ready'), bool)
                  and after_def.get('default') == 'ds'
                  and len(next(x for x in after_def['providers'] if x['id'] == 'ds').get('accounts') or []) == 2
                  and after_del.get('default') == 'quick')
        finally:
            _prov.FILE = old_prov_file
            with _prov._CACHE_LOCK:
                _prov._CACHE['sig'] = None
                _prov._CACHE['data'] = None

    # ---- 多协议内部直派（无 HTTP 环回，流式不再 JSONDecodeError）----
    import io
    saved_p = {k: getattr(_qp, k) for k in ('ask_quick', 'ask_serial', 'record_usage', 'log', '_direct_backend')}
    saved_p_sessions = dict(MG_SESSIONS.map)
    saved_p_state = dict(_STATE)
    saved_p_store = _STORE_ON['v']
    with _qp._RESP_CACHE_LOCK:
        saved_resp_cache = dict(_qp._RESP_CACHE)
        _qp._RESP_CACHE.clear()
    MG_SESSIONS.map.clear()
    _STORE_ON['v'] = False
    proto_script = []

    class FakeProtoHandler(Handler):
        def __init__(self):
            self.wfile = io.BytesIO()
            self._t0 = time.time()
            self._sse_started = False
            self.close_connection = False

        def send_response(self, code, message=None):
            pass

        def send_header(self, keyword, value):
            pass

        def end_headers(self):
            pass

    def fake_proto_ask(prompt, on_delta=None, attachments=None, session_id=None, attempt=0,
                       agent_mode='', custom='', system=None, salvage=None):
        return proto_script.pop(0)

    try:
        _qp.ask_quick = fake_proto_ask
        _qp.ask_serial = lambda fn, *a, **kw: fn(*a, **kw)
        _qp.record_usage = lambda *a, **kw: None
        _qp.log = lambda *a, **kw: None
        _qp._direct_backend = lambda: False

        proto_script[:] = ['Anthropic OK']
        ha = FakeProtoHandler()
        ha._anthropic({'model': 'claude-3', 'stream': True,
                       'messages': [{'role': 'user', 'content': 'hi'}]})
        ant_sse = ha.wfile.getvalue().decode('utf-8')
        check('anthropic stream emits event lines without loopback error',
              'event: message_start\n' in ant_sse and 'Anthropic OK' in ant_sse and 'event: message_stop\n' in ant_sse)

        proto_script[:] = [MG_OPEN_TAG + '{"name":"read","arguments":{"filePath":"a.py"}}' + MG_CLOSE_TAG,
                           'Responses Followup OK']
        hr1 = FakeProtoHandler()
        hr1._responses({
            'model': 'gpt-4.1',
            'stream': True,
            'tools': [{'type': 'function', 'name': 'read', 'parameters': {'type': 'object', 'properties': {'filePath': {'type': 'string'}}}}],
            'input': [{'role': 'user', 'content': 'read a.py'}],
        })
        r1_sse = hr1.wfile.getvalue().decode('utf-8')
        resp_id = ''
        for line in r1_sse.splitlines():
            if line.startswith('data: '):
                ev = json.loads(line[6:])
                if ev.get('type') == 'response.completed':
                    resp_id = ev['response']['id']
        with _qp._RESP_CACHE_LOCK:
            cached_hist = _qp._RESP_CACHE.get(resp_id) or []
        check('responses stream works and caches tool_calls for previous_response_id',
              bool(resp_id) and any(m.get('role') == 'assistant' and m.get('tool_calls') for m in cached_hist))

        proto_script[:] = ['Gemini OK']
        hg = FakeProtoHandler()
        hg._gemini({'contents': [{'role': 'user', 'parts': [{'text': 'hello'}]}]},
                   '/v1beta/models/gemini-2.5-flash:streamGenerateContent')
        gem_sse = hg.wfile.getvalue().decode('utf-8')
        check('gemini streamGenerateContent returns model output',
              'Gemini OK' in gem_sse and 'data: {' in gem_sse)
    finally:
        for k, v in saved_p.items():
            setattr(_qp, k, v)
        MG_SESSIONS.map.clear()
        MG_SESSIONS.map.update(saved_p_sessions)
        with _STATE_LOCK:
            _STATE.clear()
            _STATE.update(saved_p_state)
        with _qp._RESP_CACHE_LOCK:
            _qp._RESP_CACHE.clear()
            _qp._RESP_CACHE.update(saved_resp_cache)
        _STORE_ON['v'] = saved_p_store

    cfg_ok = True
    try:
        cfg = get_config()
    except Exception as e:
        cfg_ok = False
        cfg = {}
        print('  note: credentials not ready ->', str(e)[:80])
    if cfg_ok:
        check('auth url has workingSessionId', 'workingSessionId=' in cfg['url'])
        check('auth url has no replayContext', 'replayContext=' not in cfg['url'])

    print('selftest ' + ('PASSED' if ok else 'FAILED'))
    return 0 if ok else 1


def probe():
    """One real round trip against Quick, without Kilo and without the HTTP
    server. This is the only test that exercises the hand-written WebSocket
    client + the binary event framing, so run it before blaming Kilo."""
    log_path = os.path.join(BASE, 'probe.log')

    # Print live AND keep a copy: the bat no longer redirects stdout, so a
    # window that closes early would otherwise swallow the whole result.
    def say(msg=''):
        try:
            print(msg, flush=True)
        except Exception:
            pass
        try:
            with open(log_path, 'a', encoding='utf-8', errors='replace') as fh:
                fh.write(str(msg) + '\n')
        except Exception:
            pass

    say('quick_proxy --probe (real request to Quick)')
    try:
        cfg = get_config()
    except Exception as e:
        say('  FAILED to read credentials: ' + str(e))
        return 1
    say('  url       = ' + cfg['url'][:120])
    say('  token     = ' + ('present' if (cfg.get('token') or cfg.get('jwt')) else 'MISSING'))
    say('  log file  = ' + LOG)
    say('  sending: 只回复两个字：正常')
    deltas = []

    def on_delta(d):
        deltas.append(d)
        # show progress so a slow-but-working turn is visibly different from a
        # hung one (this was the "window just sits there" confusion)
        if len(deltas) % 20 == 1:
            say('  ...streaming %d chunks, %d chars'
                % (len(deltas), sum(len(x) for x in deltas)))

    try:
        answer = ask_quick('只回复两个字：正常', on_delta)
    except Exception as e:
        say('  FAILED: ' + str(e))
        say('  往下看 ' + LOG + ' 里最后几行 frame type=... 就知道断在哪一步。')
        return 1
    answer = (answer or '').strip()
    say('  deltas    = ' + str(len(deltas)))
    say('  answer    = [' + answer + ']')
    if not answer:
        say('  FAILED: Quick 返回了空内容，看日志里的 frame 序列。')
        return 1
    say('  PROBE PASSED - 链路是通的，Kilo 可以直接接这个端口。')
    return 0


def deltaprobe():
    """验证「只发新增部分」这个前提：服务端到底记不记得这条 thread。

    第一轮让模型记一个数字，第二轮**只发一句话**（不带任何历史）。答得出 4821
    就说明服务端自己保存了 thread，增量发送成立；答不出，说明每条消息都是独立
    补全，必须 QUICK_DELTA=0 回到整段重发。两轮共用同一条 workingSessionId，
    和真实链路一致。
    """
    log_path = os.path.join(BASE, 'deltaprobe.log')

    def say(msg=''):
        try:
            print(msg, flush=True)
        except Exception:
            pass
        try:
            with open(log_path, 'a', encoding='utf-8', errors='replace') as fh:
                fh.write(str(msg) + '\n')
        except Exception:
            pass

    say('quick_proxy --deltaprobe (2 real turns; tells you whether deltas are safe)')
    sid = str(uuid.uuid4())
    say('  thread = ' + sid)
    say('  turn 1: remember 4821 ...')
    try:
        a1 = ask_quick('记住这个数字：4821。只回复两个字：好的', None, None, sid)
    except Exception as e:
        say('  turn 1 FAILED: ' + str(e))
        return 1
    say('  answer 1 = [' + (a1 or '').strip()[:120] + ']')
    say('  turn 2: only "what was that number", no history attached ...')
    try:
        a2 = ask_quick('刚才让你记住的那个数字是多少？只回复数字。', None, None, sid)
    except Exception as e:
        say('  turn 2 FAILED: ' + str(e))
        return 1
    a2 = (a2 or '').strip()
    say('  answer 2 = [' + a2[:160] + ']')
    if '4821' in a2:
        say('  VERDICT: 服务端记得这条 thread —— 增量发送成立，保持 QUICK_DELTA=1。')
        return 0
    say('  VERDICT: 第二轮没拿到 4821。说明每条消息是独立补全，或者两轮被路由到了')
    say('           不同 thread。把 start.bat 里的 QUICK_DELTA 设成 0，回到旧行为。')
    return 1


def handshake_probe():
    """只握手、不提问：3 秒内分清「令牌被拒」和「URL 编码写错」。

    发起一次真 WebSocket 连接 + session_connect，看到 session_established 就算通过。
    不发 user_message，所以不烧额度、也不在 Quick 里留一条对话。
    """
    print('quick_proxy --handshake  (socket + session_connect, no prompt sent)')
    try:
        cfg = get_config()
    except Exception as e:
        print('  config error: %s' % e)
        return 1
    url = cfg['url']
    print('  url   : %s' % re.sub(r'(token=)([^&]{0,10})[^&]*',
                                  lambda m: m.group(1) + m.group(2) + '...', url))
    raw = cfg.get('token') or ''
    if raw:
        print('  token : %d 字符, %s...' % (len(raw), raw[:10]))
    else:
        print('  token : 缺失（URL 上没有 token= 参数）')
    m = re.search(r'[?&]token=([^&]*)', url)
    q_tok = m.group(1) if m else ''
    bad = [ch for ch in ('+', '/', ':') if ch in q_tok]
    if bad:
        print('  query : token 里有未编码的 %s —— 服务端会把 + 读成空格，必然 401'
              % ' '.join(bad))
    else:
        print('  query : token 已 percent-encode')
    print('  token 来源: %s' % ('凭据管理器（QUICK_AUTO_TOKEN=1）'
                                if AUTO_TOKEN else 'quick-auth.json（抓包）'))

    sid = active_sid()
    ws = WSClient(url, 20)
    try:
        ws.connect()
    except Exception as e:
        print('\n  HANDSHAKE FAILED (socket/upgrade): %s' % e)
        return 1
    print('  socket: TLS + upgrade ok')
    ok = False
    try:
        ws.send(encode_input(build_session_connect(cfg, sid)))
        ws.send(encode_input({'type': 'federate_status', 'payload': {}}))
        deadline = time.time() + 20
        while time.time() < deadline:
            try:
                data = ws.recv_message()
            except Exception as e:
                print('  recv stopped: %s' % e)
                break
            decoded = decode_output(data)
            if not decoded:
                continue
            ftype = decoded.get('type') or ''
            print('  frame : %s' % ftype)
            if ftype in ('session_established', 'connected', 'session_sync'):
                ok = True
                break
            if ftype in ('error', '_transport_rejected') or re.search(r'reject', ftype, re.I):
                print('  detail: %s' % jdump(decoded)[:400])
                break
    finally:
        try:
            ws.close()
        except Exception:
            pass
    if ok:
        print('\n  HANDSHAKE OK - 令牌有效、URL 编码正确；可以启动 start.bat 了。')
        return 0
    print('\n  HANDSHAKE FAILED - 没等到 session_established。')
    print('  下一步：把 start.bat 里 QUICK_AUTO_TOKEN 改成 0 再跑本探针，')
    print('          改 0 能过 -> 是凭据里那张令牌的问题；改 0 也不过 -> 是 quick-auth.json 过期了。')
    return 1


def ctxprobe():
    """实测 Quick 到底读进了多少上下文（针在草堆里的测试）。

    发同一道题，把尺寸从大到小试一遍，题目里在 5% / 50% / 90% 三个位置各埋
    一个标记码。三个都答对 = 这一段真被模型看到了；少一个 = 那个位置被服务端
    截掉了。第一个漏针的尺寸就是可用预算的边界。同时打印 turn_usage 的真实
    token 数，用来算 char->token 的比例。

    尺寸用 QUICK_CTX_SIZES 覆盖，默认 30000,60000,120000,200000 字符。
    """
    sizes = []
    for part in (os.environ.get('QUICK_CTX_SIZES')
                 or '30000,60000,120000,200000').split(','):
        part = part.strip()
        if part.isdigit() and int(part) > 0:
            sizes.append(int(part))
    if not sizes:
        sizes = [30000]

    log_path = os.path.join(BASE, 'ctxprobe.log')

    def say(msg=''):
        try:
            print(msg, flush=True)
        except Exception:
            pass
        try:
            with open(log_path, 'a', encoding='utf-8', errors='replace') as fh:
                fh.write(str(msg) + '\n')
        except Exception:
            pass

    filler = ('[log] 2026-11-27T05:00:00Z request id=%06d status=200 '
              'service=api latency=17ms note=ok')
    needles = [('A', 'QZ7K21', 0.05), ('B', 'MN4P88', 0.50), ('C', 'RT9W35', 0.90)]

    def haystack(n):
        rows = []
        total = 0
        i = 0
        while total < n:
            one = filler % i
            rows.append(one)
            total += len(one) + 1
            i += 1
        s = '\n'.join(rows)[:n]
        for name, code, frac in needles:
            pos = int(len(s) * frac)
            s = s[:pos] + ('\n[mark] CODE-%s=%s\n' % (name, code)) + s[pos:]
        return s

    say('quick_proxy --ctxprobe (real requests to Quick)')
    say('  log file  = ' + LOG)
    say('  sizes     = ' + ','.join(str(x) for x in sizes))
    say('  frame cap = %d bytes per message (Quick 服务端硬限 64 KB)'
        % _qp.MAX_BYTES)
    best = 0
    for n in sizes:
        body = haystack(n)
        prompt = ('下面是一段运行日志，中间埋了三个标记码，格式是 CODE-X=值。\n'
                  '读完后只回答三行，每行只写一个标记码的值，不要解释，也不要总结日志。\n\n'
                  + body +
                  '\n\n问题：CODE-A、CODE-B、CODE-C 的值分别是多少？')
        nbytes = len(prompt.encode('utf-8'))
        # 探针要测的是服务端，不是我们自己的裁剪：把两个闸门都抬到它上面。
        # 闸门定义在 qr_runtime 模块里，运行时改那边的模块属性才生效。
        if len(prompt) + 2000 > _qp.MAX_PROMPT:
            _qp.MAX_PROMPT = len(prompt) + 2000
        if nbytes + 2000 > _qp.MAX_BYTES:
            _qp.MAX_BYTES = nbytes + 2000
        say('  size=%-7d chars  %d bytes  sending ...' % (n, nbytes))
        LAST_USAGE.clear()
        t0 = time.time()
        try:
            answer = ask_quick(prompt, None, None, None)
        except Exception as e:
            say('  size=%-7d chars  FAILED  %s' % (n, str(e)[:200]))
            break
        dt = time.time() - t0
        hit = [name for name, code, _ in needles if code in (answer or '')]
        say('  size=%-7d chars  hit=%d/3 (%s)  answer=%d chars  %.1fs'
            % (n, len(hit), ''.join(hit) or '-', len(answer or ''), dt))
        if len(hit) < 3:
            missing = [name for name, _, _ in needles if name not in hit]
            say('      missing: ' + ','.join(missing))
            say('      answer : ' + ((answer or '(empty)')[:300].replace('\n', ' | ')))
            break
        best = n

    if best:
        say('  结论：%d 字符（%d 字节以内）三个针全中，能放心用到这个量级。'
            % (best, _qp.MAX_BYTES))
    else:
        say('  结论：最小的那个尺寸都没通过，先看上面的 FAILED/漏针原因。')
    return 0



def authscan():
    """只读诊断：不装 mitmproxy 的情况下，凭据到底躺在本机哪儿。

    自动续期的前提是知道「原始凭据」从哪来 —— mitmproxy 截下来的
    quick-auth.json 只是一份快照，过期就得再截一次。这个扫描只读文件、
    只读凭据管理器，不联网、不改任何东西，扫完就知道下一步该读哪个源。
    """
    print('quick_proxy --authscan (read-only: no network, nothing is modified)')
    print('\n[1] 本机可能存放凭据的目录')
    roots = []
    for env in ('APPDATA', 'LOCALAPPDATA'):
        base = os.environ.get(env)
        if not base:
            continue
        try:
            for name in os.listdir(base):
                low = name.lower()
                if any(k in low for k in ('quick', 'amazon', 'aws', 'plato')):
                    roots.append(os.path.join(base, name))
        except Exception:
            pass
    if not roots:
        print('    (没找到名字里带 quick/amazon/aws 的目录)')
    for r in roots[:20]:
        print('    ' + r)

    print('\n[2] 在这几个目录里找 tenantUrl / wsConnectPath / jwt')
    hits = 0
    seen = 0
    for root in roots:
        stack = [(root, 0)]
        while stack and seen < AUTH_SCAN_MAX:
            d, depth = stack.pop()
            try:
                entries = list(os.scandir(d))
            except Exception:
                continue
            for ent in entries:
                if seen >= AUTH_SCAN_MAX:
                    break
                try:
                    if ent.is_dir(follow_symlinks=False):
                        if depth < 4:
                            stack.append((ent.path, depth + 1))
                        continue
                    if ent.stat().st_size > AUTH_SCAN_BYTES:
                        continue
                except Exception:
                    continue
                seen += 1
                try:
                    with open(ent.path, 'r', encoding='utf-8', errors='replace') as f:
                        text = f.read()
                except Exception:
                    continue
                if 'wsConnectPath' in text or 'tenantUrl' in text:
                    t = grab(text, 'tenantUrl')
                    p = grab(text, 'wsConnectPath')
                    j = grab(text, 'jwt')
                    mins = jwt_minutes(j) if j else None
                    print('    HIT ' + ent.path)
                    print('        tenantUrl  = ' + (t or '-'))
                    print('        wsConnect  = ' + (p[:88] + ('…' if len(p) > 88 else '') if p else '-'))
                    print('        jwt        = ' + (_mask(j) or '-')
                          + (('  (%d min left)' % mins) if mins is not None else ''))
                    hits += 1
                    continue
                m = JWT_RE.search(text)
                low = text.lower()
                if m and ('refresh_token' in low or 'id_token' in low or 'idtoken' in low):
                    print('    TOKEN ' + ent.path)
                    print('        ' + _mask(m.group(0)))
                    hits += 1
    print('    scanned %d file(s), %d hit(s)' % (seen, hits))

    print('\n[3] Windows 凭据管理器')
    entries = _cred_entries()
    if entries is None:
        print('    (读不到：非 Windows 或调用失败)')
    else:
        shown = 0
        for e in entries:
            low = str(e.get('target') or '').lower()
            if not any(k in low for k in ('quick', 'amazon', 'aws', 'cognito', 'plato')):
                continue
            shown += 1
            print('    ' + str(e.get('target')) + '   user=' + (str(e.get('user')) or '-'))
            blob = str(e.get('blob') or '').strip()
            if blob:
                print('        ' + _mask(blob, 14))
                j = JWT_RE.search(blob)
                if j:
                    mins = jwt_minutes(j.group(0))
                    print('        jwt ' + (('剩余 %d 分钟' % mins) if mins is not None else '存在，过期时间未知'))
        if not shown:
            print('    (%d 条凭据里没有和 quick/amazon/aws 相关的)' % len(entries))

    print('\n下一步：上面哪一行同时给出了 tenantUrl 和 wsConnectPath，'
          '就可以让代理直接读那个文件，不再需要 mitmproxy。')
    return 0


CRED_WANT = ('refreshtoken', 'refresh_token', 'accesstoken', 'access_token',
             'idtoken', 'id_token', 'tenanturl', 'wsconnectpath', 'clientid',
             'client_id', 'tokenendpoint', 'token_endpoint', 'issuer', 'region',
             'expires', 'expiry', 'expiresat', 'expires_at', 'region', 'jwt',
             'outpost')


def credprobe():
    """只读：把凭据管理器里 Quick 那份 JSON 拼回来，看它到底存了什么。

    这一步是「淘汰 mitmproxy」的前提。mitmproxy 截的是**一分钟内有效的快照**，
    过期就得重抓；凭据管理器里躺的是 refresh token，能自己续。但字段名事先
    谁也不知道，所以先把键名和结构打印出来，再决定续期怎么发。
    """
    print('quick_proxy --credprobe (read-only: reads the credential store, no network)')
    groups = _cred_groups()
    if not groups:
        print('  没读到相关凭据（非 Windows、或目标名不含 quick/amazon/aws）')
        return 1

    found = 0
    for name in sorted(groups):
        g = groups[name]
        print('\n[%s]  root=%d  chunk=%d'
              % (name, len(g['root']), len(g['chunks'])))
        for e in g['root']:
            txt = _cred_text(e.get('raw') or b'')
            print('  root  %-5d chars : %s'
                  % (len(txt), _mask(txt.replace('\n', ' '), 60)))

        if not g['chunks']:
            continue
        order = sorted(g['chunks'])
        parts, ascii_parts = [], []
        for i in order:
            e = g['chunks'][i]
            raw = e.get('raw') or b''
            txt = _cred_text(raw)
            parts.append(txt)
            ascii_parts.append(_decode_bytes(raw).strip())
            print('  chunk %d  %-5d chars : %s'
                  % (i, len(txt), _mask(txt.replace('\n', ' '), 60)))

        joined = ''.join(parts)
        joined_ascii = ''.join(ascii_parts)
        tries = [('逐块解码后拼接', joined), ('原样拼接', joined_ascii)]
        pad = joined_ascii + '=' * (-len(joined_ascii) % 4)
        for dec in (base64.b64decode, base64.urlsafe_b64decode):
            try:
                tries.append(('整体 base64', _decode_bytes(dec(pad))))
            except Exception:
                pass

        obj, how = None, ''
        for label, text in tries:
            try:
                cand = json.loads(text)
            except Exception:
                continue
            if isinstance(cand, dict):
                obj, how = cand, label
                break

        if obj is None:
            print('  没能拼成 JSON。前 160 字如下，请把这行发回来：')
            print('    ' + _mask(joined, 160).replace('\n', ' '))
            continue

        found += 1
        print('  拼好了（%s），顶层字段 %d 个：' % (how, len(obj)))
        for k in sorted(obj):
            v = obj[k]
            plain = k.lower() in CRED_WANT
            if isinstance(v, str):
                show = _mask(v, 18) if (plain or len(v) <= 64) else ('<%d 字符>' % len(v))
                print('    %-24s %s' % (k, show))
            elif isinstance(v, (dict, list)):
                keys = list(v)[:8] if isinstance(v, dict) else []
                print('    %-24s %s(%d)%s'
                      % (k, type(v).__name__, len(v),
                         (' keys=' + ','.join(str(x) for x in keys)) if keys else ''))
            else:
                print('    %-24s %r' % (k, v))

        blob_all = json.dumps(obj, ensure_ascii=False)
        for label in ('jwt', 'id_token', 'access_token'):
            v = obj.get(label) if isinstance(obj, dict) else None
            if isinstance(v, str):
                m = JWT_RE.search(v)
                if m:
                    mins = jwt_minutes(m.group(0))
                    if mins is not None:
                        print('  %s 剩余约 %d 分钟' % (label, mins))
        if 'refresh_token' not in blob_all and 'refreshToken' not in blob_all:
            print('  ⚠ 这份里没有 refresh token，续期得另找源')

    print('\n下一步：直接跑 tokendebug.bat —— 它会逐条列出 client_id / secret 的形态，'
          '并按 region 把续期请求分开打一遍。')
    return 0 if found else 1


