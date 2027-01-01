# 贡献指南

感谢你考虑为 Gemini MCP Server 贡献代码。本指南说明开发环境、代码规范、测试要求和提交流程。

> 仓库内部的 [`AGENTS.md`](../AGENTS.md) 是给 AI agent 的精简规范，本文是给人贡献者的展开版，两者一致。

---

## 开发环境

先把仓库开发 skill 安装到 Codex；它与仅用于操作 MCP 工具的运行时 skill 分离：

```bash
npx --yes skills@1.5.21 add \
  "https://github.com/Luckycat133/gemini-web-mcp#main" \
  --skill gemini-web-mcp-development \
  --agent codex --copy --yes
```

```bash
# 1. 克隆并进入 venv
python -m venv .venv && . .venv/bin/activate

# 2. 安装全量依赖 + 测试
pip install -e ".[all,dev]"

# 3. 验证安装
python -m ruff check src tests scripts       # 语法、导入与未定义名称
python -m mypy src scripts                   # 运行时与维护脚本类型检查
python -m pytest -q                          # 全量离线测试套件
python scripts/run_contract_checklist.py     # 稳定架构契约清单
python scripts/check_dependency_contract.py  # 直接依赖 / optional extra 契约
python scripts/smoke_profiles.py             # 代表 profile 完整工具名快照
python scripts/snapshot_mcp_v2_contract.py    # v2 工具名/schema/annotation golden 候选
python scripts/smoke_mcp_protocol.py          # 两个 stdio 入口 auto/legacy 真实 list/call
gemini-mcp-onboarding                         # 无 Cookie 的安装后 stdio + 文本工具预检

# 4. 本地跑服务（默认 core 工具面）
GEMINI_TOOLS=core python -m src.server
# 或安装后的 console entrypoint：GEMINI_TOOLS=core gemini-mcp-server
# 低 token facade：gemini-mcp-skill-server

# 5. 用 MCP Inspector 交互式调试
pip install "mcp[cli]"
mcp dev src/server.py
```

需要 Cookie 才能做端到端验证；纯单元测试不需要。详见 [Cookie 获取指南](./cookie-setup.md)。

---

## 代码风格

| 项 | 约定 |
|---|---|
| Python 版本 | 3.11+（`pyproject.toml` 锁定 `target-version = "py311"`） |
| 缩进 | 4 空格 |
| 行宽 | 120 列（Ruff 配置） |
| 命名 | `snake_case` 函数/变量；工具名前缀 `gemini_` |
| 类型 | 鼓励类型标注；Mypy 配 `python_version = "3.11"` |
| 模块组织 | 按工具域分组（`chat.py` / `media.py` / `file.py` / `research.py` / `manage.py` / `prompts.py`） |
| 共享逻辑 | 放 `src/tools/utils.py`，不要在多个工具里复制粘贴 |

核心运行时代码在 `src/`：
- `server.py` —— 主 MCP 入口
- `skill_server.py` —— 低 token skill surface
- `onboarding.py` —— 公开安装预检、显式实时文本示例和本地图像产物验证
- `client_wrapper.py` / `client_manager.py` / `cookie_manager.py` / `session_manager.py` —— 客户端/会话/Cookie
- `src/tools/` —— 工具实现
- `src/tools/manifest_data.py` —— 纯数据（`WEB_UI_CAPABILITIES` / `WEB_FEATURE_PROBES` / `TOOL_MANIFEST`）

更详细的结构看 [技术架构](./architecture.md)。

---

## 测试规范

- 测试文件放 `tests/test_*.py`，名字描述被测行为
- 工具面变更要同时断言**工具注册**和 **MCP annotations**（`readOnlyHint` / `destructiveHint` / `openWorldHint` 等）
- 用户可见能力或安全元数据变更时，同步更新 MCP 合同评估。[合同评估](../evaluations/gemini_web_mcp_contract.xml)
- `scripts/run_contract_checklist.py` 是快速、可诊断的架构契约门禁；它不替代 Python 3.11/3.12 上的全量测试
- 交付前必跑：

```bash
python -m ruff check src tests scripts
python -m mypy src scripts
python -m pytest -q
python scripts/run_contract_checklist.py
# 入口、profile、打包或协议敏感变更额外跑：
python scripts/smoke_profiles.py
python scripts/snapshot_mcp_v2_contract.py
python scripts/smoke_mcp_protocol.py
# 构建后还要从源码目录外，以隔离 uvx 环境调用 dist wheel：
uvx --from "$PWD"/dist/*.whl gemini-mcp-onboarding
```

---

## 提交规范

参考近期历史，用简洁的祈使句 + conventional prefix：

- `refactor: ...` —— 重构，不改行为
- `feat: ...` —— 新功能
- `fix: ...` —— bug 修复
- `chore(deps): ...` —— 依赖/构建
- `docs: ...` —— 文档
- `chore(release): ...` —— 版本发布

**一个 commit 一个逻辑变更**。不要把重构和新功能塞进同一个 commit。

---

## Pull Request 清单

PR 描述请包含：

