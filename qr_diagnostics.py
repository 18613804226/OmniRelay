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

    tip = tools_instruction(tools)
    check('instruction carries the read mark', '=== READ:' in tip)
    check('instruction carries the file block', '=== FILE:' in tip)
    check('instruction claims no device access',
          '直接读写' not in tip and '文件夹授权' in tip)
    check('instruction avoids jailbreak phrasing',
          len(tip) > 120 and 'ignore' not in tip.lower() and 'never say' not in tip.lower())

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
    check('CANT_SEE catches the refusal', bool(CANT_SEE.search('我仍然读不到你的设备')))
    check('CANT_SEE ignores normal prose', not CANT_SEE.search('改好了，见下面代码'))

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

    # ---- 超过 64 KB 的那一轮：切段 + 要求重读，而不是交给模型摘要 ----
    big = '\n'.join('line %05d %s' % (i, 'x' * 60) for i in range(1500))
    head, lines = split_delta(big, 20000, True)
    check('a too-large delta is split, not summarised',
          lines > 0 and nbytes(head) <= 20000, 'lines=%d bytes=%d' % (lines, nbytes(head)))
    check('the split keeps the original head verbatim',
          big.startswith(head.split('\n=== 这一段没有发完')[0].rstrip('\n')),
          head[:60].replace('\n', ' '))
    check('the split tells the model to read the rest',
          '用 read 把没看到的部分' in head and ('第 %d 行开始' % (lines + 1)) in head)
    keep, lines2 = split_delta(big, 400000, True)
    check('a delta that fits is left untouched',
          lines2 == 0 and keep == big)
    check('no tools means no fake resume hint',
          ('用 read ' not in split_delta(big, 20000, False)[0])
          and ('重新提供一次' in split_delta(big, 20000, False)[0]))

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


