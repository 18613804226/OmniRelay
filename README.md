<div align="center">

# ⚡ quickrelay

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

`quickrelay` 监听 `http://127.0.0.1:8767/v1`，把每个请求转发到 Quick 应用自身的
WebSocket 聊天 API，再把流式返回的纯文本答案翻译成 OpenAI 的 `tool_calls`。

把 Kilo Code、Cline、Roo Code、Continue 或任何其他 OpenAI 兼容 agent 指向它，模型就会开始读写文件，而不是回一句「我看不到你的设备」。

> [!NOTE]
> 纯 Python 标准库实现，中继本身不需要 `pip install`。

```text
  agent（Kilo Code、Cline 等）          quickrelay                  Quick 桌面端
  ─────────────────────────────          ──────────                  ─────────────────
  POST /v1/chat/completions   ──────►    提示词构建       ──────►    wss://…/streaming/quickwork-chat-bidirectional-stream
  ◄────── SSE 文本 + tool_calls          帧解码           ◄──────    text_delta / turn_usage / text_complete
```

## ✨ 特性

| | |
|---|---|
| 🔌 **多协议端点** | OpenAI Chat / Anthropic Messages / OpenAI Responses / Google Gemini，流式与工具调用都支持 |
| 🔁 **增量发送** | thread 由服务端保存，每轮只发新增的尾部，不重复、不复读 |
| 📦 **绕开 64 KB 帧限制** | 超长内容按行截取并引导模型用自己的 `read` 工具补读，不摘要代码 |
| 🔑 **自动凭据续期** | 从 Windows 凭据管理器读取并续期令牌，无需每小时重新抓包 |
| 🖥️ **图形界面** | 概览 / 配置 / 供应商 / 用量 / 说明五个标签，实时日志与用量卡片 |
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

双击 `ui.bat`，或打包后的 `quick-ui.exe`。

</td>
<td width="50%" valign="top">

**⌨️ 命令行**

双击 `start.bat`，或在仓库根目录执行：

```powershell
python quick_proxy.py            # 默认打开图形界面
python quick_proxy.py --server   # 无界面，直接跑中继
```

</td>
</tr>
</table>

中继监听 `127.0.0.1:8767`（端口可在界面或 `start.bat` 中修改）。保持窗口 / 界面开着，它**就是**代理本身。

### 第 3 步：把 agent 指向它

| 字段 | 值 |
|---|---|
| provider | OpenAI Compatible |
| base URL | `http://127.0.0.1:8767/v1` |
| model | `smart`、`balance` 等，透传为 Quick 的 `agent_mode` |
| API key | 任意非空字符串 |

### 第 4 步：看它工作

`quick-proxy.log` 和凭据文件在同一目录。一轮对话正常时，日志里会出现：

```text
send mode=full  hist=7617 bytes delta=7617 bytes
send mode=delta hist=91300 bytes delta=5412 bytes     ← 只发新增的部分
prompt parts delta=5412 ctx=0 tools=459 instr=0 ask=239 bytes=6120
```

---

## 🖥️ 图形界面

优先用 Edge / Chrome 的「应用模式」弹出一个无地址栏的独立窗口（像桌面程序），没有浏览器时回退到默认浏览器；关闭窗口即退出。

界面采用 **Magpie 风格的分页**，包含 **概览 / 配置 / 供应商 / 用量 / 说明** 五个标签：

- ⚙️ **配置**：端口、`agent_mode`、超时、单帧上限、增量 / 自动凭据 / 复用连接等
- ▶️ **启停**：点「启动中继」拉起服务，「停止」关掉
- 📜 **日志**：深色日志区实时显示子进程输出
- 📊 **用量**：顶部卡片显示请求数、输入 / 输出 tokens、上下文窗口、已发送字节、线程数
- 🩺 **诊断**：「离线自检」「握手探针」「真实提问」按钮

配置保存在同目录的 `quick-ui.json`。

---

## 🧠 它如何让聊天模型表现得像 agent

