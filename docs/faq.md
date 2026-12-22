# 常见问题 FAQ

解答您在使用 Gemini MCP Server 时最常遇到的问题。

---

## 🚀 安装与配置

### Q: 支持哪些 Python 版本？
**A:** Python 3.11 或更高版本。

### Q: pip 安装失败怎么办？
**A:** 
1. 尝试更新 pip：`pip install --upgrade pip`
2. 使用国内镜像源
3. 检查网络连接
4. 使用 uv：`uv pip install`

### Q: 如何获取 Cookie？
**A:** 
1. 访问 gemini.google.com
2. 登录 Google 账户
3. F12 → Application → Cookies
4. 复制 `__Secure-1PSID`
详细步骤请查看 [Cookie获取指南](./cookie-setup.md)。

### Q: Cookie 会过期吗？
**A:** 是的，Cookie 会定期过期。如果遇到认证错误，请重新获取 Cookie。

---

## 🤖 模型与功能

### Q: Pro 模型需要付费吗？
**A:** 以当前账户运行时模型注册表和 Gemini Web 限额为准。先用 `gemini_list_models` 查看当前认证账户可见的模型。

### Q: 哪些功能可用？
**A:** 以当前账户的网页入口、订阅及用量限制为准。本项目已在一个登录账号上
通过 MCP 保存图片、音乐和视频产物；视频专用模式已在授权本地测试中返回 MP4。账号和上游可用性仍可能变化。

### Q: 音乐生成选哪个模型？
**A:** 省略媒体 `model` 时选择当前账号发现的 Helium（兼容旧 `hydrogen` 别名）。聊天模型不等于音乐生成器版本，不能据 Pro／Neon 名称判断曲长或后端。上游没有明确版本时 `observed_backend` 留空，以实际音频和曲长为准。
`extended` 思考等级不等于音乐版本。

### Q: 图像生成时 `pro` 为什么没有直接换模型？
**A:** 显式可用的聊天模型选择会保留，旧 Pro 若已不在账号目录则直接拒绝。聊天 selector 不标识 Nano Banana 的精确版本；网页 Pro redo 是生成后的独立操作。当前官方图像页介绍 Nano Banana 2.1，但某次 MCP 生成必须以实际后端证据和图片为准。

### Q: 视频怎么生成？
**A:** 调用 `gemini_create_media(kind="video", prompt=...)`，默认使用 Gemini Apps「创建视频」模式。
网页路径支持 10／15 秒（带参考图时仅 10 秒）和横／竖画幅；本项目严格走逆向 Gemini Web 路由，不再支持付费 Developer API（`GEMINI_API_KEY` / `gemini-omni-1.2-flash`）。
拿到任务句柄后，用原句柄取回已验证的 MP4。见[视频生成参数](tools.md#gemini_generate_video)。

---

## 🔧 工具与使用

### Q: 怎么选择适合的模型？
**A:** 参考 [模型选择指南](./models.md)，或使用工具 `gemini_list_models`。

### Q: 如何在 Claude 中调用工具？
**A:** 在对话中直接说，例如：
```
请用 gemini 生成一张猫咪图片
```

### Q: 多轮会话如何使用？
**A:**
1. 使用 `gemini_start_chat` 创建会话
2. 记住返回的 session_id
3. 使用 `gemini_send_message` 发送后续消息
4. 使用 `gemini_reset_session` 重置会话

### Q: Deep Research 还没有出报告怎么办？
**A:** 用原 `operation_id` 调用 `get-operation`。如果短查询先结束，研究仍可继续。下次用同一个句柄查报告。

### Q: 文件上传支持哪些格式？
**A:** 支持多种格式：
- 图像：JPG, PNG, GIF, WebP
- 文档：PDF, TXT, DOCX
- 其他常见格式

---

## 🐛 常见错误

### Q: 错误 "Failed to perform, curl: (35)" 怎么办？
**A:** 这是 OpenSSL 配置问题。
1. 检查 Python OpenSSL 版本
2. 尝试重新安装依赖
3. 在其他环境中测试

### Q: 认证错误怎么办？
**A:**
1. 检查 Cookie 是否正确复制
2. 确认 Cookie 没有过期
3. 尝试重新获取 Cookie
4. 检查网络连接

### Q: Claude 无法连接到 MCP 服务器怎么办？
**A:**
1. 检查 Claude Desktop 配置
2. 确认路径是否正确
3. 检查环境变量
4. 查看 Claude 日志
5. 使用 MCP Inspector 测试

### Q: 图片生成总是失败怎么办？
**A:**
1. 检查网络连接
2. 尝试不同的模型
3. 检查是否有地区限制
4. 查看错误信息

---

## 💡 进阶问题

### Q: 如何自定义会话系统提示？
**A:** 主服务当前没有独立的 `system_instruction` 参数。需要稳定复用指令时，使用 Gem 或提示词管理工具。

### Q: 支持多个 Cookie 切换吗？
**A:** 支持本地浏览器 profile 选择。先调用 `gemini_list_browser_cookie_profiles`，再用
`gemini_get_cookie_from_browser(profile="...")` 加载目标 profile；也可以修改环境变量后重启。

### Q: 可以在服务器运行时更新 Cookie 吗？
**A:** 可以。`gemini_get_cookie_from_browser` 会更新当前运行时 Cookie 并重置客户端；手动修改宿主
环境变量后仍需重启 MCP 进程。macOS Keychain 超时可用
`GEMINI_BROWSER_COOKIE_TIMEOUT_SECONDS` 调整。

### Q: 支持流式响应吗？
**A:** Gemini Web 上游流可通过 `gemini_chat_stream` 或 `gemini_send_message_stream` 使用。
当前 MCP 工具会归一化并收集所有片段，然后一次性返回正文；兼容名称中的 `_stream`
不表示 MCP 客户端能收到增量 chunk。结构化结果的 `stream.delivery` 会明确标为 `collected`。

---

## ⚖️ 合规与安全

### Q: 使用这个工具违反 Google 服务条款吗？
**A:** 本工具仅供研究和教育目的。使用时请了解潜在风险，并承担相应责任。

### Q: Cookie 安全吗？
**A:** Cookie 有访问权限。请：
1. 不要分享 Cookie
2. 不要将 Cookie 提交到 Git
3. 使用专门的账户用于研究
4. 定期更新 Cookie

### Q: 我应该用主要 Google 账户吗？
**A:** 不建议。最好使用一个专门的研究账户。

---

## 📚 更多帮助

如果您的问题不在上述列表中，请：
1. 查看 [故障排除](./troubleshooting.md)
2. 阅读 [工具使用手册](./tools.md)
3. 查看 [Changelog](./changelog.md)
