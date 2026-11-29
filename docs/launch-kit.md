# Gemini Web MCP Launch Kit

Use this evergreen kit when announcing or redistributing Gemini Web MCP. Do not present an older GitHub release as the current source line without checking its tag, wheel filename, and source version.

## Canonical links

- Repository: https://github.com/Luckycat133/gemini-web-mcp
- Development source: https://github.com/Luckycat133/gemini-web-mcp/tree/chore/refactor-redundancy-gemini-web-mcp-20261128-08aac21
- Release history: https://github.com/Luckycat133/gemini-web-mcp/releases
- Runtime skill: https://github.com/Luckycat133/gemini-web-mcp/tree/chore/refactor-redundancy-gemini-web-mcp-20261128-08aac21/.agents/skills/gemini-web-mcp
- ClawHub runtime skill: https://clawhub.ai/skills/gemini-web-mcp
- Development skill: https://github.com/Luckycat133/gemini-web-mcp/tree/chore/refactor-redundancy-gemini-web-mcp-20261128-08aac21/.agents/skills/gemini-web-mcp-development
- Client examples: https://github.com/Luckycat133/gemini-web-mcp/blob/chore/refactor-redundancy-gemini-web-mcp-20261128-08aac21/docs/client-examples.md

## Verified install snippets

Install in an isolated environment, start the real MCP stdio server, and call an auth-free text tool:

```bash
uvx --from git+https://github.com/Luckycat133/gemini-web-mcp@bc6a42839a068496cf1b1b0e82567282757a77b0 python -I -m src.onboarding
```

The source is pinned to a reviewed 0.24.5 commit SHA. The command checks `profile=function`, `enabled_tools=8` and `text_tool=ask-gemini` without forwarding Gemini Cookies or calling Gemini. Use a separate `python -I -m src.surfaces.account` entry for conversation and account management. [Source integration notes](source-update-integration.md)

The Skill commands below track the maintained refactor branch. The runtime commands above pin the 0.24.5 implementation by commit SHA. Install the runtime Skill for agents that operate the server:

```bash
clawhub install gemini-web-mcp
```

The Python package and Skills on this branch use `0.21.0`. Check the ClawHub listing for the version it distributes. To install the development branch's copy:

```bash
npx --yes skills@1.5.21 add \
  "https://github.com/Luckycat133/gemini-web-mcp#chore/refactor-redundancy-gemini-web-mcp-20261128-08aac21" \
  --skill gemini-web-mcp \
  --agent codex --copy --yes
```

Install the development skill for contributors changing the repository:

```bash
npx --yes skills@1.5.21 add \
  "https://github.com/Luckycat133/gemini-web-mcp#chore/refactor-redundancy-gemini-web-mcp-20261128-08aac21" \
  --skill gemini-web-mcp-development \
  --agent codex --copy --yes
```

For local development:

```bash
git clone https://github.com/Luckycat133/gemini-web-mcp.git
cd gemini-web-mcp
git checkout --detach bc6a42839a068496cf1b1b0e82567282757a77b0
python -m venv .venv
. .venv/bin/activate
pip install -e ".[all,dev]"
gemini-web-mcp
```

## Product summary

Gemini Web MCP is an MCP Python SDK v2 gateway and paired skill set. Its eight-tool main entry and six-tool account module can be enabled independently. `gemini-web-mcp` serves Chat, Task, media, Research and operation recovery. `python -I -m src.surfaces.account` serves existing conversations, Notebooks and Task metadata. The explicit `function-full` and `account-full` profiles preserve the prior tool catalogs.

The runtime skill and development skill are deliberately separate. Shared history services keep primary and compact typed results aligned, destructive results distinguish accepted requests from positive read-back evidence, and media results preserve requested, effective, and observed backend fields while treating a deliverable as local only after file/MIME/size metadata verification.

The ClawHub runtime bundle is MIT-0. The MCP server source and repository-development skill remain AGPL-3.0-only.

## Copy templates

### Short English

Gemini Web MCP gives Codex, Claude, VS Code, and other MCP clients access to Gemini Web. Start with the auth-free preflight for `gemini-web-mcp` and add `python -I -m src.surfaces.account` when you want to manage account data.

Repo: https://github.com/Luckycat133/gemini-web-mcp

### 简体中文

Gemini Web MCP 让 Codex、Claude、VS Code 等 MCP 客户端使用 Gemini Web。先运行无需账号的功能面预检；有明确的账号管理需求时，再添加 `python -I -m src.surfaces.account`。

Repo: https://github.com/Luckycat133/gemini-web-mcp

### Show HN body

```text
I built Gemini Web MCP, an agent-first MCP Python SDK v2 gateway plus separate runtime and development skills for Gemini Web workflows.

The development source separates Chat, Task, media and research from explicit account administration. Structured media results distinguish expected routing from observed backend evidence and verify local artifacts independently from response prose.

Credential-free MCP preflight:
uvx --from git+https://github.com/Luckycat133/gemini-web-mcp@bc6a42839a068496cf1b1b0e82567282757a77b0 python -I -m src.onboarding

The project uses reverse-engineered Gemini Web behavior and carries explicit account/Terms-of-Service risk. PR checks stay offline; live behavior is only claimed when separately observed with an opted-in dedicated account.

Repo: https://github.com/Luckycat133/gemini-web-mcp
```

## Distribution checklist

- The source or commit being announced passed CI and CodeQL.
- The one-command onboarding smoke installed the built wheel in a clean `uvx` environment and called the auth-free text tool.
- Codex, Claude Desktop, Claude Code, and VS Code example files still parse and use the intended profile.
- Runtime and development skills both validate from the single `.agents/skills` source, and the development skill installs directly from the repository.
- The ClawHub runtime listing version, source commit, MIT-0 bundle license, categories, topics, and security scan state were checked before announcement.
- A tag release, if announced, matches `pyproject.toml` and its wheel/sdist/skill asset names.
- Expected routing is not described as observed Gemini backend behavior.
- Live account behavior is reported separately from offline CI evidence.
