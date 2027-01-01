<p align="center">
  <img src="docs/assets/gemini-web-mcp-banner.svg" alt="Gemini Web MCP" width="100%">
</p>

<h1 align="center">Gemini Web MCP Server (0.25.37)</h1>

<p align="center">
  <a href="https://github.com/Luckycat133/gemini-web-mcp/actions/workflows/ci.yml"><img alt="CI" src="https://github.com/Luckycat133/gemini-web-mcp/actions/workflows/ci.yml/badge.svg"></a>
  <a href="https://github.com/Luckycat133/gemini-web-mcp/releases/latest"><img alt="Release" src="https://img.shields.io/github/v/release/Luckycat133/gemini-web-mcp?color=1F8A70"></a>
  <a href="https://github.com/Luckycat133/gemini-web-mcp/tree/main/.agents/skills/gemini-web-mcp"><img alt="Codex Skill" src="https://img.shields.io/badge/Codex%20Skill-installable-0B6BFF"></a>
  <a href="https://www.gnu.org/licenses/agpl-3.0.html"><img alt="License" src="https://img.shields.io/badge/License-AGPL--3.0--only-blue.svg"></a>
  <a href="docs/changelog.md"><img alt="Verified" src="https://img.shields.io/badge/tests-CI%20verified-1F8A70"></a>
</p>

<p align="center">
  <a href="README.md">English</a> · <strong>简体中文</strong>
</p>

