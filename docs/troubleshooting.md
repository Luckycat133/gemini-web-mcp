# 故障排除

按错误现象组织的诊断流程。若是概念性问题，先看 [FAQ](./faq.md)；若是具体报错，按下方分类定位。

---

## 第一步：跑预检

绝大多数问题都能用一个只读工具提前发现：

```text
gemini_doctor
```

`gemini_doctor` 会一次性检查：工具面加载情况、Cookie 状态、Chrome profile 对齐、媒体生成依赖（Pillow 等）。先看它的输出，再决定往下查哪一段。

> 显式兼容主入口均注册 `gemini_doctor`；默认八工具功能面不注册该工具，可使用 `gemini-web-cli doctor` 获取本地诊断。

---

## Cookie / 认证

### 症状：`401` / `403` / "认证失败" / "未登录"

1. **Cookie 是否过期**：Gemini 的 `__Secure-1PSID` 会定期失效。重新到 gemini.google.com 取一次。
2. **`__Secure-1PSIDTS` 是否同步**：只更新 `__Secure-1PSID` 而忘了 `__Secure-1PSIDTS` 是常见坑。两者要一起换。
3. **是否提交到了 Git**：检查 `cookies.json` 是否被误提交。`.gitignore` 应已忽略；若已泄露，立即重置 Cookie。
4. **环境变量是否生效**：使用 `gemini_get_cookie_status` 查看 MCP 进程的凭据状态和来源。使用自动读取时省略 Cookie 占位值。

### 症状：多账号 / 多 Chrome profile 取到错误的 Cookie

用 `gemini_list_browser_cookie_profiles` 列出本机 Chrome profile，确认哪个 profile 对应目标账号，再用 `gemini_get_cookie_from_browser` 的 `profile` 参数显式指定。

自动读取优先检查 Chrome 当前 Profile，并验证 Gemini 会话。恢复已绑定会话时只检查匹配原 PSID 的候选。

### 症状：从浏览器读 Cookie 失败

- 确认安装了可选依赖：`pip install -e ".[browser]"`（依赖 `browser-cookie3`）
- `BROWSER_COOKIE_ACCESS_DENIED` 表示宿主无法打开浏览器的 Cookie 存储。macOS 可在系统设置的“隐私与安全”中检查实际运行 MCP 的宿主权限。
- `BROWSER_COOKIE_AUTH_REJECTED` 或 `GEMINI_SESSION_REJECTED` 表示会话在 Google 认证处失败。检查目标 Profile 里的 Gemini 登录状态。

### 症状：`BROWSER_COOKIE_ACCESS_TIMEOUT`

这表示 macOS Keychain 没有在限定时间内返回 Chrome Safe Storage 密钥，不表示账号无效。

1. 查找并处理 macOS 的 Keychain 授权提示。
2. 确认发起 MCP 的宿主进程有完全磁盘访问权限。
3. 需要更长授权时间时，临时提高 `GEMINI_BROWSER_COOKIE_TIMEOUT_SECONDS`（默认 15，最大 120）。
4. 仍无法读取时，按 [Cookie 获取指南](./cookie-setup.md) 手动注入，不要绕过 Keychain。

超时会返回脱敏错误并恢复 `browser-cookie3` 的原函数；不应再让 MCP 调用无限挂起。

---

## 连接与网络

### 症状：`Failed to perform, curl: (35)` 或 SSL/TLS 错误

OpenSSL / curl 配置问题：

1. 检查 Python 的 OpenSSL 版本：`python -c "import ssl; print(ssl.OPENSSL_VERSION)"`
2. 升级 Python 或重装 `certifi`：`pip install --upgrade certifi`
3. 某些企业网络会拦截 TLS；换网络或关闭 VPN 测试

### 症状：设置了 `GEMINI_PROXY` 但连不上

`GEMINI_PROXY` 指向不可达的端口时会被忽略（避免旧代理拖垮初始化）。如果你确实需要代理：

