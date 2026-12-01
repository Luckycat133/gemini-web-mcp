# Cookie 获取与安全配置

实时 Gemini Web 调用需要账号 Cookie。离线 onboarding、manifest 和协议验证不需要 Cookie；先运行
[`gemini-mcp-onboarding`](./quickstart.md)，确认安装与 MCP stdio 正常后再配置账号。

> Gemini Web 是逆向接入面。Cookie 等同于账号访问凭据，请优先使用专用测试账号，并自行评估 Google
> 服务条款和账号风控风险。

## 所需 Cookie

| 名称 | 要求 | 用途 |
| --- | --- | --- |
| `__Secure-1PSID` | 必需 | 主要 Gemini Web 认证 Cookie |
| `__Secure-1PSIDTS` | 推荐 | 提高会话稳定性；刷新时应与 PSID 一起更新 |
| `__Secure-1PSIDCC` | 可选 | 作为额外认证 Cookie 传给客户端 |

不要在 issue、日志、命令行参数或 Git 仓库中粘贴这些值。

## 方法一：手动复制

1. 使用目标账号登录 [gemini.google.com](https://gemini.google.com)。
2. 打开浏览器开发者工具：macOS 使用 `Cmd+Option+I`，Windows/Linux 使用 `F12`。
3. 进入 Application（Firefox 为 Storage）→ Cookies → `https://gemini.google.com`。
4. 完整复制 `__Secure-1PSID`，并建议同时复制 `__Secure-1PSIDTS`。
5. 通过 MCP 客户端的 secret/password 输入或宿主环境变量注入，不要写进共享配置。

```bash
export GEMINI_PSID='REPLACE_LOCALLY'
export GEMINI_PSIDTS='REPLACE_LOCALLY'
```

修改客户端配置后，需要完全重启对应 MCP 宿主进程。

## 方法二：从本地浏览器加载

安装 browser extra：

```bash
pip install -e ".[browser]"
```

启动 MCP 时省略 `GEMINI_PSID`、`GEMINI_PSIDTS` 的占位值，服务默认从浏览器读取 Cookie。候选会话通过 Google 认证后才加载，来源会显示实际浏览器和可识别的 Profile。启动时读取失败，后续请求会在短暂间隔后重试。显式配置的账号会话失效时，派发前只尝试恢复与原 PSID 匹配的浏览器会话。

先列出不含 Cookie 原值的 profile 诊断：

```text
gemini_list_browser_cookie_profiles(browser="chrome", validate=false)
```

多账号时显式选择目标 profile：

```text
gemini_get_cookie_from_browser(browser="chrome", profile="Profile 1")
```

`gemini_get_cookie_from_browser` 会把选中的 Cookie 加载到当前 MCP 进程，并可能通过依赖管理的本地缓存
保存敏感账号认证材料；它不会把原值放进工具响应。调用前必须取得用户明确授权，缓存目录应只允许当前
用户访问，不得进入日志、备份、同步目录或版本控制，并应在不再需要时删除。primary 和 compact 入口也
提供对应的 `cookie(action="profiles|get")` 工作流。

### 显式选择 Safari（macOS）

默认仍使用原有的 Chrome 优先发现流程。若已授权使用本机 Safari 中登录的账号，在 MCP 宿主的环境中显式选择：

```bash
export GEMINI_BROWSER_COOKIE_BROWSER=safari
```

完全重启该 MCP 宿主后生效；不要同时保留用于其他账号的 `GEMINI_PSID` 等手动凭据。Safari 路径通过 `browser-cookie3` 读取 macOS BinaryCookies，不使用 Chrome Safe Storage 解锁，也不在读取失败时改用其他浏览器。凭据候选仍须通过现有 Google/Gemini 认证验证；恢复失效的已配置会话时，仍只接受与原 PSID 匹配的账号。

Safari 没有 Chrome 的命名 Profile：将 `GEMINI_BROWSER_COOKIE_PROFILE` 留空，不要设置为 `Default` 或 `Profile 1`。显式工具调用使用 `gemini_get_cookie_from_browser(browser="safari")`，不传 `profile`；`browser="safari", profile="Default"` 不会被当作 Safari 默认会话读取。

已验证浏览器会话缓存按浏览器来源匹配。选择 Safari 时不会使用来源为 Chrome 的缓存，即使其 profile 元数据相同。浏览器选择适用于自动初始化和失效会话恢复；缓存文件的存在不证明当前认证有效。该选项只改变认证凭据来源，不改变原生媒体 composer 对 Chrome/Chromium 的要求，也不代表媒体生成已经验证。

## macOS 系统授权

`browser-cookie3` 需要通过 macOS 系统凭据服务解锁 Chrome Safe Storage。首次读取可能弹出系统授权窗口；
该流程只解锁浏览器 Cookie 存储，不会扫描任意凭据文件。仓库会限制每次授权等待，避免未响应的请求无限挂起：

```bash
export GEMINI_BROWSER_COOKIE_TIMEOUT_SECONDS=15
```

允许范围为 0.01–120 秒。超时时 profile JSON 会包含
`error_code="BROWSER_COOKIE_ACCESS_TIMEOUT"`，正文只说明系统授权超时；不会返回 Cookie 值。

如果确实要允许更长时间完成系统授权，可临时提高该值并重试。不要通过脚本绕过系统安全机制，也不要把
Chrome profile 数据库复制进仓库。

## 验证

1. `gemini_get_cookie_status`：确认当前运行时是否已有 Cookie，不访问 Gemini。
2. `gemini_doctor(validate_browser=false)`：执行本地预检；profile 读取仍可能触发本机系统授权。
3. 只有明确允许账号访问时，再调用 temporary chat 或专用账号的只读 live canary。

浏览器 profile 中存在 PSID 只证明本地凭据可读，不证明 Cookie 仍有效，也不证明这是专用测试账号。

默认功能面的结构化 `AUTH_REQUIRED` 结果包含 `meta.details.auth_reason`。常见原因包括宿主无法读取浏览器数据 `BROWSER_COOKIE_ACCESS_DENIED`、缺少浏览器依赖 `BROWSER_COOKIE_DEPENDENCY_MISSING`、没有可读取的会话 `BROWSER_COOKIE_NOT_FOUND` 和 Google 拒绝已配置的会话 `GEMINI_SESSION_REJECTED`。已配置会话失败后，浏览器恢复的原因单独出现在 `browser_auth_reason`。

## 常见问题

### 没有找到 profile 或 PSID

- 确认目标账号已在浏览器中登录 Gemini。
- 如有 `BROWSER_COOKIE_ACCESS_DENIED`，检查实际运行 MCP 的宿主是否有权限读取目标 Profile。终端与桌面客户端的权限分别生效。
- 如有 `BROWSER_COOKIE_ACCESS_TIMEOUT`，检查是否有待处理的 macOS 密钥串授权提示。
- 多 profile 场景先用 `gemini_list_browser_cookie_profiles`，再显式传入 `profile`。

### 返回系统授权 timeout

- 查找并处理 macOS 授权提示。
- 需要时提高 `GEMINI_BROWSER_COOKIE_TIMEOUT_SECONDS`，上限 120 秒。
- 无法确认授权来源时改用手动 Cookie 注入，不要禁用系统安全机制。

### 认证突然失效

当所选浏览器正常访问 Gemini 并刷新了会话凭据，MCP 可在下一次自动加载时验证新会话。显式选择 Safari 时，恢复仍限定 Safari 和原账号，不借用 Chrome 会话。旧操作仍按原认证绑定读回。需要清理旧测试资源时，先用当前账号独立核对准确资源身份。

- 同时刷新 `__Secure-1PSID` 与 `__Secure-1PSIDTS`。
- 重启 MCP 宿主或调用 `gemini_reset` 让客户端使用新凭据。
- 不要把失败误判成模型或 RPC 漂移；先检查 `gemini_get_cookie_status` 和 `gemini_doctor`。

## 安全清单

- 使用专用、非个人账号进行 live 验证。
- 永远不要提交 `.env`、Cookie 数据库、`cookies.json` 或日志中的凭据。
- Cookie 泄露后立即在 Google 账号侧撤销会话并重新登录。
- 仅在用户明确要求时读取私人聊天或执行远端删除。
