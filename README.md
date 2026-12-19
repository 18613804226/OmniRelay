<div align="center">

# ⚡ OmniRelay

**给 Amazon Quick 桌面端做的 OpenAI 兼容本地中继，让编码 agent 真正能操作工具**

![Python](https://img.shields.io/badge/Python-3.10%2B-3776AB?logo=python&logoColor=white)
![Platform](https://img.shields.io/badge/Platform-Windows%2010%2F11-0078D4?logo=windows&logoColor=white)
![Dependencies](https://img.shields.io/badge/依赖-零第三方包-2ea44f)
![License](https://img.shields.io/badge/License-MIT-yellow)

[为什么需要它](#-为什么需要它) ·
[快速开始](#-快速开始) ·
[工作原理](#-它如何让聊天模型表现得像-agent) ·
[配置](#️-配置) ·
[诊断](#-诊断) ·
[兼容客户端](#-兼容的客户端) ·
[打包](#-打包) ·
[已知限制](#️-已知限制)

</div>

---

`OmniRelay` 监听 `http://127.0.0.1:8767/v1`，把每个请求转发到 Quick 应用自身的
WebSocket 聊天 API，再把流式返回的纯文本答案翻译成 OpenAI 的 `tool_calls`。

把 Kilo Code、Cline、Roo Code、Continue 或任何其他 OpenAI 兼容 agent 指向它，模型就会开始读写文件，而不是回一句「我看不到你的设备」。

> [!NOTE]
> 纯 Python 标准库实现，中继本身不需要 `pip install`。

```text
  agent（Kilo Code、Cline 等）          OmniRelay                   Quick 桌面端
  ─────────────────────────────          ─────────                   ─────────────────
  POST /v1/chat/completions      ──────► 提示词构建       ──────►    wss://…/streaming/quickwork-chat-bidirectional-stream
  ◄────── SSE 思考 + 文本 + tool_calls   帧解码           ◄──────    thinking_delta / text_delta / turn_usage / text_complete
```

## ✨ 特性

| | |
|---|---|
| 🔌 **多协议端点** | OpenAI Chat / Anthropic Messages / OpenAI Responses / Google Gemini，流式与工具调用都支持 |
| 🔁 **增量发送** | thread 由服务端保存，每轮只发新增的尾部，不重复、不复读 |
| 📦 **绕开 64 KB 帧限制** | 增量发送 + 超长历史/工具输出自动上传云端 `text/plain` 附件（`QUICK_TEXT_ATTACH`），免截断 |
| 🧠 **思考流与断连止损** | 实时透传 `thinking_delta` → `reasoning_content`，长等待发 `ping` 保活，客户端断开立即发 `stop_generation` |
| 📊 **模型与缓存看板** | 实时显示服务端实际路由模型（`resolved_model`）与 Prompt 缓存命中率 |
| 🔑 **自动凭据续期** | 从 Windows 凭据管理器读取并续期令牌，无需每小时重新抓包 |
| 🖥️ **图形界面** | 原生桌面窗口（WebView2 优先），概览 / 配置 / 供应商 / 用量 / 说明五个标签，实时日志与用量卡片 |
| 🌐 **多上游与多账号** | 除内置 Quick 外，可加任意 OpenAI 兼容上游，失败自动轮询换号 |
| 🩺 **完整诊断工具** | 从握手到端到端提问，逐层判断到底是哪一层坏了 |

---

## 🤔 为什么需要它

Quick 桌面端是个聊天客户端：它通过 WebSocket 和服务通信，把内容渲染成 Markdown。
编码 agent 需要的恰好是另一种形态：一个返回 `tool_calls` 的 HTTP 端点，这样 agent 循环才能执行 `read`、`grep`、`edit`、`bash`。

把这两种形态接起来主要是翻译工作，外加三个容易踩错、一旦踩错要花好几天才能发现的协议事实：

| # | 协议事实 | 后果 |
|---|---|---|
| 1 | **单条消息帧硬上限 64 KB** | 更大的 `user_message` 帧会被 `FrameTooLarge` 拒绝，什么都不会送达；该帧类型也没有分块变体 |
| 2 | **服务端保存着 thread** | 第一轮之后只需要发送**新增的那一小段**；重发完整历史会让模型复读，而且每一轮都很慢 |
| 3 | **WebSocket URL 里的令牌不透明且短命（约 1 小时）** | 应用会在 Windows 凭据管理器中保存一份可续期的副本，所以中继从那里读取，而不是要求你每小时重新抓包 |

帧类型和上述数字的依据见 [`docs/protocol.md`](docs/protocol.md)。

---

## 🚀 快速开始

### 环境要求

| | |
|---|---|
| 操作系统 | Windows 10/11（凭据管理器 + DPAPI 路径仅 Windows 支持） |
| Python | 3.10 或更新版本，中继不需要任何第三方包 |
| 应用 | Quick 桌面端，并登录过**你自己的**账号 |
| mitmproxy | `pip install mitmproxy`，**可选**，仅当凭据管理器里没有 Quick 凭据时才需要抓一次 |

### 第 0 步：验证凭据

登录过 Quick 桌面端就**不用抓包**。凭据管理器里存着 `tenant_url`、可续期的 `refresh_token` 和 `client_id` / `client_secret`，中继会自己拼出 WebSocket 地址（`tenant_url` + 固定 ws 路径 + 凭据令牌），并在令牌快过期时用 OIDC 续期。

```bat
scripts\handshake.bat
```

输出 `HANDSHAKE OK` 就直接跳到第 1 步。

<details>
<summary><b>凭据管理器里没有 Quick 凭据？（从没登录过，或手动清过）</b></summary>

<br>

需要抓一次包：

```bat
pip install mitmproxy
```

然后双击 `capture\refresh-auth.bat`。它会把 Windows 代理设为 `127.0.0.1:8888`，启动 `mitmdump`，要求你：

1. 退出 Quick 应用
2. 重新打开
3. 随便发一条消息

这次握手会重写仓库根目录下的 `quick-auth.json`。

</details>

### 第 1 步：离线检查解析器

双击 `scripts\selftest.bat`，包括语法检查以及解析器和发送状态的断言，不联网、不消耗额度。

### 第 2 步：启动中继

两种方式任选其一：

<table>
<tr>
<td width="50%" valign="top">

**🖥️ 图形界面（推荐手动调参）**

双击 `ui.bat`，或打包后的一体化单文件 `OmniRelay.exe`。

</td>
<td width="50%" valign="top">

**⌨️ 命令行**

双击 `start.bat`，或在仓库根目录执行：

```powershell
python quick_proxy.py            # 默认打开图形界面
python quick_proxy.py --server   # 无界面，直接跑中继
# 单 exe 同样支持：OmniRelay.exe --server / --selftest
```

</td>
</tr>
</table>

中继监听 `127.0.0.1:8767`（监听地址和端口可在界面或 `start.bat` 中修改；把监听地址改成 `0.0.0.0` 后，局域网其他设备可用 `http://<本机局域网 IP>:8767/v1` 访问，需放行 Windows 防火墙对应入站端口）。保持窗口 / 界面开着，它**就是**代理本身。

### 第 3 步：把 agent 指向它

| 字段 | 值 |
|---|---|
| provider | OpenAI Compatible |
| base URL | `http://127.0.0.1:8767/v1` |
| model | `smart`、`balanced`、`fast`（不区分大小写，`balance` 自动兼容为 `balanced`；填 `quick-client` 则使用界面/环境变量里的默认模式） |
| API key | 任意非空字符串 |

### 第 4 步：看它工作

运行日志写在 `state\quick-proxy.log`（打包版在 `OmniRelay.exe` 同级的 `state\` 下）。一轮对话正常时，日志里会出现：

```text
magpie resume: via=strict msgs=47 scope=560c3b9e tail=f0795b7e
magpie turn: reused=True preamble=616B text=1195B wire=1813B images=0/0 text_att=0 pre_compact=False thread=28a2db12
magpie reply: reused=True text_len=0 calls=1 notes=0 dropped=None truncated=False arg_errors=0 blocked=False
```

---

## 🖥️ 图形界面

优先通过 `pywebview` 打开原生桌面窗口（任务栏与标题栏直接使用应用图标），不可用时回退到 Edge / Chrome 的「应用模式」独立窗口或默认浏览器。

界面采用 **Magpie 风格的分页**，包含 **概览 / 配置 / 供应商 / 用量 / 说明** 五个标签：

- ⚙️ **配置**：监听地址、端口、默认模式（`smart` / `balanced` / `fast`）、思考强度、超时、单帧上限、增量 / 自动凭据 / 复用连接 / 转发思考过程 / 超长文本走附件 / 直聊模式等（**修改任意配置或开关后，需重启中继「停止 → 启动中继」才会保存并生效**）
- ▶️ **启停**：点「启动中继」保存配置并拉起服务，「停止」关掉并清理残留端口进程
- 📜 **日志**：深色日志区实时显示子进程输出
- 📊 **用量**：顶部卡片显示请求数、输入 / 输出 tokens、上下文窗口、已发送字节、线程数；副标题显示实际服务模型与缓存命中率
- 🩺 **诊断**：「离线自检」「握手探针」「真实提问」按钮

配置保存在 `state\quick-ui.json`。

---

## 🧠 它如何让聊天模型表现得像 agent

| 机制 | 说明 |
|---|---|
| 🧾 **Magpie 工具调用协议** | 带工具的请求在首次与定期重锚轮发送完整工具定义，续轮仅发送精简提醒；要求模型用 `<tool_call>{"name":…,"arguments":{…}}</tool_call>` 作答并实时流式剥离标签转成 OpenAI `tool_calls`，同时对参数类型与常见别名做 schema 回修，并抢救误走原生通道的客户端工具调用 |
| ➕ **增量发送与锚定续接** | 基于链式消息哈希与回复锚点将会话持久化到 `state\quick-sessions.json`（无工具对话走 `state\quick-send-state.json`），每轮只发送新增尾部；若客户端改写旧历史导致哈希断开，按 reply/tail 或会话键兜底续接，thread 失效时才开新 thread 整段重发 |
| 📎 **超长内容自动转云端附件** | 开启 `QUICK_TEXT_ATTACH`（默认开）且单帧超过 64 KB 时，自动把完整对话或本轮增量（完整保留历史工具输出，上限默认 2 MB）上传为云端 `text/plain` 附件，正文只发精简路径桩引导模型先读完附件再作答；仅上传失败或开启直聊模式时才降级为内联截断 |
| 🚫 **不把文件内容粘贴进提示词** | 带工具链路让模型自己用 `read` 取原文；无工具请求可由工作区检索注入相关文件；常规瘦身只剥离 `bash` 等输出里的 ANSI 控制符与重复行，`read` 返回的代码逐字保留 |
| 🖼️ **图片内联与云端上传** | ≤ 24 KB 且预算充裕的小图直接内联进帧（零 HTTP 耗时）；大图走 `upload-attachment` → DLP 扫描 → 工作区注册，并按 `(thread, sha256)` 去重，避免多轮重复上传 |
| 🛡️ **保活、思考流与断连止损** | 长等待期间每 25 秒发一次 `ping` 心跳避免 `IDLE_TIMEOUT`；实时透传 `thinking_delta` 为 `reasoning_content`；下游客户端断开时立刻发送 `stop_generation` 中止服务端生成 |

---

## ⚙️ 配置

环境变量可在界面「配置」页设置，命令行启动时也在 `start.bat` 里配置；常用项：

| 变量 | 默认值 | 含义 |
|---|---|---|
| `QUICK_WS_HOST` | `127.0.0.1` | 监听地址。`127.0.0.1` = 仅本机；`0.0.0.0` = 局域网可访问（其他设备用本机局域网 IP 连接，需放行防火墙；局域网内知道地址即可调用，注意配额风险，不要映射到公网） |
| `QUICK_WS_PORT` | `8767` | 监听端口 |
| `QUICK_WS_TIMEOUT` | `300000` | 每轮超时（毫秒，默认 5 分钟），超时后发送 `stop_generation` |
| `QUICK_AGENT_MODE` | `smart` | 默认模型模式；请求里的 `model` 字段优先（支持 `smart` / `balanced` / `fast`，不区分大小写，`balance` 兼容为 `balanced`） |
| `QUICK_THINKING` | `medium` | 思考强度（`low` / `medium` / `high`） |
| `QUICK_REASONING` | `1` | `1` = 流式透传思考过程为 `reasoning_content`，`0` = 关闭 |
| `QUICK_TEXT_ATTACH` | `1` | `1` = 超 64 KB 自动上传云端 `text/plain` 附件避免截断（直聊模式开启时禁用） |
| `QUICK_TEXT_ATTACH_MAX` | `2097152` | 云端文本附件的最大渲染字节数（默认 2 MB） |
| `QUICK_DIRECT_CHAT` | `0` | 直聊模式。`1` 走轻量通道（更简短但**看不到图片和文本附件**），`0` 走完整通道 |
| `QUICK_DELTA` | `1` | 增量发送；`0` = 每轮重发全部历史 |
| `QUICK_AUTO_TOKEN` | `1` | 从凭据管理器读取 access token 并续期；没有抓包文件时还会用它合成连接地址 |
| `QUICK_HIST_CHARS` | `1200000` | 无工具链路的触发历史压缩阈值 |
| `QUICK_CONTEXT_TOKENS` | `auto` | `/v1/models` 上报的上下文窗口；`auto` = 用服务端自报的窗口，上限 200000 |
| `QUICK_MAX_BYTES` | `60000` | 每个提示词的软字节预算（上游硬上限 62.5 KB） |
| `QUICK_WORKSPACE` | *未设置* | 可选：无工具首轮内联的目录，留空时带工具链路会自动从客户端消息探测并由模型按需 `read` |
| `QUICK_KEEPALIVE` | `1` | 每个 thread 复用一条 WebSocket（省掉 TLS + 握手和每轮历史回放；`0` 关闭） |
| `QUICK_PING_INTERVAL` | `25` | 长等待期间 WebSocket `ping` 心跳间隔（秒） |

---

## 🩺 诊断

除特别说明外，每个探针都是只读的，都不会碰你的文件。

| 命令 | 它能告诉你什么 | 耗额度 |
|---|---|:---:|
| `scripts\handshake.bat` | 3 秒内：能否打开 socket 并完成 `session_connect`？不发提示词 | 否 |
| `scripts\selftest.bat` | 离线解析器 + 状态机断言 | 否 |
| `scripts\tokenrefresh.bat` | 读取凭据管理器中的 blob 并打印令牌结构 | 否 |
| `scripts\credprobe.bat` | 导出凭据结构，敏感值打码 | 否 |
| `scripts\authscan.bat` | 凭据在这台机器上的位置，以及凭据管理器里有什么 | 否 |
| `scripts\ctxprobe.bat` | 二分测出单帧能装多少字符（目前是 64 KB） | 少量 |
| `scripts\probe.bat` | 端到端问一个真实问题 | 少量 |
| `scripts\deltaprobe.bat` | 服务端真的记得这个 thread 吗？（要求它跨两轮回忆一个数字） | 少量 |

---

## 📊 用量统计

每轮结束会累计请求数、输入 / 输出 token、上下文窗口、已发送字节、线程数、实际服务模型（`resolved_model`）与缓存读写 token（`cache_read_tokens` / `cache_write_tokens`）：

- 界面顶部卡片和概览状态栏实时显示（每秒轮询）
- `GET http://127.0.0.1:8767/v1/stats` 返回同一份 JSON，方便脚本 / 客户端读取
- 同时落盘 `state\quick-stats.json`，界面在服务未启动时也能显示上次数据
- 每条请求另记 `state\quick-requests.jsonl`（时间、请求模型、实际模型、模式、输入 / 输出 tokens、缓存命中、耗时），`GET /v1/requests?n=50` 读取最近 N 条，界面「概览」下方显示最近 5 条，「用量」标签展示完整历史表

> [!NOTE]
> Quick 的 `turn_usage` token 数不是真值（30 KB 提示词会报 `input_tokens=4`），界面在数值过小时按 3 字符 ≈ 1 token 估算；`context_window` 是服务端真实值。

---

## 🔗 兼容的客户端

中继实现的是标准 OpenAI 接口（`/v1/models`、`/v1/chat/completions`、SSE 流式、`tool_calls`），任何支持「自定义 base URL + API Key」的客户端都能接，例如 Kilo Code、Cline、Roo Code、Continue 等。

| 字段 | 值 |
|---|---|
| base URL | `http://127.0.0.1:8767/v1` |
| API key | 任意非空字符串 |
| model | `smart` / `balanced` / `fast`（透传为 Quick 的 `agent_mode`） |

### 多协议端点

由 `qr_protocols.py` 翻译到内部 OpenAI 链路，流式 / 工具调用都支持：

| 客户端协议 | 端点 |
|---|---|
| OpenAI Chat | `/v1/chat/completions` |
| Anthropic Messages | `/v1/messages`、`/v1/messages/count_tokens` |
| OpenAI Responses | `/v1/responses`（支持 `previous_response_id` 续接） |
| Google Gemini | `/v1beta/models/<model>:generateContent`、`:streamGenerateContent`、`:countTokens`、`/v1beta/models` |

已覆盖：`tool_choice`（auto / any / tool / required / none）、`stop_sequences`、`generationConfig`（temperature / topP / maxOutputTokens / stop）、Responses 完整流式事件、Gemini 模型列表与 token 计数。

### 一键写入 Agent 配置

只改一个键，保留注释 / 顺序，原子写：

```powershell
python quick_proxy.py --setup-agent kilo    # Kilo Code
python quick_proxy.py --setup-agent cline   # Cline
```

<details>
<summary><b>🌐 多上游 Provider 与多账号轮询</b></summary>

<br>

配置文件 `quick-providers.json`（默认只有内置 Quick）。加一个 OpenAI 兼容上游：

```json
{"default":"quick","providers":[
  {"id":"quick","type":"quick"},
  {"id":"deepseek","type":"openai","base_url":"https://api.deepseek.com/v1","key":"sk-…"}
]}
```

之后请求 model 填 `deepseek/deepseek-chat` 即走该上游；不填前缀走 default。

**多账号轮询**（401 / 403 / 429 / 5xx 自动换下一个）：

```json
{"id":"deepseek","type":"openai","base_url":"https://api.deepseek.com/v1",
 "accounts":[{"key":"sk-…"},{"key":"sk-…"}]}
```

</details>

<details>
<summary><b>🔒 可选 TLS（给 WPS 灵犀 / QCoder 这类写死域名的客户端做反代）</b></summary>

<br>

```powershell
$env:QUICK_TLS_CERT="C:\\path\\cert.pem"; $env:QUICK_TLS_KEY="C:\\path\\key.pem"
python quick_proxy.py --server
```

再把 hosts 里对应域名指到 `127.0.0.1`，客户端信任该证书即可。

</details>

<details>
<summary><b>🧩 通用适配与路径规则</b></summary>

<br>

- 若某客户端只认 `/v1` 结尾，或要求 `/chat/completions` 全路径，按它的填写规则调整即可，协议层无需改动。
- **通用适配**：任何 POST 路径都会尝试解析 `messages` / `input` / `prompt` / `query` / `content`，能对上就直接服务；认不出的请求会把路径和字段记到 `quick-client.jsonl`（与 `quick-proxy.log` 同目录），照着它补一个固定适配即可。

</details>

---

## 🗂️ 代码结构

| 文件 | 作用 |
|---|---|
| `quick_proxy.py` | 统一入口（默认打开界面，带 `--server` / `--selftest` 等参数走命令行）；同时作为一体化 `OmniRelay.exe` 的打包入口 |
| `qr_runtime.py` | HTTP / SSE 服务与多协议路由调度，并向下导出各子模块符号以保持兼容 |
| `qr_magpie.py` | Magpie 工具调用协议、流式标签解析、Schema 校验与会话存储 |
| `qr_ws.py` | RFC6455 WebSocket 客户端、Quick 帧编解码、连接池与轮次驱动 |
| `qr_workspace.py` | 工作区检索、消息瘦身、图片提取、历史压缩与兼容解析 |
| `qr_common.py` | 共享的路径、环境配置、日志轮转、原子写、发送状态与 HTTP 工具 |
| `qr_auth.py` | 凭据读取、连接配置、access token 读取与续期 |
| `qr_diagnostics.py` | 离线 `selftest` 和只读探针（`--probe`、`--authscan` 等） |
| `qr_protocols.py` | Anthropic Messages / OpenAI Responses / Gemini → OpenAI Chat 的协议翻译 |
| `qr_providers.py` | 多上游 Provider 抽象（quick / 任意 OpenAI 兼容 URL） |
| `qr_agents.py` | 把 base URL / model 写进 Kilo Code、Cline 的配置（保留注释） |
| `qr_ui.py` | HTML 图形界面（WebView2 原生窗口 / 浏览器应用模式；概览 / 配置 / 供应商 / 用量 / 说明） |
| `qr_icons.py` | 界面图标资源（ICO / PNG 的 base64 内嵌，打包时无需外部文件） |
| `scripts\*.bat` | 诊断 / 探针脚本（handshake、selftest、probe 等），日常入口仍是根目录的 `start.bat` / `ui.bat` |
| `assets\quick-ui.ico` | 打包用的图标源文件（多尺寸 16..256） |
| `state\` | 运行期产物：日志、UI 配置、令牌缓存、会话 id、用量与请求记录（自动生成，已 gitignore） |

`qr_runtime.py` 汇总导出了 `qr_common` / `qr_auth` / `qr_magpie` / `qr_ws` / `qr_workspace`；`qr_diagnostics` 由 `main()` 按需导入。各子模块按严格单向依赖组织，避免循环引用。PyInstaller 会沿 import 自动把 `qr_*.py` 打进同一个 exe。

---

## 📦 打包

`build-exe.bat` 会先做语法检查，按需安装 PyInstaller，然后构建单文件可执行程序：

| 产物 | 说明 |
|---|---|
| `dist\OmniRelay.exe` | 一体化单文件程序（`--onefile --noconsole`）：双击打开配置界面，点击「启动中继」自动拉起自身 `--server` 子进程；也可在命令行加 `--server` / `--selftest` / `--probe` 运行 |

直接把 `OmniRelay.exe` 放到任意目录双击即可，目标机不需要装 Python。机器上登录过 Quick 桌面端时，凭据从凭据管理器自动读取；若放了 `quick-auth.json`，exe 会搜索自己所在目录及最多三层上级目录。

> [!IMPORTANT]
> 打包**不能**去掉对凭据管理器的依赖（这正是设计目的：令牌靠它保持新鲜）。

**手动打包命令**（如不想用 `build-exe.bat`）：

```powershell
# 1. 安装 PyInstaller（界面窗口还需要 pywebview + pythonnet）
pip install --upgrade pyinstaller pywebview pythonnet

# 2. 生成 Windows 版本属性文件
python scripts\make_version_info.py --out "$PWD\build\version_info.txt"

# 3. 打包一体化单文件 OmniRelay.exe（图标和版本文件要写绝对路径）
python -m PyInstaller --onefile --noconsole --icon "$PWD\assets\quick-ui.ico" --version-file "$PWD\build\version_info.txt" --collect-all webview --collect-all pythonnet --hidden-import clr --hidden-import qr_ui --hidden-import qr_diagnostics --clean --noconfirm --name OmniRelay --distpath "$PWD\dist" --workpath "$PWD\build" --specpath "$PWD\build" "$PWD\quick_proxy.py"
```

### 🚀 版本管理与自动发版

- **统一版本号**：`qr_common.py` 里的 `APP_VERSION`（当前 `0.0.20`）会自动同步到界面标题与徽章、`quick_proxy.py --version` 输出以及 Windows `.exe` 文件属性。
- **GitHub Actions 自动发版**（[`.github/workflows/release.yml`](.github/workflows/release.yml)）：推送 `v*` 标签后自动在 Windows runner 编译 `OmniRelay.exe`、校验 `ProductVersion`、生成 `.sha256` 并发布到 **GitHub Releases**：

```bash
# 1. 提交并推送代码
git add .
git commit -m "release: v0.0.20"
git push

# 2. 打标签并推送触发自动发版
git tag v0.0.20
git push origin v0.0.20
```

如需对同一版本号重新打包，可删掉旧标签后重推：

```bash
git tag -d v0.0.20
git push origin :refs/tags/v0.0.20
git tag v0.0.20
git push origin v0.0.20
```

如只想试打一次包而不发布 Release，可在 GitHub 仓库的 **Actions → Release OmniRelay.exe → Run workflow** 手动触发，在运行结果的 **Artifacts** 下载。

---

## ⚠️ 已知限制

| 限制 | 说明 |
|---|---|
| **单条消息 64 KB** | 上游硬限制。中继会通过增量发送和云端 `.txt` 附件（`QUICK_TEXT_ATTACH`）绕开它，大附件场景会额外花一轮上传与模型读取 |
| **令牌约 1 小时后失效** | 除非应用在运行并刷新它。`QUICK_AUTO_TOKEN`（默认开）会从凭据管理器读取并续期；只有凭据管理器里没有 Quick 凭据时才需要跑一次 `capture\refresh-auth.bat` |
| **`turn_usage` 的 token 计数不是真的** | 30 KB 的提示词会报 `input_tokens` 为 `4`。不要基于它做预算逻辑；同一帧里的 `context_window` **是**真实的 |
| **仅 Windows 支持凭据相关功能** | 代理核心本身可移植，但认证路径假定存在凭据管理器 |
| **逆向实现的客户端** | 服务端一旦改动就可能失效；这些探针的存在就是为了让你判断**哪一层**坏了 |
| **上游身份冲突** | Quick 会把客户端系统提示里的「你是 Kilo / 某个模型」当作注入并拒答；中继在发送前会把这类身份句中性化成通用助手描述（工具协议原样保留），日志里会打 `system prompt neutralized` |
| **TLS / 域名反代** | 已支持（`QUICK_TLS_CERT` / `QUICK_TLS_KEY`），但需要自行准备证书并在 hosts 里把目标域名指到 `127.0.0.1`，客户端需信任该证书 |

---

## ⚖️ 法律声明

非官方项目，与 Amazon 无关联，也未获其认可。它是为了互操作性而构建的协议桥，通过观察作者已安装的客户端实现。

你需要自己的账号；本项目不会授予你任何你本来无法使用的访问权限。仓库中不包含任何凭据、令牌或账号数据，`.gitignore` 会拦截应用生成的文件。你有责任遵守你所指向的任何服务的条款。按现状提供，不附带任何担保。

MIT 许可，见 [LICENSE](LICENSE)。