| 机制 | 说明 |
|---|---|
| 🧾 **提示词里的工具契约** | agent 的工具列表会被转成一段紧凑的说明，要求模型用 `<<<TOOL_CALL>>>{"name":…,"arguments":{…}}<<<END>>>` 的形式作答。此外还会解析多种兜底格式（类 XML 调用、patch 块、`=== READ: path ===` 标记），因为聊天模型并不总会守格式 |
| 📄 **纯文本文件协议** | 如果模型坚持把文件内容直接叙述出来，`=== FILE: path === … === END FILE: path ===` 这样的块会被转换成 `write` 工具调用 |
| ➕ **增量发送** | thread 状态（session id、已发送字节数、这段前缀的 sha1）持久化到 `quick-send-state.json`，每轮只发送新增的尾部。前缀对不上（agent 重写了自己的历史，或 thread 过期）时，就**新开**一个 thread 并完整发送一次历史，绝不重复追加 |
| ✂️ **处理 64 KB 限制时不摘要代码** | 当某一轮的新内容装不进一帧时，中继发送前 N 行，并附加说明让模型用自己的 `read` 工具重新读取剩余部分。摘要一份模型马上就要编辑的文件，比少发一点更糟：模型会重写它从没见过的代码 |
| 🚫 **不把文件内容粘贴进提示词** | 有读写工具时只给路径，模型自己用 `read` 取原文；用户粘贴的文本原样发送，只去掉内联的图片 / base64（它们已作为附件上传） |
| 🗜️ **压缩是最后手段** | 只用于不携带工具结果的历史气泡（以及单条就超出帧上限的粘贴内容）。压缩按块进行、按 sha1 缓存，绝不会在思路中途截断 |
| 🖼️ **图片** | 对话里的截图作为附件上传，按 `(thread, sha256)` 去重，所以一张 130 KB 的图片不会在每一轮工具调用时重复上传 |

---

## ⚙️ 配置

所有配置都在 `start.bat` 里；默认值是经过真实会话检验后留下来的。你大概率会动到的几项：

| 变量 | 默认值 | 含义 |
|---|---|---|
| `QUICK_WS_PORT` | `8767` | 监听端口 |
| `QUICK_WS_TIMEOUT` | `120000` | 每轮超时（毫秒），超时后发送 `stop_generation` |
| `QUICK_AGENT_MODE` | `smart` | 默认模型模式；请求里的 `model` 字段优先（填 `balance` 即切换） |
| `QUICK_DIRECT_CHAT` | `0` | 直聊模式。`1` 走轻量通道（更简短但**看不到图片附件**），`0` 走完整通道（支持截图） |
| `QUICK_THINKING` | `medium` | 思考预算提示 |
| `QUICK_DELTA` | `1` | 增量发送；`0` = 每轮重发全部历史 |
| `QUICK_AUTO_TOKEN` | `1` | 从凭据管理器读取 access token 并续期；没有抓包文件时还会用它合成连接地址 |
| `QUICK_HIST_CHARS` | `1200000` | 触发一次历史压缩的历史大小 |
| `QUICK_CONTEXT_TOKENS` | `auto` | `/v1/models` 上报的上下文窗口；`auto` = 用服务端自报的窗口，上限 200000 |
| `QUICK_MAX_BYTES` | `60000` | 每个提示词的软字节预算（上游硬上限 62.5 KB） |
| `QUICK_WORKSPACE` | *未设置* | 可选：第一轮内联进提示词的目录；不设置时模型用自己的工具读取文件 |
| `QUICK_KEEPALIVE` | `0` | 每个 thread 复用一条 WebSocket（省掉 TLS + 握手） |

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

每轮结束会累计请求数、输入 / 输出 token、上下文窗口、已发送字节和线程数：

- 界面顶部卡片实时显示（每秒轮询）
- `GET http://127.0.0.1:8767/v1/stats` 返回同一份 JSON，方便脚本 / 客户端读取
- 同时落盘 `quick-stats.json`（同目录），界面在服务未启动时也能显示上次数据
- 每条请求另记 `quick-requests.jsonl`（时间、模型、模式、输入 / 输出 tokens、耗时），`GET /v1/requests?n=50` 读取最近 N 条，界面「用量统计」下方显示最近 6 条

