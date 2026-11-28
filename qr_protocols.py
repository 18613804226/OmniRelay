#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""quickrelay 多协议适配：Anthropic Messages / OpenAI Responses / Gemini
→ 内部 OpenAI Chat。纯函数，方便单测；流式事件由调用方逐条发出。
"""

import json
import time
import uuid


def _text_of(content):
    if isinstance(content, str):
        return content
    if isinstance(content, dict):
        if isinstance(content.get('parts'), list):
            return _text_of(content['parts'])
        if isinstance(content.get('text'), str):
            return content['text']
    if isinstance(content, list):
        out = []
        for p in content:
            if isinstance(p, dict):
                if p.get('type') in ('text', 'input_text', 'output_text') or isinstance(p.get('text'), str):
                    out.append(p.get('text') or '')
        return '\n'.join(x for x in out if x)
    return '' if content is None else str(content)


def _collapse_parts(parts):
    if not parts:
        return None
    if any(isinstance(p, dict) and p.get('type') != 'text' for p in parts):
        return parts
    return '\n'.join(p.get('text', '') for p in parts if isinstance(p, dict)) or None


def gemini_model_from_path(path):
    prefix = '/v1beta/models/'
    if not path or not path.startswith(prefix):
        return ''
    tail = path[len(prefix):].split(':', 1)[0].strip('/')
    if tail.startswith('models/'):
        tail = tail[len('models/'):]
    return tail


def estimate_tokens(text):
    return max(1, len(str(text or '')) // 3)


# ---------------------------------------------------------------- Anthropic
def anthropic_to_openai(p):
    msgs = []
    system = p.get('system')
    if system:
        msgs.append({'role': 'system', 'content': _text_of(system)})
    for m in p.get('messages') or []:
        role = m.get('role') or 'user'
        content = m.get('content')
        if isinstance(content, list):
            parts, tool_calls, tool_results = [], [], []
            for b in content:
                if not isinstance(b, dict):
                    parts.append({'type': 'text', 'text': str(b)})
                    continue
                t = b.get('type')
                if t == 'text':
                    parts.append({'type': 'text', 'text': b.get('text') or ''})
                elif t == 'image':
                    src = b.get('source') or {}
                    if src.get('type') == 'url' and src.get('url'):
                        parts.append({'type': 'image_url', 'image_url': {'url': src['url']}})
                    elif src.get('data'):
                        parts.append({'type': 'image_url',
                                      'image_url': {'url': 'data:%s;base64,%s' % (
                                          src.get('media_type') or 'image/png', src['data'])}})
                elif t == 'tool_use':
                    tool_calls.append({'id': b.get('id') or ('call_' + uuid.uuid4().hex[:8]),
                                       'type': 'function',
                                       'function': {'name': b.get('name') or '',
                                                    'arguments': json.dumps(b.get('input') or {},
                                                                            ensure_ascii=False)}})
                elif t == 'tool_result':
                    tool_results.append({'role': 'tool', 'tool_call_id': b.get('tool_use_id') or '',
                                         'content': _text_of(b.get('content'))})
            if tool_results:
                msgs.extend(tool_results)
            if parts or tool_calls:
                msg = {'role': 'assistant' if role == 'assistant' else 'user',
                       'content': _collapse_parts(parts)}
                if tool_calls:
                    msg['tool_calls'] = tool_calls
                msgs.append(msg)
        else:
            msgs.append({'role': role, 'content': content})
    tools = []
    for t in p.get('tools') or []:
        tools.append({'type': 'function', 'function': {
            'name': t.get('name') or '', 'description': t.get('description') or '',
            'parameters': t.get('input_schema') or {'type': 'object'}}})
    out = {'messages': msgs, 'stream': bool(p.get('stream'))}
    if p.get('model'):
        out['model'] = p['model']
    if p.get('max_tokens'):
        out['max_tokens'] = p['max_tokens']
    if tools:
        out['tools'] = tools
    if p.get('tool_choice'):
        tc = p['tool_choice']
        if isinstance(tc, dict):
            if tc.get('type') == 'any':
                out['tool_choice'] = 'required'
            elif tc.get('type') == 'tool' and tc.get('name'):
                out['tool_choice'] = {'type': 'function', 'function': {'name': tc['name']}}
            elif tc.get('type') in ('auto', 'none'):
                out['tool_choice'] = tc['type']
        elif isinstance(tc, str):
            out['tool_choice'] = tc
    if p.get('stop_sequences'):
        out['stop'] = p['stop_sequences']
    meta = p.get('metadata') or {}
    if meta.get('user_id'):
        out['user'] = meta['user_id']
    return out


def openai_to_anthropic(resp, model='quick'):
    msg = ((resp.get('choices') or [{}])[0]).get('message') or {}
    blocks = []
    if msg.get('content'):
        blocks.append({'type': 'text', 'text': msg['content']})
    for tc in msg.get('tool_calls') or []:
        fn = tc.get('function') or {}
        try:
            args = json.loads(fn.get('arguments') or '{}')
        except Exception:
            args = {}
        blocks.append({'type': 'tool_use', 'id': tc.get('id') or ('toolu_' + uuid.uuid4().hex[:8]),
                       'name': fn.get('name') or '', 'input': args})
    if not blocks:
        blocks.append({'type': 'text', 'text': ''})
    fr = ((resp.get('choices') or [{}])[0]).get('finish_reason') or 'stop'
    stop = {'tool_calls': 'tool_use', 'length': 'max_tokens'}.get(fr, 'end_turn')
    u = resp.get('usage') or {}
    return {'id': resp.get('id') or ('msg_' + uuid.uuid4().hex[:12]), 'type': 'message',
            'role': 'assistant', 'model': resp.get('model') or model, 'content': blocks,
            'stop_reason': stop, 'stop_sequence': None,
            'usage': {'input_tokens': int(u.get('prompt_tokens') or 0),
                      'output_tokens': int(u.get('completion_tokens') or 0)}}


def anthropic_events(resp, model='quick'):
    out = {'id': resp['id'], 'type': 'message', 'role': 'assistant', 'model': model,
           'content': [], 'stop_reason': None, 'stop_sequence': None,
           'usage': {'input_tokens': resp['usage']['input_tokens'], 'output_tokens': 0}}
    yield {'type': 'message_start', 'message': out}
    yield {'type': 'ping'}
    for i, b in enumerate(resp['content']):
        if b['type'] == 'text':
            yield {'type': 'content_block_start', 'index': i,
                   'content_block': {'type': 'text', 'text': ''}}
            yield {'type': 'content_block_delta', 'index': i,
                   'delta': {'type': 'text_delta', 'text': b['text']}}
            yield {'type': 'content_block_stop', 'index': i}
        else:
            yield {'type': 'content_block_start', 'index': i,
                   'content_block': {'type': 'tool_use', 'id': b['id'], 'name': b['name'], 'input': {}}}
            yield {'type': 'content_block_delta', 'index': i,
                   'delta': {'type': 'input_json_delta',
                             'partial_json': json.dumps(b['input'], ensure_ascii=False)}}
            yield {'type': 'content_block_stop', 'index': i}
    yield {'type': 'message_delta', 'delta': {'stop_reason': resp['stop_reason']},
           'usage': {'output_tokens': resp['usage']['output_tokens']}}
    yield {'type': 'message_stop'}


# ---------------------------------------------------------------- Responses
def responses_to_openai(p):
    inp = p.get('input')
    msgs = []
    if p.get('instructions'):
        msgs.append({'role': 'system', 'content': p['instructions']})
    if isinstance(inp, str):
        msgs.append({'role': 'user', 'content': inp})
    elif isinstance(inp, list):
        for it in inp:
            if not isinstance(it, dict):
                msgs.append({'role': 'user', 'content': str(it)})
                continue
            role = it.get('role') or 'user'
            content = it.get('content')
            if it.get('type') == 'function_call':
                args = it.get('arguments')
                if not isinstance(args, str):
                    args = json.dumps(args or {}, ensure_ascii=False)
                tc = {'id': it.get('call_id') or it.get('id') or ('call_' + uuid.uuid4().hex[:8]),
                      'type': 'function',
                      'function': {'name': it.get('name') or '', 'arguments': args}}
                if msgs and msgs[-1].get('role') == 'assistant' and 'tool_calls' in msgs[-1]:
                    msgs[-1]['tool_calls'].append(tc)
                else:
                    msgs.append({'role': 'assistant', 'content': None, 'tool_calls': [tc]})
            elif it.get('type') == 'function_call_output':
                msgs.append({'role': 'tool', 'tool_call_id': it.get('call_id') or '',
                             'content': _text_of(it.get('output'))})
            elif isinstance(content, list):
                parts = []
                for part in content:
                    if not isinstance(part, dict):
                        parts.append({'type': 'text', 'text': str(part)})
                        continue
                    pt = part.get('type')
                    if pt in ('text', 'input_text', 'output_text') or isinstance(part.get('text'), str):
                        parts.append({'type': 'text', 'text': part.get('text') or ''})
                    elif pt in ('input_image', 'image_url'):
                        iu = part.get('image_url')
                        url = iu.get('url') if isinstance(iu, dict) else iu
                        if url:
                            parts.append({'type': 'image_url', 'image_url': {'url': url}})
                msgs.append({'role': role, 'content': _collapse_parts(parts) or ''})
            else:
                msgs.append({'role': role, 'content': _text_of(content)})
    tools = []
    for t in p.get('tools') or []:
        if t.get('type') == 'function':
            tools.append({'type': 'function', 'function': t.get('function') or {
                'name': t.get('name') or '', 'parameters': t.get('parameters') or {}}})
    out = {'messages': msgs, 'stream': bool(p.get('stream'))}
    if p.get('model'):
        out['model'] = p['model']
    if tools:
        out['tools'] = tools
    tc = p.get('tool_choice')
    if tc == 'required':
        out['tool_choice'] = 'required'
    elif tc == 'auto':
        out['tool_choice'] = 'auto'
    elif isinstance(tc, dict) and tc.get('name'):
        out['tool_choice'] = {'type': 'function', 'function': {'name': tc['name']}}
    return out


def openai_to_responses(resp, model='quick'):
    msg = ((resp.get('choices') or [{}])[0]).get('message') or {}
    out = []
    if msg.get('content'):
        out.append({'type': 'message', 'role': 'assistant', 'status': 'completed',
                    'content': [{'type': 'output_text', 'text': msg['content'], 'annotations': []}]})
    for tc in msg.get('tool_calls') or []:
        fn = tc.get('function') or {}
        out.append({'type': 'function_call', 'call_id': tc.get('id') or '',
                    'name': fn.get('name') or '', 'arguments': fn.get('arguments') or '{}'})
    if not out:
        out.append({'type': 'message', 'role': 'assistant', 'status': 'completed',
                    'content': [{'type': 'output_text', 'text': '', 'annotations': []}]})
    u = resp.get('usage') or {}
    return {'id': resp.get('id') or ('resp_' + uuid.uuid4().hex[:12]), 'object': 'response',
            'created_at': int(time.time()), 'model': resp.get('model') or model,
            'status': 'completed', 'output': out,
            'usage': {'input_tokens': int(u.get('prompt_tokens') or 0),
                      'output_tokens': int(u.get('completion_tokens') or 0),
                      'total_tokens': int(u.get('total_tokens') or 0)}}


def responses_events(resp, model='quick'):
    yield {'type': 'response.created', 'response': {'id': resp['id'], 'model': model}}
    yield {'type': 'response.in_progress', 'response': {'id': resp['id'], 'model': model}}
    for oi, item in enumerate(resp['output']):
        yield {'type': 'response.output_item.added', 'output_index': oi, 'item': item}
        if item['type'] == 'message':
            for ci, c in enumerate(item['content']):
                yield {'type': 'response.content_part.added', 'output_index': oi,
                       'content_index': ci, 'part': {'type': 'output_text', 'text': ''}}
                yield {'type': 'response.output_text.delta', 'output_index': oi,
                       'content_index': ci, 'delta': c['text']}
                yield {'type': 'response.output_text.done', 'output_index': oi,
                       'content_index': ci, 'text': c['text']}
                yield {'type': 'response.content_part.done', 'output_index': oi,
                       'content_index': ci, 'part': {'type': 'output_text', 'text': c['text']}}
        yield {'type': 'response.output_item.done', 'output_index': oi, 'item': item}
    yield {'type': 'response.completed', 'response': resp}


# ---------------------------------------------------------------- Gemini
def gemini_to_openai(p):
    msgs = []
    if p.get('systemInstruction'):
        msgs.append({'role': 'system', 'content': _text_of(p['systemInstruction'])})
    for c in p.get('contents') or []:
        role = 'assistant' if c.get('role') == 'model' else 'user'
        parts, calls = [], []
        for part in c.get('parts') or []:
            if not isinstance(part, dict):
                parts.append({'type': 'text', 'text': str(part)})
                continue
            if 'text' in part:
                parts.append({'type': 'text', 'text': part['text']})
            elif 'inlineData' in part or 'inline_data' in part:
                d = part.get('inlineData') or part.get('inline_data') or {}
                mime = d.get('mimeType') or d.get('mime_type') or 'image/png'
                if d.get('data'):
                    parts.append({'type': 'image_url', 'image_url': {'url': 'data:%s;base64,%s' % (
                        mime, d['data'])}})
            elif 'functionCall' in part or 'function_call' in part:
                fc = part.get('functionCall') or part.get('function_call') or {}
                calls.append({'id': 'call_' + uuid.uuid4().hex[:8], 'type': 'function',
                              'function': {'name': fc.get('name') or '',
                                           'arguments': json.dumps(fc.get('args') or {},
                                                                   ensure_ascii=False)}})
            elif 'functionResponse' in part or 'function_response' in part:
                fr = part.get('functionResponse') or part.get('function_response') or {}
                msgs.append({'role': 'tool', 'tool_call_id': fr.get('name') or '',
                             'content': json.dumps(fr.get('response') or {}, ensure_ascii=False)})
        if parts or calls:
            m = {'role': role, 'content': _collapse_parts(parts)}
            if calls:
                m['tool_calls'] = calls
            msgs.append(m)
    tools = []
    for t in p.get('tools') or []:
        fds = (t.get('functionDeclarations') or t.get('function_declarations') or [])
        for fd in fds:
            tools.append({'type': 'function', 'function': {
                'name': fd.get('name') or '', 'description': fd.get('description') or '',
                'parameters': fd.get('parameters') or {'type': 'object'}}})
    out = {'messages': msgs, 'stream': bool(p.get('stream'))}
    if p.get('model'):
        out['model'] = p['model']
    if tools:
        out['tools'] = tools
    gc = p.get('generationConfig') or {}
    for src, dst in (('temperature', 'temperature'), ('topP', 'top_p'),
                     ('maxOutputTokens', 'max_tokens')):
        if gc.get(src) is not None:
            out[dst] = gc[src]
    if gc.get('stopSequences'):
        out['stop'] = gc['stopSequences']
    tc = ((p.get('toolConfig') or {}).get('functionCallingConfig') or {})
    mode = str(tc.get('mode') or '').upper()
    if mode == 'ANY':
        out['tool_choice'] = 'required'
    elif mode == 'NONE':
        out['tool_choice'] = 'none'
    elif mode == 'AUTO' and tc.get('allowedFunctionNames'):
        out['tool_choice'] = {'type': 'function',
                              'function': {'name': tc['allowedFunctionNames'][0]}}
    return out


def openai_to_gemini(resp, model='quick'):
    msg = ((resp.get('choices') or [{}])[0]).get('message') or {}
    parts = []
    if msg.get('content'):
        parts.append({'text': msg['content']})
    for tc in msg.get('tool_calls') or []:
        fn = tc.get('function') or {}
        try:
            args = json.loads(fn.get('arguments') or '{}')
        except Exception:
            args = {}
        parts.append({'functionCall': {'name': fn.get('name') or '', 'args': args}})
    fr = ((resp.get('choices') or [{}])[0]).get('finish_reason') or 'stop'
    finish = {'tool_calls': 'STOP', 'length': 'MAX_TOKENS'}.get(fr, 'STOP')
    u = resp.get('usage') or {}
    return {'candidates': [{'content': {'role': 'model', 'parts': parts or [{'text': ''}]},
                            'finishReason': finish}],
            'usageMetadata': {'promptTokenCount': int(u.get('prompt_tokens') or 0),
                              'candidatesTokenCount': int(u.get('completion_tokens') or 0),
                              'totalTokenCount': int(u.get('total_tokens') or 0)}}


def gemini_chunks(resp, model='quick'):
    if isinstance(resp, dict) and 'candidates' in resp:
        yield resp
    else:
        yield openai_to_gemini(resp, model)


def gemini_tokens(p):
    n = 0
    if p.get('systemInstruction'):
        n += estimate_tokens(_text_of(p['systemInstruction']))
    for c in p.get('contents') or []:
        for part in c.get('parts') or []:
            if isinstance(part, dict) and 'text' in part:
                n += estimate_tokens(part['text'])
    return max(1, n)