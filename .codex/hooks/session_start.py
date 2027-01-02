#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Read-only SessionStart context; malformed or out-of-scope input fails open."""
from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
CONTEXT = '先读 AGENTS.md；server.py / surfaces/function.py / surfaces/assist.py 保持为 src/services/ 的薄适配层，MCP SDK 与协议模型统一经 src/adapters/mcp_sdk.py 导入并维持 text/structured 兼容；共享 RPC 与会话核心在 gemini-web-core，tools/manage.py 仅为兼容注册适配器。'


def in_project(raw) -> bool:
    if not isinstance(raw, str) or not raw or not Path(raw).is_absolute():
        return False
    current = Path(raw).resolve(strict=True)
    if not current.is_dir() or (current != ROOT and ROOT not in current.parents):
        return False
    while current != ROOT:
        if any((current / marker).exists() for marker in ('.git', 'AGENTS.md', 'AGENTS.override.md', '.codex/config.toml', '.codex/hooks.json')):
            return False
        current = current.parent
    return True


def main() -> None:
    result = {}
    try:
        raw = sys.stdin.buffer.read(65537)
        if len(raw) <= 65536:
            data = json.loads(raw)
            if (
                isinstance(data, dict)
                and data.get("hook_event_name") == "SessionStart"
                and data.get("source") in ("startup", "resume", "compact", "clear")
                and in_project(data.get("cwd"))
                and in_project(str(Path.cwd()))
            ):
                result = {
                    "hookSpecificOutput": {
                        "hookEventName": "SessionStart",
                        "additionalContext": CONTEXT,
                    }
                }
    except (ValueError, TypeError, OSError, RuntimeError):
        pass
    print(json.dumps(result, ensure_ascii=False))


if __name__ == "__main__":
    main()