> **想要原生 macOS 图形界面？** 试试 **[Gemini Web Studio](https://github.com/Luckycat133/gemini-web-app)**（[下载最新 DMG/ZIP](https://github.com/Luckycat133/gemini-web-app/releases/latest)）——原生 macOS 14+ SwiftUI 桌面端与菜单栏控制中心，一键安装管理 `api`/`mcp`/`approve`、实时监控 Gemini 4（`Auto`/`Helium`/`Neon`/`Carbon`）并发队列、高可读日志与一键刷新 Cookie。

> [!NOTE]
> **非官方本地研究工具：** 与 Google 无关，基于逆向工程的 Gemini Web 行为实现，可能违反 Google 服务条款并存在账号受限风险（生产或合规场景请使用官方 Gemini / Vertex AI API）。全程 100% 本地运行（`127.0.0.1`）、零遥测，会话 Cookie 与请求数据仅保留在本机。

基于 Gemini Web 网页版逆向工程的 MCP 服务器，支持 Claude Desktop、VS Code 等任何 MCP/Skills 兼容的 AI 应用，现已完整支持 **Nano Banana 3**（`1K`/`2K`、5 画幅、GIF、多图参考编辑）、**Gemini Omni** 视频（`10s`/`15s`、最多 5 张参考图、上传视频编辑/混剪、Video GIF）与 **Lyria 3.5** 音乐（含 Photo-to-Music）。

### 模块化生态与桌面端 App
- **[Gemini Web Studio（`gemini-web-app`）](https://github.com/Luckycat133/gemini-web-app)**：原生 macOS 14+ SwiftUI 桌面端与菜单栏控制中心，支持 `api` / `mcp` / `approve` 独立安装配置、实时队列与并发调度（`max_concurrency` / `max_queue`）、高可读日志、内置 Cookie 刷新，并提供 [Open Control Plane HTTP API v1 规范](https://github.com/Luckycat133/gemini-web-app/blob/main/docs/CONTROL_PLANE_SPEC.md) 供社区开发 Windows / Web / TUI 客户端。
- **[gemini-web-gateway](https://github.com/Luckycat133/gemini-web-gateway)**：独立本地 Anthropic（`/v1/messages`）+ OpenAI（`/v1/chat/completions`、`/v1/images/generations`、`/v1/images/edits`）HTTP 网关。

---

遇到请求限流时，可用 `check-quota` 查看账号余额。有明确的冷却时间时按提示等待；原因或重试时间不明时，可等约 10 分钟，或在低峰期重试一次。还在运行或结果待核实的任务，继续用原来的 `operation_id` 调用 `get-operation`。额度查询会在已知的本地浏览器冷却结束后重新初始化一次。

## MCP 协议兼容性

本服务器通过专用 `MCPServer` 适配层，把 discovery、版本协商、JSON-RPC 帧、旧式 `initialize` 握手、结果校验和结构化协议错误委托给官方 `mcp` Python SDK v2。仓库不自建协议栈；`error_handler.py` 里的 `NO_COOKIE` / `INVALID_COOKIE` / `SESSION_NOT_FOUND` 等是工具结果中的应用层错误，不是 JSON-RPC 协议错误。

当前运行时支持范围是 `mcp>=2,<3` 与 `mcp-types>=2,<3`。CI 同时覆盖协议 `2026-07-28` 的 `server/discover` 客户端，以及通过 `2025-11-25` initialize 路径接入的兼容客户端。统一工具只返回一个文本块，类型化证据保存在 `_meta.domain_result`。兼容目录继续声明 `outputSchema`，并返回经过校验的 `structuredContent`。SDK v1 的维护截止日期和完整客户端兼容边界见 [兼容政策](docs/mcp-sdk-compatibility.md)。

---

## ✨ 主要功能

HTTP Chat 保留上游 1095 错误正文及所选模型。文本附件与 SDK 生成共用串行通道，避免其他请求关闭 SDK 连接时中断上传；不带附件的 Helium Chat（兼容旧 `hydrogen` 别名）仍可并发。 排队和生成中的轮次会保护远端对话及串行锁，避免被闲置清理删除；结果未核实的原任务继续保留。

当前源码版本为 `0.25.37`。稳定版本发布在 `main` 分支，日常迭代在 `dev` 分支。历史 [0.3.0](https://github.com/Luckycat133/gemini-web-mcp/releases/tag/v0.3.0) 与较早的 [0.2.2 接口与存储历史](docs/version-history.md#022---2026-10-25) 继续保留。切换已有安装前请先阅读 [源码集成说明](docs/source-update-integration.md)。

本项目统一暴露两个命令入口：`gemini-web-mcp`（8 个动宾结构 MCP 工具：`ask-gemini`、`generate-image`、`generate-video`、`generate-music`、`run-research`、`run-task`、`get-operation`、`check-quota`）与 `gemini-web-cli`（账号、历史、Notebook、Task 与清理管理 CLI）。本地 Anthropic/OpenAI 兼容 HTTP 网关已独立为 [`gemini-web-gateway`](https://github.com/Luckycat133/gemini-web-gateway)，保留原生临时对话、纯 Chat `/v1/processSession` 通道、不自动切换通道或模型、粘性提示词缓存和并发排队控制。

`ask-gemini` 支持纯文本、多模态 `inputs`（图片/文件/URL/文本）及基于 Notebook 来源的聊天；`run-task` 启动后台 Task（默认自动批准交互式确认卡片）。长耗时工具均支持通过 MCP `notifications/progress` 上报等待进度，并在等待超时后返回可恢复的 `operation_id`，通过 `get-operation` 无重复重发地查询状态与完整产物。`check-quota` 直接调用 `GET_USAGE_INFO` 返回 5 小时与每周额度剩余/总量、百分比与重置时间。

`ask-gemini` 的普通聊天、混合输入和多轮会话等待 Gemini 回答，MCP 不设置生成时限。统一工具面的 Notebook 聊天、Task、Deep Research 和媒体生成默认立即返回 `operation_id`。`wait_seconds` 只控制这次查询等多久；重连后可用同一个 ID 继续调用 `get-operation`。

统一工具只返回一份正文。后台任务先给操作 ID 和状态，查询结果直接提供需要的文件路径、产物 ID 或确认卡字段。机器可从 `_meta.domain_result` 读取类型化证据。

默认 `gemini-web-cli` 提供历史、Notebook、Task、额度与清理等本地管理能力；兼容旧目录可通过 `GEMINI_TOOLS=... python -m src.server` 显式启动。详见 [Notebook、聊天与 Task 工作流](docs/notebook-task-workflows.md)和[网页版功能实测矩阵](docs/web-feature-coverage.md)。

### 🤖 模型支持
- **flash** / **fast** → 兼容默认，优先当前账号发现的 Helium（`氦`，保留旧 `hydrogen` / `氢` 别名兼容）
- **helium** / **neon** / **carbon**（含旧 `hydrogen` → `helium` 别名）→ 精确匹配当前账号注册表并校验套餐
- **auto** / **自动** → 当前账号的自动 Chat 选择，不用于 Task 或媒体
- 旧 **pro** / **argon** 只有账号仍返回对应家族时才可用，不静默替换为 Neon
- **flash-lite** → 受运行时额度证据门控的兼容候选
- 思考等级接受 `low` / `medium` / `high`，请求体与模型请求头同步使用已验证的三档选择；`standard` / `extended` 兼容低／高
- 不自动选择 3.1 Pro；Flash-Lite 由运行时限制为基础 Flash 额度耗尽后的快速文本／搜索降级，且不可选思考强度
- **thinking** 仍保留为旧兼容别名
- `learning_mode` 可触发网页 `学习辅导` companion：互动测验、抽认卡、模拟测试、备考/学习指南

### 🎨 媒体生成
- **图像**: 默认发现的 Helium（兼容旧 `hydrogen` 别名），保留显式可用聊天模型选择；图像生成器版本只依据实际上游证据，Pro redo 是后续网页操作
- **视频** `gemini_generate_video` 默认用发现的 Helium（兼容旧 `hydrogen` 别名）进入原生网页 composer／ProcessSession（Gemini Omni），填写提示后核验模型再发送一次。保留 10／15 秒与横／竖参数，当前网页无法提供时拒绝。完成以可验证的视频文件为准
- **音乐**: 同样默认使用原生浏览器路线，产物可为带已验证音轨的 MP4，不保证 MP3。生成器版本以实际返回证据为准，不把单次成功外推为所有模型、时长和账号均可用

只有本地产物经校验保存，或已确认上游明确拒绝后，才会自动清理媒体会话。读回重试用尽时，可用原来的 `operation_id` 继续获取结果。

原生音乐／视频需要 Chrome／Chromium；显式 `GEMINI_WEB_MEDIA_TRANSPORT=sdk` 保留 SDK 兼容路线，图片不受影响。授权安装版MCP测试已保存可用的Hydrogen／Neon视频与音乐，包括明确选择Low／Short／Instrumental的Neon音乐，并有独立文件QA和清理证据；其他请求仍有拒绝、乐谱或提交前错误，不外推全部模型、选项与提示均成功。恢复结果保留原操作及生成身份，逐包证据和限制见[当前诊断](docs/live-media-diagnosis-2026-11-22.md)。

原生网页视频可传一张本地 `image_path`，Send 前必须上传并核验同一参考图预览；附件缺失、变化或无法核验就拒绝发送。独立记录的Carbon补测已保存 10.026667 秒参考视频，主入口 `background=false` 首次返回 local 且清理完成。兼容主入口／compact 原生调用复用受保护操作，超时返回原句柄；结果未知或保存失败不清理远端。[参数与恢复合同](docs/api-reference.md)

用户明确要短曲／纯音乐时，可传 `music_duration="short"`、`music_vocals="instrumental"`；其余选项留空保留网页实际默认。时长还接受 `standard`，人声接受 `vocals`／`auto`。显式 SDK 路线会在派发前拒绝这些选项，不静默忽略。当前交付包已包含这些合同，实际生成仍可能拒绝或超时。

[19项同包报告](docs/live-model-matrix-2026-11-22.md)与[独立补测](docs/live-model-followup-2026-11-22.md)保留各自成功和失败，包含有序参考图、真实保存产物续编及参考视频。[当前诊断](docs/live-media-diagnosis-2026-11-22.md)另记提示、鉴权、模型选择和恢复修复，并保留实际构建身份。每个活动客户端连接都需独立验证重载和真实调用；共享运行时切换不证明既有App连接已加载新包。

音乐和 Deep Research 入参默认 `thinking_level="standard"`；原生媒体保留网页默认，不将其等同 Low，显式等级另行选择并核验实际 UI。Chat／SDK 行为保持原合同，研究恢复沿用原请求等级。思考等级不标识媒体生成器版本。
一次授权本地 Flash/standard 音乐测试和另一次研究测试分别返回了经验证的文件与报告，清理后均独立确认对话不存在；其他请求和账号条件可能得到不同结果。

### 💬 对话功能
- 单次对话（支持图片输入，并可收集 Gemini 上游流）
- 多轮会话（可收集 Gemini 上游流）
- Temporary chat (不进入 Gemini 历史记录)
- 使用已保存 Gem 进行对话
- 学习模式 (`learning_mode=quiz` / `flashcards` / `practice_test` / `study_guide`)
- 会话管理

### 🖼️ 参考图像
- 媒体生成可附带参考图像
- 提示词可要求 Gemini 编辑或变换上传图像

### 🔧 管理功能
- Cookie 自动刷新
- Cookie 浏览器自动获取；macOS Keychain 等待有超时上限，不会无限挂起
- 智能错误处理

### 📦 Skill 分发
- 运行时 skill：`.agents/skills/gemini-web-mcp`（兼容路由）
- 专注 assistance skill：`.agents/skills/gemini-assist`（第二意见、有据搜索、图像/混合输入理解、异步 Deep Research，入口 `gemini-mcp-assist`）
- 仓库开发 skill：`.agents/skills/gemini-web-mcp-development`
- 当前仓库源码运行时 Skill 版本为 `0.25.37`（尚未发布）。ClawHub 提供的版本以其列表为准，可用 `clawhub install gemini-web-mcp` 安装。
- `.agents/skills` 是唯一仓库来源，避免同时扫描 `.agents` 与 `.codex` 的客户端重复发现同名 skill
- 各 skill 都可直接从 GitHub 安装，并在 CI 中验证
- Tag release 工作流构建 standalone skill zip（`gemini-web-mcp` 与 `gemini-assist`）、wheel 和源码包
- `docs/launch-kit.md` 提供社交媒体发布文案和分发清单

ClawHub 上的运行 skill 包按 MIT-0 分发；MCP 服务器源码和仓库开发 skill 继续使用
[AGPL-3.0-only](LICENSE)。

---

## 账号管理 CLI：本地诊断和结果证据

`gemini-web-cli` 提供独立的账号及工作区管理，不增加 MCP 工具上下文。

```bash
gemini-web-cli --help
gemini-web-cli --compact doctor --browser ""
gemini-web-cli --compact inventory --surface capabilities
# 已知 Gemini 项目 ID（不是 NotebookLM 来源）
gemini-web-cli --compact notebooks chats --notebook-id "<project-id>"
gemini-web-cli --compact inventory --surface notebook_chats --notebook-id "<project-id>"
```

执行命令后的 stdout 为一个 JSON 对象，诊断输出写入 stderr。`ok` 和退出码反映工具结果，不等于独立证明所有远端效果；`meta` 与 `warnings` 保留操作状态和核验依据，部分结果依然是部分结果。旧式 JSON 的读回状态保留在 `data` 中。结果未验证（`CLI_RESULT_UNVERIFIED`）或需要交互输入时，先核对已有目标，不盲目重试。显式请求的浏览器内联图片在 `images` 中返回，已保存产物信息仍位于 `data`。Doctor 的警告或跳过状态不代表在线认证通过。

CLI 可依次读取 `~/.gemini/config/mcp_config.json`、`~/.gemini/antigravity/mcp_config.json` 中尚未设置的 `GEMINI_*` 默认值。只选取一个已知 Gemini 配置，不拼接不同账号的 Cookie 组件，账号选择存在冲突时拒绝自动使用。可显式设置所需环境变量，或通过 `GEMINI_WEB_CLI_NO_CONFIG=1` 禁用读取。显式浏览器验证和账号操作可能访问所选账号；普通 Doctor 不证明在线访问。

## 🌐 本地 Anthropic / OpenAI HTTP 网关（`gemini-web-gateway`）

一行命令把已登录的 Chrome Gemini Web 会话暴露成标准 Anthropic（`/v1/messages`）与 OpenAI（`/v1/chat/completions`、`/v1/models`、`/v1/images/generations`）本地接口，直接接入 Claude Code、Cherry Studio、OpenWebUI、LobeChat、ChatBox 或各类 SDK：

按[独立网关仓库文档](https://github.com/Luckycat133/gemini-web-gateway)安装后执行：

```bash
gemini-web-gateway --host 127.0.0.1 --port 18090
```

旧命令 `gemini-web-cli serve` 仅输出迁移提示并以状态码 2 退出，不再启动网关。

接入 **Claude Code**（Anthropic 协议）：

```bash
ANTHROPIC_BASE_URL=http://127.0.0.1:18090 \
ANTHROPIC_API_KEY=dummy \
ANTHROPIC_MODEL=gemini-4-neon \
claude
```

接入 **OpenAI 兼容客户端**（Cherry Studio / OpenWebUI / LobeChat / ChatBox / OpenAI SDK）：

- 接口地址（Base URL）：`http://127.0.0.1:18090/v1`
- API Key：任意非空字符串（若配置了 `GEMINI_GATEWAY_API_KEY` 则填对应密钥）
- 可用模型：`gemini-4-auto`（自动路由）、`gemini-4-helium`（快速纯 Chat，保留旧 `gemini-4-hydrogen` / `hydrogen` 别名兼容）、`gemini-4-neon`（Pro 编程与推理）、`gemini-4-carbon`（深度思考）

HTTP 网关会等待客户端完整初始化，并在选择传输通道前获取当前客户端，避免失效连接导致 Helium 被错误的冷却检查拒绝。

HTTP 超长上下文完整写入 `message.txt`，重试保留全文，移除了 Neon/Carbon 的截断逻辑。原生文本附件将同一引用和 UUID 绑定到 Init 与 Prompt 并在一次批量请求中提交，校验账号及客户端会话。SDK multipart 上传使用类型 1，网页 resumable 上传使用类型 3；其他格式保留原有通道。正式安装包已验证 Carbon 原生 Chat 在 110 KB 系统提示下完成 Read 工具往返，以及 Carbon、Neon 均从 276,093 字节 HTTP 输入中读全头、中、尾标记。较大输入测试使用了原有备用通道，耗时约 107 秒；首字超时、上游错误答复和 `1095` 仍可能发生。

常用网关环境变量：
HTTP 默认不按本地时间截止中断生成或排队；读流重连继续观察原请求，不另发提示。结果未核实的请求保留其准确拥有的对话，并在当前网关进程中阻止同一请求被自动重发。恢复路径仍待连续实用验收，离线测试不能证明 crouter 已稳定。

- `GEMINI_API_UPSTREAM_TIMEOUT=0`（默认无生成期限；正值可显式设置按模型调整的预算）
- `GEMINI_API_QUEUE_TIMEOUT=0`（默认等待空闲名额；队列数量仍有上限，超量请求仍拒绝）
- `GEMINI_API_TEMPORARY_CHAT=1`（默认 `1`，原生临时对话，不污染个人历史与记忆；设 `0` 可保留记录）
- `GEMINI_API_PROCESS_SESSION_MODELS=auto,helium,neon,carbon`（默认四个模型均优先走原生纯 Chat `/v1/processSession`，旧 `hydrogen` 自动映射为 `helium`，保留提示字节上限，原生失败不切换通道；显式列表覆盖默认值，未列入的模型走关闭 Task 模式的普通 SDK Chat）
- `GEMINI_API_CONTEXT_FILE_BYTES=96000`（完整上下文超过该 UTF-8 字节阈值时转为 `message.txt` 附件；`0` 关闭自动附件化）
- `GEMINI_API_PS_MAX_PROMPT_BYTES=160000`（原生 Chat 行内预算；自动附件化取此预算、`GEMINI_API_INLINE_MAX_BYTES` 和附件化阈值中的较小值；`0` 取消该行内资格上限）

- `GEMINI_GATEWAY_API_KEY`（可选网关访问密钥，或启动时传 `--api-key`，监听 `0.0.0.0` 对局域网/公网开放时建议配置）
- `GEMINI_API_CORS_ORIGINS=*`（默认 `*`，浏览器端 Web UI 开箱即用；可设逗号分隔域名或 `off`）

---

## 🚀 快速开始

拆分版需要同时安装 `gemini-web-core` 0.1.2 和 `gemini-auto-approver` 0.1.1。可以使用本地 wheel，或从对应的源码分支安装。

```bash
uv pip install -e ../gemini-auto-approver -e ../gemini-web-core -e '.[all,dev]'
```

在审批进程上设置 `GEMINI_TASK_PREFER_CONVERSATION_ALLOW=true`，对已核实的权限卡片优先选择「在此对话中允许」，没有该选项时选择「允许一次」。本机操作只交给 Gemini.app。网关和 MCP 共用一个审批进程。

### 0. 先做无需 Cookie 的一条命令验证

安装 [uv](https://docs.astral.sh/uv/) 后运行：

```bash
uv run --no-project --with 'gemini-mcp-server @ git+https://github.com/Luckycat133/gemini-web-mcp@main' python -m src.onboarding
```

这条命令隔离安装源码，启动实际 `gemini-web-mcp` 的显式 verification-only 模式，核对同一套 8 个真实注册工具，并用空 `ask-gemini` 的结构化 `INVALID_ARGUMENT` 响应验证连接。该模式不用真实 HOME/账号维护，仅允许空提示校验；所有其他调用拒绝，不代表正常生产启停或真实账号工作流已验证。需要固定版本时，把 `@main` 换成已审核的 commit SHA（或已存在的历史发布 Tag）。

### 1. 使用已有 Chrome 会话

Chrome 已登录 [Gemini](https://gemini.google.com) 时，使用下面带 `[all]` 的配置即可让 MCP 自动发现会话。保持 Cookie 环境变量为空，避免占位符被当成手动凭据。macOS 首次读取可能需要钥匙串授权，默认等待 15 秒。读取失败时可查看 `AUTH_REQUIRED` 的 `auth_reason`；具体错误和手动注入方式见 [Cookie 配置](docs/cookie-setup.md)。

### 2. 配置 (Claude Desktop / 其他 MCP 客户端)

编辑配置文件 (Claude Desktop):
- macOS: `~/Library/Application Support/Claude/claude_desktop_config.json`
- Windows: `%APPDATA%\Claude\claude_desktop_config.json`
- Linux: `~/.config/Claude/claude_desktop_config.json`

```json
{
  "mcpServers": {
    "gemini": {
      "command": "uvx",
      "args": [
        "--from",
        "gemini-mcp-server[all] @ git+https://github.com/Luckycat133/gemini-web-mcp@main",
        "gemini-web-mcp"
      ]
    }
  }
}
```

Codex、Claude Desktop、Claude Code 和 VS Code 的完整可复制配置见
[客户端安装与验证](docs/client-examples.md)。

### 3. 从源码开发（可选）

```bash
git clone https://github.com/Luckycat133/gemini-web-mcp.git
cd gemini-web-mcp
python -m venv .venv
. .venv/bin/activate
pip install -e ".[all,dev]"
```

### 4. 启动服务器

```bash
# 只调用模型
GEMINI_TOOLS=model python -m src.server

# 只读整理历史
GEMINI_TOOLS=history python -m src.server

# 通用内容工作流
GEMINI_TOOLS=core python -m src.server

# 完整维护/验证工具面
GEMINI_TOOLS=all python -m src.server

# 默认统一 MCP 服务（8 个动宾结构工具）
gemini-web-mcp

# 本地管理与预检 CLI
gemini-web-cli --help

# 兼容显式启动其他旧目录
GEMINI_TOOLS=function-full python -m src.server
GEMINI_TOOLS=account-full python -m src.server
```

---

媒体生成与编辑统一按类型拆分为 `generate-image`（支持 `source_operation_id` 编辑续接与多参考图）、`generate-video` 和 `generate-music`；长耗时工具默认立即返回持久化 `operation_id`，用 `get-operation` 查询原操作。显式传入正数 `wait_seconds` 时，MCP 可在本次观察期间返回进度。当前模型与后端证据边界见[模型指南](docs/models.md)。

## 📦 环境变量

| 变量名 | 必填 | 说明 | 默认值 |
|--------|------|------|--------|
| GEMINI_PSID | ✅ | Cookie __Secure-1PSID | - |
| GEMINI_PSIDTS | ❌ | Cookie __Secure-1PSIDTS | - |
| GEMINI_PROXY | ❌ | 代理地址 | - |
| GEMINI_AUTO_REFRESH | ❌ | 自动刷新 Cookie | true |
| GEMINI_BROWSER_AUTO_LOAD | ❌ | 启动时无 Cookie 则尝试读取浏览器；设为 false 可禁用 | true |
| GEMINI_BROWSER_COOKIE_TIMEOUT_SECONDS | ❌ | macOS 浏览器 Cookie 读取等待 Keychain 的单次超时（秒） | 15 |
| GEMINI_TOOLS | ❌ | 显式选择兼容工具组 | 未设置时为功能面 |
| GEMINI_CHAT_RETENTION_SECONDS | ❌ | 一次性请求完成后的清理延迟；默认等待删除验证 | 0 |

---

## 🔧 兼容工具组

| 工具组 | 包含功能 | 用途 | Token 消耗 |
|--------|---------|------|-----------|
| `function-full` | 原先 17 个功能工具和参数 | 已有专用媒体、理解、会话或报告派生调用 | 高 |
| `account-full` | 原先 17 个账号工具和参数 | Task 写操作、定时计划、浏览器、原生 Skills、偏好或清理 | 高 |
| `model` / `chat` | 仅对话和会话工具 | 只想调用 Gemini 模型的 AI agent | 低 |
| `history` / `history-read` | `gemini_history` + 颗粒只读 list/scan/search/read/export + manifest | 只整理或导出对话历史，不暴露删除/账号写操作 | 低 |
| `history-organize` | `gemini_history` + `gemini_notebooks` + Notebook move | 把选定对话整理进 Gemini 原生 Notebook | 中 |
| `account-read` | `gemini_account_inventory` + 颗粒账号只读盘点 | 账号能力和 Web surface 审计 | 低 |
| `scheduled-read` | scheduled list/get | 只读定时操作 | 低 |
| `scheduled-admin` | scheduled list/get/create/delete | 明确授权后管理定时操作 | 中 |
| `core` | 对话 + 媒体 + 文件/URL + Deep Research | 通用内容工作流 | 中 |
| `admin` | 历史、账号、scheduled、Notebook、Gems、prompts | 明确选择的维护工具面；非普通默认 | 高 |
| `prompts` | 本地提示词库存取 | 可选附加能力 | 低 |
| `all` | `core` + `admin` | 完整兼容维护/验证工具面（含 prompts） | 高 |

日常 MCP 使用统一连接 `gemini-web-mcp`，账号/历史/Notebook/清理管理使用 `gemini-web-cli`；上表中的工具组仅供 `GEMINI_TOOLS=... python -m src.server` 显式兼容或维护验证使用。

---

## 🛠️ 可用工具

### 当前工具清单

默认目录和各工具的用途见[当前工具清单](docs/tools.md#当前支持的工具)。以下列出兼容主入口的工具。

#### 显式兼容配置 (`GEMINI_TOOLS=core`)

- `gemini_chat`
- `gemini_chat_stream`
- `gemini_start_chat`
- `gemini_send_message`
- `gemini_send_message_stream`
- `gemini_list_sessions`
- `gemini_reset_session`
- `gemini_generate_media`
- `gemini_generate_music`
- `gemini_upload_file`
- `gemini_analyze_url`
- `gemini_deep_research`
- `gemini_list_research_report_actions`
- `gemini_create_from_research_report`
- `gemini_get_operation_status`
- `gemini_get_operation_result`
- `gemini_get_tool_manifest`
- `gemini_doctor`
- `gemini_get_cookie_status`
- `gemini_list_browser_cookie_profiles`
- `gemini_get_cookie_from_browser`
- `gemini_reset`

#### 可选启用

`GEMINI_TOOLS=all` 会在 `core` 基础上增加：

- `gemini_history`
- `gemini_account_inventory`
- `gemini_notebooks`
- `gemini_list_chats`
- `gemini_scan_chat_history_sources`
- `gemini_search_chats`
- `gemini_read_chat`
- `gemini_export_chat`
- `gemini_delete_chat`
- `gemini_inspect_account`
- `gemini_get_web_capabilities`
- `gemini_probe_web_features`
- `gemini_list_public_links`
- `gemini_get_usage_limits`
- `gemini_list_library_capabilities`
- `gemini_list_notebooks`
- `gemini_list_notebook_chats`
- `gemini_move_chat_to_notebook`
- `gemini_list_scheduled_actions`
- `gemini_get_scheduled_action`
- `gemini_create_scheduled_action`
- `gemini_delete_scheduled_action`
- `gemini_get_tool_mode_status`
- `gemini_list_models`
- `gemini_manage_gems`
- `gemini_manage_prompts`

更窄的常用配置：

- `GEMINI_TOOLS=model`: 只调用模型，不暴露媒体、文件、历史或账号工具
- `GEMINI_TOOLS=history`: 暴露 `gemini_history` 和既有颗粒只读工具，只读整理历史，不暴露删除、scheduled 写操作或 Gems
- `GEMINI_TOOLS=history-organize`: 增加 Notebook 只读工具及显式 move；仍不暴露聊天删除
- `GEMINI_TOOLS=account-read`: 暴露 `gemini_account_inventory`，只读盘点账号 Web surface
- `GEMINI_TOOLS=scheduled-read`: 仅暴露定时操作 list/get
- `GEMINI_TOOLS=scheduled-admin`: 只暴露定时操作 list/get/create/delete

`GEMINI_TOOLS=prompts` 会额外提供：

- `gemini_manage_prompts`

#### 已移除 / 不再单独暴露

- `gemini_list_features` 已移除
- 独立图片工具不再单独暴露，统一合并到 `gemini_generate_media`

### 对话工具
- `gemini_chat`: 单次对话
- `gemini_chat_stream`: 收集单次对话的 Gemini 上游流，归一化后一次性返回 MCP 结果
- `gemini_start_chat`: 创建多轮会话，可指定 Gem 和 Temporary chat
- `gemini_send_message`: 会话消息，可沿用或覆盖 Temporary chat
- `gemini_send_message_stream`: 收集会话的 Gemini 上游流，归一化后一次性返回 MCP 结果
- `gemini_list_sessions`: 列会话
- `gemini_reset_session`: 重置会话

对话工具支持 `thinking_level=low|medium|high`，旧 `standard|extended` 仍映射到低／高；并可选
`learning_mode=interactive_quiz|flashcards|practice_test|study_guide` 来对齐
Gemini Web `学习辅导` 输入模式。

默认情况下，一次性请求在结果和产物验证后尝试清理自有远端对话，再返回清理状态。`retain_chat=true` 可明确保留，`delete_after_seconds` 可指定延迟。活跃会话为后续对话暂时保留。Research worker 会先保存并验证完整本地 Markdown 报告，再安排清理；重启或响应中断后，仍可通过原 `operation_id` 重新校验并取回本地报告。后台任务的状态元数据保存在 SQLite，完整报告和媒体单独存为产物文件。排队或结果未确认的任务保持清理保护。

清理队列保存在按账号隔离的 SQLite 中；删除失败或无法验证时保持待处理，在服务运行期间或使用同一账号重启后重试。服务每 15 秒扫描到期任务，失败后按退避间隔重试；执行中被强制终止时，领取的租约最长 600 秒后才可重新领取。这些间隔不保证删除完成时间，请查看返回的清理状态。

### 媒体工具

默认功能面使用 `gemini_create_media`，通过 `kind` 选择图片、编辑、视频或音乐。图片可用 `image_paths` 按顺序传入参考图。后续编辑可通过 `source_operation_id` 和可选的 `source_artifact_id` 取用已验证的本地源图，再返回新操作句柄。多参考图和续编已有离线验证；2026-11-21 的双参考图实测返回 2048×2048 JPEG，画面符合两张合成参考。续编效果仍需单独验收。[图像工作流示例](docs/tools.md#gemini_create_media)

`gemini_generate_media` 和 `gemini_generate_music` 保留在对应兼容目录。视频默认使用发现的 Helium（兼容旧 `hydrogen` 别名）和网页创建视频路径，可传 10／15 秒及横／竖画幅。精确后端信息以响应证据为准。[媒体路由](docs/models.md#视频生成)

### 文件和 URL
- `gemini_upload_file`: 上传并分析本地文件
- `gemini_analyze_url`: 分析网页或 YouTube 等 URL

### Deep Research
- `gemini_deep_research`: 创建研究计划、启动研究，并返回结构化的 `queued` / `running` / `completed` / `timed_out` 状态；`wait_for_completion=false` 可只启动不等待

### 账户和内容管理
- `gemini_history`: 历史对话只读聚合入口，支持 `action=list|scan|search|read|export`
- `gemini_account_inventory`: 账号 Web surface 只读聚合入口，支持 capabilities/status/features/links/usage/library/notebooks/scheduled/modes/models
- `gemini_notebooks`: 账号面默认列出 NotebookLM／Gemini Notebook 来源元数据；`source=gemini` 保留项目 list/chats 视图
- `gemini_inspect_account`: 检查当前账号 Web RPC/能力状态
- `gemini_get_tool_manifest`: 返回工具安全/隐私/分页/推荐工作流清单，供 agent 规划调用
- `gemini_get_web_capabilities`: 返回实测 Pro 网页模型、思考等级、工具菜单、设置入口和 MCP 覆盖清单
- `gemini_list_chats`: 分页列出历史对话元数据
- `gemini_search_chats`: 分页搜索历史对话标题/ID；显式 `scan_turns=true` 时才读取正文匹配
- `gemini_read_chat`: 读取指定历史对话内容
- `gemini_export_chat`: 将单个历史对话导出为 Markdown 或 JSON
- `gemini_delete_chat`: 请求删除指定历史对话；只有完整刷新 recent/pinned 历史元数据并确认 ID 不可见时才报告 `verified_absent`，无新鲜回读能力时明确标为未验证
- `gemini_cleanup_test_artifacts`（仅显式进程内兼容适配器，不是 `all` profile 工具）: dry-run 或删除匹配显式 marker 的测试聊天/定时任务；`scan_turns=true` 时才读取正文。Gemini 自动标题可能不保留 prompt marker，因此测试时还应记录返回的远端 ID
- `gemini_probe_web_features`: 探测 Library、公开链接、用量、个性化、记忆导入等新版 Web 入口的只读 RPC 可达性
- `gemini_list_public_links`: 列出“你的公开链接”页面返回的公开链接
- `gemini_get_usage_limits`: 读取用量限额页面的限额/模型状态结构
- `gemini_list_library_capabilities`: 列出 Library 页面暴露的本地化能力/模板条目
- `gemini_list_scheduled_actions`: 只读列出“定时操作”页面返回的任务条目
- `gemini_get_scheduled_action`: 按 ID 只读获取单个“定时操作”，用于创建后或已知 ID 的二次校验
- `gemini_create_scheduled_action`: 创建每天固定小时触发的“定时操作”
- `gemini_delete_scheduled_action`: 按 ID 删除“定时操作”（不会删除已产生的历史对话）
- 定时操作 create 会返回 `visible_in_registry` / `verification_status`，delete 会返回
  `verification_status` / `visible_after_delete` / `deleted_by_id_after_delete`；
  list 会在空 registry 时返回 cookie/session 诊断，帮助识别 Chrome 多账号上下文不一致
- 从 Chrome 获取 Cookie 时会隔离 gemini_webapi 的本地 cookie cache，并优先选择
  scheduled registry 可见的本地 profile，避免旧 cache 或多账号 profile 导致列表为空
- `gemini_get_tool_mode_status`: 读取 Gemini Web 工具/模式状态枚举
- `gemini_list_models`: 列出可用模型说明
- `gemini_manage_gems`: Gems 的 list/create/update/delete

### Cookie 管理
- `gemini_doctor`: 只读预检工具组、Cookie 状态、浏览器 profile 对齐和媒体校验依赖，不输出 Cookie 值
- `gemini_get_cookie_status`: 查看 Cookie 状态
- `gemini_list_browser_cookie_profiles`: 列出本地浏览器 profile 诊断，包括 Chrome 当前选中 profile，不输出 Cookie 值；Keychain 超时返回 `BROWSER_COOKIE_ACCESS_TIMEOUT`
- `gemini_get_cookie_from_browser`: 从浏览器或指定 profile 自动获取 Cookie；受同一 Keychain 超时保护

### 管理工具
- `gemini_reset`: 重置客户端

### 低 token Skill 入口
`src.skill_server` 提供更短工具名的 skills 兼容入口，适合希望减少工具描述 token 的客户端：

安装 wheel 或 editable package 后可直接运行 `gemini-mcp-skill-server`；
`python -m src.skill_server` 仍保持兼容。

- `chat`: 对话
- `create`: 图片/视频/音乐生成
- `edit`: 图片编辑
- `session`: 本地多轮会话
以下工具仅在 `GEMINI_SKILL_MODE=full` 注册：

- `history`: Gemini Web 历史对话 list/search/read/export/delete
- `account`: 账号状态、工具清单、模型列表、功能探测、公开链接、用量、Library 能力和定时操作
- `scheduled`: 定时操作 list/get/create/delete，create 仅支持每日固定小时
- `prompts`: 本地提示词库

### 运行时 Skill 与开发 Skill
`.agents/skills/gemini-web-mcp` 只指导 agent 安全操作已安装的 MCP 工具；
`.agents/skills/gemini-web-mcp-development` 用于修改本仓库的架构、测试、打包、兼容性和发布。
不要用运行时 skill 指导开发工作。

使用跨 agent 的 `skills` CLI 从 GitHub 一行安装：

```bash
npx --yes skills@1.5.21 add \
  "https://github.com/Luckycat133/gemini-web-mcp#main" \
  --skill gemini-web-mcp \
  --agent codex --copy --yes
```

仓库贡献者安装开发 skill：

```bash
npx --yes skills@1.5.21 add \
  "https://github.com/Luckycat133/gemini-web-mcp#main" \
  --skill gemini-web-mcp-development \
  --agent codex --copy --yes
```

两个 skill 都不安装 MCP server 本体；服务器仍按上面的 `uvx` 或源码步骤运行。

---

## 🛡️ 智能错误处理

内置智能错误处理，让 AI 可以自主解决常见问题：

| 错误类型 | 自动解决方案 | 建议工具 |
|---------|-------------|---------|
| 无 Cookie | 提示设置 PSID 或从浏览器获取 | `gemini_get_cookie_from_browser` |
| Cookie 过期 | 提示更新 Cookie | `gemini_get_cookie_from_browser` |
| 会话不存在 | 提示创建会话 | `gemini_start_chat` |
| 模型不可用 | 提示切换模型 | `gemini_list_models` |
| 网络错误 | 提示检查网络/代理 | - |
| 限流 | 提示稍后重试 | - |
| 图片加载失败 | 提示检查路径/安装 pillow | - |

---

## 📁 项目结构

```
gemini-mcp-server/
├── pyproject.toml          # 项目配置
├── README.md               # 使用文档
├── .env.example            # 环境变量示例
├── src/
│   ├── __init__.py
│   ├── server.py           # MCP 服务器主入口（primary surface）
│   ├── skill_server.py     # 低 token skill 服务器（facade surface）
│   ├── onboarding.py       # 公开安装、文本调用与本地图像产物验证客户端
│   ├── client_wrapper.py   # Gemini 客户端封装
│   ├── client_manager.py   # 客户端生命周期管理
│   ├── cookie_manager.py   # Cookie 管理模块
│   ├── session_manager.py  # 本地会话管理
│   ├── thinking_client.py  # Thinking/Learning 模式传输层
│   ├── error_handler.py    # 智能错误处理
│   ├── constants.py        # 模型常量、配置
│   ├── remote_chat_cleanup_manager.py  # 远程聊天清理
│   └── tools/              # 工具集
│       ├── __init__.py     # 分层加载入口
│       ├── annotations.py  # MCP 工具安全/隐私注解常量
│       ├── manifest_data.py # 静态 manifest 数据（UI 能力/RPC probe/工具清单）
│       ├── utils.py        # 共享工具函数
│       ├── chat.py         # 对话工具
│       ├── media.py        # 媒体生成
│       ├── image.py        # media.py 向后兼容别名
│       ├── file.py         # 文件和 URL 工具
│       ├── manage.py       # 聊天、模型、Gems 管理
│       ├── research.py     # Deep Research
│       └── prompts.py      # 预设提示词库
└── tests/                  # 测试
```

---

## 🔬 开发与调试

安装开发依赖:
```bash
pip install -e ".[all,dev]"
```

测试导入:
```bash
python -c "import sys; sys.path.insert(0, '.'); from src import client_wrapper, constants; print('✓ OK')"
```

运行测试与 MCP contract evaluation:
```bash
pytest -q
```

`evaluations/gemini_web_mcp_contract.xml` 提供只读、稳定答案的 MCP 评估问题，
覆盖工具安全清单、历史记录工作流、Web 能力映射和分页/隐私元数据。

构建发布包:
```bash
python -m build
```

使用 MCP Inspector 调试:
```bash
pip install "mcp[cli]"
mcp dev src/server.py
```

---

## 📍 开发状态

2026-11-06 用已有 Chrome 会话实测了 Flash 图片生成、编辑、重连取回和自动删除。Task 使用远程浏览器且保存了「始终允许」时，两组对照均未弹确认。普通 Flash Chat、联网搜索、续聊、Notebook Chat 和识图在这批请求中没有得到可验证答案。

详见[真实请求验证记录](docs/development-status.md#flash-and-browser-permission-follow-up-2026-11-06)和[逐工具质量记录](docs/tool-quality.md)。完整版本记录见 [CHANGELOG.md](CHANGELOG.md)（含[详细验证日志](docs/changelog.md)与[发布标签归档](docs/version-history.md)）。

---

## ⚠️ 限制与注意事项

- AI Plus 功能需要订阅 (Pro 模型)
- 免费账户有每日配额限制
- Cookie 需要定期更新
- 部分功能可能有地区限制
- 建议使用独立的 Google 账户进行研究

---

## 📖 参考项目

- [HanaokaYuzu/Gemini-API](https://github.com/HanaokaYuzu/Gemini-API) - 核心逆向工程库

---

## 📄 许可证与社区

- **生态路线图：** [ROADMAP.md](https://github.com/Luckycat133/gemini-web-app/blob/main/ROADMAP.md)
- **参与贡献：** [CONTRIBUTING.md](CONTRIBUTING.md)
- **安全与隐私：** [SECURITY.md](SECURITY.md)
- **社区讨论与问答：** [Gemini Web Ecosystem Discussions](https://github.com/Luckycat133/gemini-web-app/discussions)

MCP 服务器源码与仓库开发 skill 使用 [AGPL-3.0-only](LICENSE)。ClawHub 上的运行 skill 包使用 MIT-0。

Cookie 恢复：运行 `gemini-web-cli refresh-cookies`；浏览器数据库访问被拒绝时，由已授权的浏览器集成仅获取 Gemini 站点 Cookie，以内存管道传给 `gemini-web-cli refresh-cookies --stdin`。验证同一账号后才原子发布，失败保留旧缓存；禁止把凭据放入命令参数、日志或普通临时文件。`/health` 返回 `chat_only: true`、`automatic_transport_fallback: false`。

已接受且已观察到对话身份的无附件 Chat，遇到 WebChannel HTTP 400 后可用原请求 UUID 与原对话恢复一次；账号或返回身份变化时拒绝恢复。附件回合的恢复尚未验证，仍保留未知结果并保护原对话。此处理不消除上游模型错误，也不保证低延迟。
