# quickrelay

**An OpenAI-compatible local relay for the Amazon Quick desktop app, so coding
agents can actually drive their tools.**

`quickrelay` listens on `http://127.0.0.1:8767/v1`, forwards each request to the
Quick app's own WebSocket chat API, and translates the streamed plain-text answer
back into OpenAI `tool_calls`. Point Kilo Code, Cline, Roo Code, Continue or any
other OpenAI-compatible agent at it and the model starts reading and editing
files instead of answering "I can't see your device".

Pure Python standard library — no `pip install` for the relay itself.

```
  agent (Kilo Code, Cline, ...)          quickrelay                  Quick desktop app
  ─────────────────────────────          ──────────                  ─────────────────
  POST /v1/chat/completions   ──────►    prompt builder   ──────►    wss://…/streaming/quickwork-chat-bidirectional-stream
  ◄────── SSE text + tool_calls          frame decoder    ◄──────    text_delta / turn_usage / text_complete
```

---

## Why this exists

The Quick desktop app is a chat client: it talks to the service over a WebSocket
and renders Markdown. A coding agent needs the opposite shape — an HTTP endpoint
that returns `tool_calls`, so the agent loop can run `read`, `grep`, `edit`,
`bash`.

Bridging those two shapes is mostly translation work, plus three protocol facts
that are easy to get wrong and cost days to discover:

1. **One message frame is hard-capped at 64 KB.** Larger `user_message` frames are
   rejected with `FrameTooLarge`; nothing is delivered. There is no chunked
   variant of the frame type.
2. **The server keeps the thread.** After the first turn you only have to send
   the *new* tail. Resending the whole history made the model repeat itself and
   made every turn slow.
3. **The token in the WebSocket URL is opaque and short-lived (~1 hour).** The app
   keeps a refreshable copy in the Windows Credential Manager, so the relay reads
   it from there instead of asking you to re-capture every hour.

See [`docs/protocol.md`](docs/protocol.md) for the frame types and the numbers
behind each of these.

---

## Requirements

| | |
|---|---|
| OS | Windows 10/11 (Credential Manager + DPAPI paths are Windows-only) |
| Python | 3.10 or newer, no third-party packages for the relay |
| App | the Quick desktop app, signed in with **your own** account |
| mitmproxy | `pip install mitmproxy` — one-time capture only |

## Quick start

```bat
pip install mitmproxy
```

1. **Capture credentials once.** Double-click `capture\refresh-auth.bat`. It sets
   the Windows proxy to `127.0.0.1:8888`, starts `mitmdump`, then asks you to quit
   the app, start it again and send any message. That handshake rewrites
   `quick-auth.json` in the repo root.
2. **Check the parsers offline.** Double-click `selftest.bat` — syntax check plus
   the parser and send-state assertions, no network, no quota.
3. **Start the relay.** Double-click `start.bat`. It listens on
   `127.0.0.1:8767`. Keep the window open; it *is* the proxy.
4. **Point your agent at it.**

   | field | value |
   |---|---|
   | provider | OpenAI Compatible |
   | base URL | `http://127.0.0.1:8767/v1` |
   | model | `smart` (or anything — it is passed through) |
   | API key | any non-empty string |

5. **Watch it work.** `quick-proxy.log` sits next to `quick-auth.json`. When a turn
   is healthy you see:

   ```
   send mode=full  hist=7617 bytes delta=7617 bytes
   send mode=delta hist=91300 bytes delta=5412 bytes     ← only the new part
   prompt parts delta=5412 ctx=0 tools=459 instr=0 ask=239 bytes=6120
   ```

## What it does to make a chat model behave like an agent

* **Tool contract in the prompt.** The agent's tool list is turned into a compact
  block; the model is asked to answer with
  `<<<TOOL_CALL>>>{"name":…,"arguments":{…}}<<<END>>>`. Several fallbacks are
  parsed too (XML-ish calls, patch blocks, `=== READ: path ===` markers), because
  a chat model will not always honour the format.
* **Plain-text file protocol.** If the model insists on narrating file contents,
  `=== FILE: path === … === END FILE: path ===` blocks are converted into
  `write` tool calls.
* **Incremental sending.** Thread state (session id, bytes already sent, sha1 of
  that prefix) is persisted to `quick-send-state.json`. Each turn sends only the
  new tail. If the prefix no longer matches — the agent rewrote its history, or
  the thread expired — a *new* thread is opened and the full history is sent once,
  never appended twice.
* **The 64 KB limit is handled without summarising code.** When one turn's new
  content does not fit in a frame, the relay sends the first N lines and appends a
  note telling the model to re-read the remainder with its own `read` tool.
  Summarising a file the model is about to edit is worse than sending less of it:
  the model then rewrites code it never saw.
* **Compression is a last resort**, used only for history bubbles that carry no
  tool results (and for a pasted request that alone exceeds the frame). It is
  chunked, cached by sha1, and never truncates mid-thought.
