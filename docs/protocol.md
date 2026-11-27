# Protocol notes

Everything here was obtained by observing the Quick desktop app's own traffic
(the capture addon in `capture/` is exactly the tool used) and by probing the
endpoints with `--probe`, `--ctxprobe`, `--deltaprobe` and `--handshake`. No
private API documentation was involved. Field names are quoted as they appear on
the wire; values that look machine-specific are placeholders.

## 1. Endpoint and credentials

The app opens a single WebSocket per conversation:

```
wss://<tenant-host><wsConnectPath>?surfaceType=…&token=<opaque>&outpostId=…&workingSessionId=<uuid>
```

* `<tenant-host>` looks like `qbs-<id>.dp.appintegrations.<region>.prod.<…>`.
* `token` is **opaque** (it starts with `aoaAAAA…`, it is *not* a JWT and has no
  decodable expiry). It lives about an hour.
* `token` contains `:`, `+` and `/`, so it **must be percent-encoded when placed
  in the query string**. Our first working version sent the raw string and got
  `HTTP/1.1 401 Unauthorized` on the handshake; the server decodes the query as
  form data, which turns `+` into a space. One character differs, and the only
  symptom is 401.
* `workingSessionId` selects the conversation. Reusing one value is what keeps the
  sidebar to a single thread instead of one per request.

Credentials live in the Windows Credential Manager, not on disk:

| item | content |
|---|---|
| target `quickwork-…` | root entry, `{"__chunks__": …}` — only a manifest |
| `_chunk_0`, `_chunk_1`, … | the actual JSON, split across entries |
| `session@<same name>` | a second copy written by the session |

The JSON contains `access_token`, `refresh_token`, `access_token_expiry`,
`refresh_token_expiry`, `client_id`, `client_secret`, `issuer_url`, `tenant_url`.
The app refreshes `access_token` in place, which is why reading that blob is
enough for day-to-day use — no re-capture needed. Note that `client_secret` in
that blob is **not** usable as an OIDC client secret (it is ~1144 chars; the
token endpoint answers `401 invalid_client: Invalid client secret provided`).

## 2. Framing

Client → server, one text frame per event. The real event is base64 inside an
envelope:

```json
{"eventType":"rawInputEvent","payload":{"payload":"<base64 of the inner JSON>"}}
```

Server → client, binary frames that carry the same shape — the inner JSON is
base64 in a `payload` field, so it is extracted with a regex and decoded:

```
{"payload":"eyJ0eXBlIjoi..."}          →  {"type":"text_delta","payload":{…}}
```

## 3. Client events

| type | when | notes |
|---|---|---|
| `session_connect` | right after the socket opens | `session_id`, `focus_only`, `surfaceType`, `outpostId`, capability flags |
| `federate_status` | once, with the connect | empty payload |
| `user_message` | after `session_established` | the only event that costs quota |

`user_message` payload (abridged):

```json
{
  "traceId": "<uuid>", "message_id": "msg-<hex8>", "thread_id": "<session uuid>",
  "text": "<the whole prompt>",
  "send_origin": "composer", "had_physical_input": true,
  "surfaceType": "…", "outpostId": "…", "appVersion": "1.2.4759",
  "activityType": "chat", "surface": "desktop", "cohort": "general_availability",
  "traceparent": "00-<uuid-hex>-<hex8>-01",
  "agent_mode": "smart", "thinking_effort": "medium",
  "custom_prompt": null, "chat_agent_id": null, "auto_routing": false,
  "web_search_enabled": false, "direct_chat": true,
  "attachments": [{"attachmentId": "…"}]
}
```

Two flags matter a lot for a coding agent:

* `direct_chat: true` — keeps the turn a plain completion. Without it the model
  behaves like the app's built-in agent and starts announcing local searches it
  cannot perform, which reads to the user as "I can't see your device".
* `web_search_enabled: false` — same reason, from the other side.

`custom_prompt` is accepted but `null` here; it is the documented-looking slot for
a system prompt and is left unused on purpose (see `quirks` below).

## 4. Server events

Observed `type` values, in the order they usually appear:

```
connected, selected_spaces_list, profile_spaces_list, session_established,
session_sync, approval_list, status, federate_auth_status,
message_start, thinking_start, thinking_delta, thinking_complete,
text_delta, text_complete, turn_usage, message_complete,
runs_updated, task_list_update, keepalive, guardrail_blocked, error
```

* `session_established` — the socket is authenticated and ready for
  `user_message`. This is the only event `handshake.bat` waits for.
* `session_sync` — the server's own copy of the thread: `session_id`, `title`,
  `messages`, `tasks`, `last_event_id`, `is_streaming`. It arriving with a
  non-empty `messages` list is direct evidence that **the server keeps history**.
* `text_delta` / `thinking_delta` — token stream. `text_complete` carries the
  final text for the whole turn.
* `turn_usage` — see §6.
* `guardrail_blocked` — the safety layer rejected the prompt and no answer follows.
  It triggers on instruction-shaped text ("ignore previous instructions", "never
  say you cannot…"), so prompt scaffolding has to be phrased as description, not
  as commands to the model.
* `error` — includes `detail.code`, e.g. `FrameTooLarge` (see §5).

## 5. The 64 KB frame limit

A `user_message` whose UTF-8 `text` exceeds 64 KB is rejected:

```json
{"type":"error","payload":{"detail":{"code":"FrameTooLarge", …}}}
```

Nothing is delivered and there is no chunked variant of the frame. Measured with
`--ctxprobe`:

| text size | result |
|---|---|
| 30 000 chars | 3/3 answers |
| 60 000 chars | 3/3 answers |
| 120 000 chars | 0/3 — `FrameTooLarge` |

So the budget is 64 KiB **per message**, not per conversation. That distinction is
the whole reason for incremental sending: once the server holds the thread, this
budget only has to cover the *new* tail of each turn.

## 6. `turn_usage` is partly fictional

```json
{"type":"turn_usage","input_tokens":4,"output_tokens":782,
 "cache_read_tokens":34833,"cache_write_tokens":134708,"total_tokens":170327,
 "model":"smart","resolved_model_id":"us.anthropic.claude-opus-5-5",
 "served_model_id":"us.anthropic.claude-opus-5-5","cost_usd":0.7657,
 "context_window":1000000}
```

`input_tokens` is meaningless (4, for a 30 KB prompt); `output_tokens` tracks the
character count of the answer, not tokens. But `context_window` is real — it is
the single most useful number in the whole stream, and it is what `/v1/models`
reports so the client does not compact its history too early. `cache_write_tokens`
explains the cost of rewriting a thread: changing the prefix throws the cached
prompt away.

## 7. Thread behaviour

Empirically, with a fixed `workingSessionId`:

1. Turn 1 — send the full history. The model answers.
2. Turn 2 — send **only the new tail** (`"the number is 4821"` → `"what was the
   number?"`). The model answers `4821`.

That is `--deltaprobe`, and it is the check to run before trusting incremental
sending (`QUICK_DELTA=1`). Corollaries:

* A thread is identified by `workingSessionId`; using a fresh uuid every request
  produces one conversation per turn.
* If the thread is gone (account switch, server-side cleanup), a delta-only turn
  gets an empty answer. The relay treats an empty answer as "thread lost" and
  resends the full history next turn.
* Side requests (e.g. "write a title for this task") must not share the thread:
  they are bucketed by a fingerprint of their first message.

## 8. Quirks worth knowing

* **`stop_generation`** exists as a client event. Sending it before giving up on a
  slow turn stops the server-side run; without it the run finishes anyway, burns
  quota and can leave a half answer in the thread.
* **`continuation_expected`** appears in the payload of some turns; other
  implementations use it as the "this answer continues" marker. Unused here — we
  rely on `text_complete` instead.
* **Attachment upload** is `POST files/upload/<session_id>`, then the returned
  `attachmentId` is registered against the thread. The same image re-uploaded in a
  new thread has to be registered again, which is why upload bookkeeping is keyed
  by `(thread, sha256)`.
* **`appVersion`** is sent on every event. An old value has not been rejected, but
  it is a knob the service can start checking.