1. 确认代理端口在监听
2. 用 `curl -x $GEMINI_PROXY https://gemini.google.com` 验证代理本身能通
3. 代理必须是 HTTP/HTTPS 代理，不支持 SOCKS

### 症状：请求一直超时

- 先确认能访问 gemini.google.com（浏览器实测）
- `GEMINI_AUTO_REFRESH` 默认 true，会后台刷新 token；若设为 false 且 token 过期，会卡住——改回 true
- 公司网络可能拦截 WebSocket / 长连接

---

## MCP 客户端连接

### 症状：Claude Desktop 看不到 Gemini 工具

1. **配置文件路径**：macOS 是 `~/Library/Application Support/Claude/claude_desktop_config.json`，Windows 是 `%APPDATA%\Claude\claude_desktop_config.json`
2. **command 路径要用绝对路径**：尤其是 venv 里的 python，例如 `/Users/you/projects/gemini-web-mcp/.venv/bin/python`
3. **args 指向 `src/server.py`**：`["-m", "src.server"]` 或 `["/abs/path/src/server.py"]`
4. **env 块要有 `GEMINI_PSID`**：Claude Desktop 不会继承 shell 环境
5. 改完配置**完全退出** Claude Desktop（不是关窗口），再重启
6. 看 Claude Desktop 日志：`~/Library/Logs/Claude/mcp*.log`

### 症状：用 MCP Inspector 测试

```bash
mcp dev src/server.py
```

需要先装 `mcp[cli]`：`pip install "mcp[cli]"`。Inspector 能列出工具、查看 schema、直接调用，是排查注册/annotation 问题的最快路径。

### 症状：`GEMINI_TOOLS` 没生效

- 未设置时为八工具功能面；`GEMINI_TOOLS=core python -m src.server` 显式启用旧内容工具与 manifest/cookie helpers
- `GEMINI_TOOLS=all` 才有 history / account / Gems 等管理面
- 值是逗号分隔的 group 名，拼写要和源码里的 profile 一致

---

## 工具调用失败

### Deep Research 报告尚未就绪

用原 `operation_id` 查状态或报告。若返回 `verification_status=wait_elapsed`，当前查询的等待已经结束，上游仍可能在运行。连接中断后也沿用原句柄。若返回功能不可用，检查该账号的研究功能权限。

### 媒体生成失败

1. 装图像依赖：`pip install -e ".[image]"`（Pillow）
2. 图像选择：省略媒体模型使用发现的 Helium（兼容旧 `hydrogen` 别名）；显式选择必须在当前账号注册表中。检查本地 Artifact 与 `observed_backend`，静态路由标签不能证明 Nano Banana 的实际版本
3. 视频若返回 `ARTIFACT_NOT_RETURNED`，检查上游聊天是否只给了文本；当前已验证的生成入口是 Gemini Web 的专用 Omni 视频模式
4. 音乐结果只报告 Lyria 家族；实际版本以可观察证据为准
5. 地区限制：部分功能在某些区域不可用，错误文本会提示


如果生成已经提交，但保存媒体时遇到 `400` / `401` / `403` 或 `ARTIFACT_SAVE_FAILED`，保存流程不会再次读取浏览器 Cookie、切换账号或发起新一轮生成。请先检查目标账号和输出目录；恢复原账号的授权会话后，用原 `operation_id` 查询结果，不要重复提交。同步调用的远端 URI 只是已观察到的地址，未成功落盘时不代表文件已验证。若仅缺少可选图像解码器，音视频主流通过验证时仍能保存，不发布无法解码的缩略图。

### 模型不可用 / 返回空

- 先 `gemini_list_models` 看当前账号实际可见的模型
- 别名（`fast`/`thinking`/`pro`）会解析到运行时注册表；账号没开通的模型不会出现
- `gemini_chat` 的 `model` 参数用别名，不是完整模型名

### 会话相关