> [!NOTE]
> Quick 的 `turn_usage` token 数不是真值（30 KB 提示词会报 `input_tokens=4`），界面在数值过小时按 3 字符 ≈ 1 token 估算；`context_window` 是服务端真实值。

---

## 🔗 兼容的客户端

中继实现的是标准 OpenAI 接口（`/v1/models`、`/v1/chat/completions`、SSE 流式、`tool_calls`），任何支持「自定义 base URL + API Key」的客户端都能接，例如 Kilo Code、Cline、Roo Code、Continue 等。

| 字段 | 值 |
|---|---|
| base URL | `http://127.0.0.1:8767/v1` |
| API key | 任意非空字符串 |
| model | `smart` / `balance`（透传为 Quick 的 `agent_mode`） |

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
| `quick_proxy.py` | 命令行入口，只负责导入运行时并调用 `main()`；`.bat` 和 PyInstaller 的入口保持不变 |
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
| `qr_ui.py` | HTML 图形界面（参考 Magpie：概览 / 配置 / 供应商 / 用量 / 说明） |
| `qr_icons.py` | 界面图标资源（ICO / PNG 的 base64 内嵌，打包时无需外部文件） |
| `scripts\*.bat` | 诊断 / 探针脚本（handshake、selftest、probe 等），日常入口仍是根目录的 `start.bat` / `ui.bat` |
| `assets\quick-ui.ico` | 打包用的图标源文件（多尺寸 16..256） |
| `state\` | 运行期产物：日志、令牌缓存、会话 id、用量与请求记录（自动生成，已 gitignore） |

`qr_runtime.py` 汇总导出了 `qr_common` / `qr_auth` / `qr_magpie` / `qr_ws` / `qr_workspace`；`qr_diagnostics` 由 `main()` 按需导入。各子模块按严格单向依赖组织，避免循环引用。PyInstaller 会沿 import 自动把 `qr_*.py` 打进同一个 exe。

---

## 📦 打包

`build-exe.bat` 会先做语法检查，按需安装 PyInstaller，然后构建两个产物：

| 产物 | 说明 |
|---|---|
| `dist\quick-proxy.exe` | 中继本体（`--onefile` 控制台程序） |
| `dist\quick-ui.exe` | 配置界面（`--onefile --noconsole`） |

把两个 exe 放同一目录，双击 `quick-ui.exe` 即可，界面会自动拉起旁边的 `quick-proxy.exe`，目标机不需要装 Python。机器上登录过 Quick 桌面端时，凭据从凭据管理器自动读取；若放了 `quick-auth.json`，exe 会搜索自己所在目录及最多三层上级目录。

> [!IMPORTANT]
> 打包**不能**去掉对凭据管理器的依赖（这正是设计目的：令牌靠它保持新鲜）。

**手动打包命令**（如不想用 `build-exe.bat`）：

```powershell
# 1. 安装 PyInstaller（界面窗口还需要 pywebview + pythonnet）
pip install --upgrade pyinstaller pywebview pythonnet

# 2. 打包中继本体（控制台程序）
python -m PyInstaller --onefile --clean --noconfirm --name quick-proxy --distpath dist --workpath build --specpath build quick_proxy.py

# 3. 打包界面程序（无控制台窗口；图标要写绝对路径）
python -m PyInstaller --onefile --noconsole --icon "$PWD\assets\quick-ui.ico" --collect-all webview --collect-all pythonnet --hidden-import clr --clean --noconfirm --name quick-ui --distpath dist --workpath build --specpath build qr_ui.py
```

---

## ⚠️ 已知限制

| 限制 | 说明 |
|---|---|
| **单条消息 64 KB** | 上游硬限制。中继会绕开它分段发送，但特别大的单个文件仍会多花一轮 `read` |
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