1. **Summary** —— 改了什么、为什么
2. **Tests run** —— `pytest -q` 结果，必要时附 `py_compile`
3. **Configuration / environment changes** —— 新增/修改的环境变量、依赖、构建步骤
4. **Tool-surface / privacy / destructive implications** ——
   - 是否新增/删除/重命名工具？
   - 是否改变工具参数或 annotations？
   - 是否引入读取私密聊天文本的路径？
   - 是否新增 destructive 操作？
   - 即使是"无变更"也要显式写明
5. **Link issues** —— 关联 issue（若有）

> 工具名、参数、annotations 和用户可见的输出文本应保持稳定。重构时优先"dispatcher + handler"模式，逐字保留输出文本，避免破坏依赖文本匹配的 agent。

涉及 Gemini Web RPC、parser 或 `gemini-webapi` 依赖时，先运行完全离线的
`tests/test_live_canary.py`。真实兼容性验证只能使用
[`live-canary.yml`](../.github/workflows/live-canary.yml) 和专用测试账号；不要把 Cookie 放入
PR、测试参数或本地输出。canary 配置与诊断 allowlist 见
[live-canary.md](./live-canary.md)。

---

## 安全注意事项

**绝不提交**：`.env`、`cookies.json`、`prompts.json`、`generated_media/`、`artifacts/`、日志。用 `.env.example` 只记录变量名。

工具安全分层（写新工具时对照）：
- **只读发现**（`readOnlyHint=True`）—— 默认首选
- **读取私密聊天文本**（`READS_PRIVATE_REMOTE`）—— 需显式用户意图
- **远端修改**（`MUTATES_REMOTE`）—— 标注
- **本地修改**（`MUTATES_LOCAL`）
- **破坏性**（`destructiveHint=True`）—— 删除/重置类操作，需二次确认

默认工具面是 `core`（高价值 AI 工具 + 只读 helpers）。需要 account/history/Gems 管理能力时才用 `GEMINI_TOOLS=all`。把读私密文本或删除账号数据的工具默认暴露给普通 agent 是不允许的。

annotations 定义在 [src/tools/annotations.py](../src/tools/annotations.py)。

---

## Skill 与文档

若改动影响 agent 使用流程，同步更新：
- [`.agents/skills/gemini-web-mcp/SKILL.md`](../.agents/skills/gemini-web-mcp/SKILL.md) —— 公开可安装 skill
- [`.agents/skills/gemini-web-mcp-development/SKILL.md`](../.agents/skills/gemini-web-mcp-development/SKILL.md) —— 仓库开发 skill
- [docs/tools.md](./tools.md) —— 工具手册
- [docs/changelog.md](./changelog.md) —— 把用户可感知的变更追加到 `## [Unreleased]`，写清影响及迁移方法。按 Added、Changed、Deprecated、Removed、Fixed 或 Security 归类，完整提交历史通过版本对比链接查阅
- [docs/development-status.md](./development-status.md) —— 当已实现、部分完成或 owner 决策边界变化时同步更新

Skill 遵循 [agentskills.io](https://agentskills.io) 规范：`references/` 目录（复数）、description 含"何时使用"、`compatibility` 字段、SKILL.md < 500 行渐进式披露。

---

## 版本发布

发布流程（仅维护者）：

1. 同时更新 `pyproject.toml` 的 `project.version`、运行时 Skill 与开发 Skill frontmatter；运行时 banner 从已安装包元数据读取
2. 将 `docs/changelog.md` 的待发布内容归档到 `## [X.Y.Z] - YYYY-MM-DD`，使用实际发布日期，更新版本对比链接，留出新的 `## [Unreleased]`
3. 更新 README、客户端示例和 Launch Kit；固定 release URL 若存在必须匹配版本，公开 `uvx` 示例必须保留规范 Git 源，然后运行 `python scripts/check_version_consistency.py`
4. 运行 `python scripts/package_release.py --tag vX.Y.Z`（已有本地构建后端可加 `--offline`），验证实际 wheel/sdist/两个 Skill 的完整成员、源码字节与生成元数据。输出目录必须仅含本次版本的已验证资产；失败或中断后先重新验证，不发布不确定的产物
5. PR 合并后执行 `git tag -a vX.Y.Z -m "vX.Y.Z"` 并推送
6. `.github/workflows/release.yml` 会重新执行静态检查、全量离线测试、skill 校验、profile/协议 smoke 和 clean-wheel 安装；只有下载后的资产再次通过 tag/名称/wheel 元数据校验，才创建 GitHub Release

当前开发阶段沿用 `0.x` 版本线。新增能力或调整工具契约时递增次版本号，并说明迁移影响。兼容性修复使用补丁版本。日常 PR 将变更记入 `Unreleased`，集中到发布准备时定版。[SemVer](https://semver.org/) · [Keep a Changelog](https://keepachangelog.com/en/1.1.0/)

每次迭代围绕一个可独立验收的用户工作流或共享能力。独立功能分配下一个次版本，围绕既有能力的修复使用补丁号。重建开发历史时标明编号来源和提交边界，并在[原版本记录](version-history.md)保留发布证据。

---

## 行为准则

- 逆向工程访问 Gemini Web 仅供研究/教育；贡献的代码不应增加账户被风控的风险
- 不在代码或文档里硬编码个人路径（如 `/Users/xxx/`）或真实 Cookie
- 对破坏性操作保持保守默认（dry-run 优先，destructive 需显式参数）

有问题先开 issue 讨论，避免大改方向跑偏。祝你贡献顺利。