- `session_id` 是 `gemini_start_chat` 返回的不透明本地 ID（`sess_<uuid>`），不是 Gemini 的 `cid`；不要自行拼接或按顺序猜测
- primary 与 compact 入口共享同一份会话状态；不存在的 ID 会返回 `SESSION_NOT_FOUND`，不会自动创建会话
- `gemini_reset_session(session_id)` 只重置指定会话；compact 的 `session(action="reset")` 也必须带 ID。只有显式 `session(action="reset_all")` 或 primary 的 `gemini_reset` 才会清空全部状态并重置底层连接
- 单会话 reset 在 `retain_chat=false` 时会尝试删除对应远端聊天；创建会话时设置 `retain_chat=true` 可保留远端聊天
- 多轮会话的图片/文件在上传后用 upload 返回的 ID 引用

---

## 历史与账号管理

### 症状：`gemini_history` / `gemini_account_inventory` 不存在

查询或管理对话时连接独立的 `gemini-mcp-account`，其中有 `gemini_history`。账号盘点可用 `GEMINI_TOOLS=account-full`，或显式旧配置 `GEMINI_TOOLS=account-read`，两者均通过 `gemini-mcp-server` 启动。检查客户端是否启用了所需的连接。

### 症状：删除 / 定时操作"成功"但实际没生效

- `gemini_delete_chat`、`gemini_delete_scheduled_action` 是 destructive 操作，确认调用前看清 `destructiveHint`
- `gemini_delete_chat` 只有在 `data.deleted=true` 且 `verification.status=verified_absent` 时才证明聊天已消失；`not_available` 只是请求已返回
- 定时操作的 `verification_status` 区分"RPC 已接受"和"registry 已验证"——前者可能最终不落库
- 用对应的 get/list 工具二次校验，别只信 create/delete 的返回

---

## 日志与调试

服务端日志默认走 stderr。MCP 客户端（Claude Desktop）会把 stderr 写进 `mcp*.log`。

### 用结构化错误和诊断 ID 定位问题

聊天、会话和客户端重置工具会在第一条 `TextContent` 的 `_meta.domain_result` 中返回
结构化状态。排错时优先检查：

1. `ok` 和 `meta.operation_state`：区分普通失败、超时和取消。
2. `error.code`：按稳定错误码分流，不要匹配正文或 emoji。
3. `error.retryable`：只有为 `true` 时才自动重试，并配合退避。
4. `error.suggested_action`：认证、参数或能力问题通常需要先执行这里的动作。
5. `meta.request_id` / `meta.diagnostic_id`：用来关联服务端日志。

参数校验、未知会话等已知失败通常只有 `request_id`；捕获到上游或内部异常时会同时生成
`diag_<uuid>`。服务端日志保留操作名、异常类型、稳定错误分类和两个 ID；不记录异常原文或 traceback，避免其中的 Cookie、签名下载地址或对话内容进入日志。结构化错误同样只保留可公开的分类和说明。
compact 入口的旧 `Error: ...` 正文为兼容现有客户端暂时保留，可能仍含上游消息，因此不要把
兼容正文当成稳定接口或公开转发。提交 issue 时请附工具名、错误码和 diagnostic ID，不要附
Cookie。若 MCP 客户端暂不显示 `_meta`，仍可用兼容正文和 stderr 日志排查。

调试技巧：
- 设 `GEMINI_TOOLS=core python -m src.server` 直接在前台跑，看实时输出
- `logging.getLogger("src").setLevel(logging.DEBUG)` 可在代码里临时开 DEBUG
- `gemini_doctor` 的输出可以贴进 issue，它是只读的，不含 Cookie 明文

---

## 还是解决不了

1. 复盘 `gemini_doctor` 输出
2. 查看 [Changelog](./changelog.md) 确认不是已知变更
3. 查看 [FAQ](./faq.md) 排除概念性误解
4. 提 issue 时附上：`gemini_doctor` 输出、`GEMINI_TOOLS` 值、相关工具名、错误文本（**不要附 Cookie**）
