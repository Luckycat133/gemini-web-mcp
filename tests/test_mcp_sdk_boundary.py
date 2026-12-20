"""Architectural boundary test: only src/adapters/mcp_sdk.py may import the external mcp SDK."""

from __future__ import annotations

import ast
from pathlib import Path


def test_only_mcp_sdk_adapter_imports_mcp_directly() -> None:
    repo_root = Path(__file__).resolve().parent.parent
    src_root = repo_root / "src"
    allowed = (src_root / "adapters" / "mcp_sdk.py").resolve()

    violations: list[str] = []
    for py_file in sorted(src_root.rglob("*.py")):
        if py_file.resolve() == allowed:
            continue
        tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    if alias.name == "mcp" or alias.name.startswith("mcp."):
                        violations.append(f"{py_file.relative_to(repo_root)}:{node.lineno} import {alias.name}")
            elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
                if node.module == "mcp" or node.module.startswith("mcp."):
                    violations.append(f"{py_file.relative_to(repo_root)}:{node.lineno} from {node.module}")

    assert violations == [], f"Direct mcp SDK imports outside src/adapters/mcp_sdk.py: {violations}"