* **Images.** Screenshots in the conversation are uploaded as attachments, keyed
  by `(thread, sha256)` so a 130 KB image is not re-uploaded on every tool round.

## Configuration

Everything lives in `start.bat`; the defaults are the ones that survived real
sessions. The ones you are likely to touch:

| variable | default | meaning |
|---|---|---|
| `QUICK_WS_PORT` | `8767` | listen port |
| `QUICK_WS_TIMEOUT` | `120000` | ms per turn before `stop_generation` is sent |
| `QUICK_AGENT_MODE` | `smart` | `smart` = the app's routed model |
| `QUICK_THINKING` | `medium` | thinking budget hint |
| `QUICK_DELTA` | `1` | incremental sending; `0` = resend everything every turn |
| `QUICK_AUTO_TOKEN` | `1` | read the access token from the Credential Manager |
| `QUICK_HIST_CHARS` | `1200000` | history size that triggers one compaction |
| `QUICK_CONTEXT_TOKENS` | `auto` | what `/v1/models` reports; `auto` = the window the server reports, capped at 200000 |
| `QUICK_MAX_BYTES` | `60000` | soft byte budget per prompt (62.5 KB hard limit upstream) |
| `QUICK_WORKSPACE` | *unset* | optional folder to inline into the first turn; leave unset and the model reads files with its own tools |
| `QUICK_KEEPALIVE` | `0` | reuse one WebSocket per thread (skips TLS + handshake) |

## Diagnostics

Every probe is read-only unless it says otherwise; none of them touch your files.

| command | what it tells you |
|---|---|
| `handshake.bat` | 3 s: can we open the socket and `session_connect`? No prompt, no quota |
| `probe.bat` | one real question end-to-end (small quota cost) |
| `deltaprobe.bat` | does the server really remember the thread? (asks it to recall a number across two turns) |
| `tokenrefresh.bat` | reads the Credential Manager blob and prints the token shape |
| `credprobe.bat` | dumps the credential structure with values masked |
| `authscan.bat` | where credentials live on this machine, and what is in the Credential Manager |
| `ctxprobe.bat` | bisects how many characters fit in one frame (currently 64 KB) |
| `selftest.bat` | offline parser + state-machine assertions |

## Packaging

`build-exe.bat` does a syntax check, installs PyInstaller if needed, then builds
`dist\quick-proxy.exe` with `--onefile`. Put that exe next to `quick-auth.json`
and double-click it; the credential lookup still works because the exe searches
its own folder and up to three levels up.

What it does *not* remove: the Credential Manager dependency (that is the point —
it is how the token stays fresh).

## Known limits

* **64 KB per message.** Hard upstream limit. The relay splits around it, but very
  large single files still cost an extra `read` round.
* **The token dies after ~1 h** if the app is not running to refresh it. With
  `QUICK_AUTO_TOKEN=1` the relay rides on whatever the app stored; if the app has
  been closed for longer than the token lifetime, re-run `capture\refresh-auth.bat`.
* **`turn_usage` token counts are not real** (an `input_tokens` of `4` for a 30 KB
  prompt). Do not build budget logic on them; `context_window` in the same frame
  *is* real.
* **Windows-only** for the credential helpers. The proxy core is portable, but the
  auth path assumes the Credential Manager.
* **This is a reverse-engineered client.** A change on the service side can break
  it; the probes exist so you can tell *which* layer broke.

## Legal

Unofficial, not affiliated with or endorsed by Amazon. It is a protocol bridge for
interoperability, built by observing a client the author already had installed.
You need your own account; nothing here grants access to anything you could not
already use. No credentials, tokens or account data are included in this
repository — `.gitignore` blocks the files the app produces. You are responsible
for complying with the terms of any service you point this at. Provided as-is,
no warranty.

MIT licensed — see [LICENSE](LICENSE).

---

## 中文速览

`quickrelay` 把 Amazon Quick 桌面端已经登录的那个模型，包成一个本地
**OpenAI 兼容接口**（`http://127.0.0.1:8767/v1`），并把它吐出的纯文本翻译成
`tool_calls`，于是 Kilo Code / Cline 这类 agent 能真正读文件、改代码，而不是回一句
「我看不到你的设备」。

三步用起来：

1. `pip install mitmproxy`，双击 `capture\refresh-auth.bat` 抓一次凭据（退出 Quick
   → 重开 → 随便发一句话）。
2. 双击 `selftest.bat` 做离线自检，再双击 `start.bat` 起服务，**窗口不能关**。
3. 在 Kilo 里选「OpenAI Compatible」，Base URL 填 `http://127.0.0.1:8767/v1`，
   模型填 `smart`，API Key 随便填。

三个关键实现细节：增量发送（每轮只发新增，服务端自己接历史）、单条消息 64 KB
硬限（超了就分段发并让模型用 `read` 自己补齐，**不摘要代码**）、令牌从 Windows
凭据管理器读取（Quick 自己会续，不用每小时重抓）。

仅供学习协议用。请用你自己的账号，遵守服务条款；仓库里不含任何凭据。
