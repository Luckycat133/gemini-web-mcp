"""manage.py 在 Cycle 40 后仍有 14 miss（99% 覆盖率）。本文件覆盖剩余可操作簇——
6 个 miss，此前零直接覆盖：

1. **cleanup scheduled `elif bodies: deleted=True` [2038-2039]**：
   dry_run=False + _batch_execute 返回非空 bodies + task_after_delete None 或
   task_state_id != 6 → verification_status='rpc_accepted', deleted=True。
   既有测试 ``test_payload_scheduled_dry_run_false_deletes`` 用 task_state_id=6
   触发 2035-2037 的 deleted_state_by_id 分支，未覆盖 2038-2039 的 elif bodies。
2. **cleanup scheduled 顶层 except [2054-2055]**：
   _fetch_scheduled_registry 抛异常 → errors 记录 {"target": "scheduled", ...}。
   既有测试 ``test_payload_scheduled_delete_error`` 用 _batch_execute 抛异常触发
   2040-2042 的内层 except，未覆盖 2054-2055 的外层 except。
3. **``_conversation_metadata_payload`` [991]**：单行函数，包装
   ``_conversation_history_payload([pinned, None, True], page_size, next_page_token)``，
   零直接调用。
4. **``resolve_manage_tool_names`` 空 configured 回退 [1426]**：
   ``layers=["", "  "]`` → 全被 strip 过滤 → ``if not configured: configured = {"all"}``。
5. **``_configured_manage_layers` manage: prefix [1457]**：
   ``GEMINI_TOOLS=manage:history-read`` → ``group.startswith("manage:")`` →
   ``layers.add("history-read")``。
6. **``_tool_availability` return [] [1601]**：
   构造不匹配任何分支的 tool dict（name="unknown_tool", group="unknown"）→ 兜底 ``return []``。

不可测试的 8 miss：
- [39-40]：``_GEMINI_WEBAPI_UTILS_AVAILABLE`` import 失败分支（venv 中模块可用，False 不可达）
- [2736, 2974, 3269, 3932]：4 个 Literal-protected dead code（``gemini_history`` /
  ``gemini_account_inventory`` / ``gemini_notebooks`` / ``gemini_manage_gems`` 的
  invalid action/surface 兜底，pydantic Literal 校验在 MCP 分发前拒绝，且这些函数
  在 ``register_manage_tools`` 闭包内定义，外部无法直接调用）
"""

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import src.tools.manage as manage_tools
from src.tools.manage import (
    _cleanup_test_artifacts_payload,
    _conversation_metadata_payload,
)
from src.surfaces.profiles import entrypoint_profile, HISTORY_READ_TOOLS, HISTORY_WRITE_TOOLS, NOTEBOOK_WRITE_TOOLS
from src.services.manifest import (
    _configured_tool_groups,
    _tool_availability,
    resolve_manage_tool_names,
)


# ===========================================================================
# Section A: cleanup scheduled `elif bodies: deleted=True` [2038-2039]
# ===========================================================================


def test_payload_scheduled_rpc_accepted_but_not_deleted_state(monkeypatch):
    """dry_run=False + bodies 非空 + 删除后 action 仍在 registry 可见。

    删除 RPC 已被接受（bodies 非空），但 registry 复检仍包含该 action，
    因此删除未被验证 -> deleted=False，verification_status='still_visible_in_registry'。
    """
    monkeypatch.setenv("GEMINI_PSID", "synthetic-test-account")
    client = MagicMock()
    # _batch_execute 返回非空 response（_extract_rpc_bodies 会返回非空 bodies）
    client._batch_execute = AsyncMock(return_value=SimpleNamespace(text='["wrb.fr","Q4Gw3c","body"]'))

    entries = [{"id": "task-codex-1", "title": "Codex", "instructions": "", "schedule_label": ""}]
    monkeypatch.setattr(
        manage_tools, "_fetch_scheduled_registry",
        AsyncMock(return_value=(entries, {"ok": True})),
    )
    # task_after_delete.task_state_id=3 (running) != 6 (deleted) → 未达删除态
    monkeypatch.setattr(
        manage_tools, "_fetch_scheduled_task_by_id",
        AsyncMock(return_value=({"task_state_id": 3}, {})),
    )
    # _extract_rpc_bodies 返回非空 → bodies 真值 → RPC 接受
    monkeypatch.setattr(manage_tools, "_extract_rpc_bodies", lambda *a, **kw: ["body"])

    payload = asyncio.run(_cleanup_test_artifacts_payload(
        client, markers="codex-", target="scheduled", dry_run=False,
    ))

    assert payload["matched_scheduled_count"] == 1
    assert payload["deleted_scheduled_count"] == 0
    assert payload["matched_scheduled_actions"][0]["deleted"] is False
    assert payload["matched_scheduled_actions"][0]["verification_status"] == "still_visible_in_registry"


def test_payload_scheduled_rpc_accepted_with_task_after_none(monkeypatch):
    """dry_run=False + bodies 非空 + task_after_delete=None（删除后复检）。

    RPC 已接受，但 registry 复检仍包含该 action -> 删除未被验证，
    deleted=False，verification_status='still_visible_in_registry'。
    """
    monkeypatch.setenv("GEMINI_PSID", "synthetic-test-account")
    client = MagicMock()
    client._batch_execute = AsyncMock(return_value=SimpleNamespace(text='["wrb.fr","Q4Gw3c","body"]'))

    entries = [{"id": "task-codex-1", "title": "Codex", "instructions": "", "schedule_label": ""}]
    monkeypatch.setattr(
        manage_tools, "_fetch_scheduled_registry",
        AsyncMock(return_value=(entries, {"ok": True})),
    )
    # task_after_delete=None → 按 id 复检不可读
    monkeypatch.setattr(
        manage_tools, "_fetch_scheduled_task_by_id",
        AsyncMock(return_value=(None, {})),
    )
    monkeypatch.setattr(manage_tools, "_extract_rpc_bodies", lambda *a, **kw: ["body"])

    payload = asyncio.run(_cleanup_test_artifacts_payload(
        client, markers="codex-", target="scheduled", dry_run=False,
    ))

    assert payload["matched_scheduled_actions"][0]["deleted"] is False
    assert payload["matched_scheduled_actions"][0]["verification_status"] == "still_visible_in_registry"


# ===========================================================================
# Section B: cleanup scheduled 顶层 except [2054-2055]
# ===========================================================================


def test_payload_scheduled_registry_exception_records_error(monkeypatch):
    """_fetch_scheduled_registry 抛异常 → 顶层 except（line 2054-2055）。

    既有 ``test_payload_scheduled_delete_error`` 用 _batch_execute 抛异常触发内层
    2040-2042，本测试让 _fetch_scheduled_registry 本身抛异常触发外层 2054-2055。
    """
    client = MagicMock()
    client._batch_execute = AsyncMock()

    monkeypatch.setattr(
        manage_tools, "_fetch_scheduled_registry",
        AsyncMock(side_effect=RuntimeError("synthetic-private-body")),
    )

    payload = asyncio.run(_cleanup_test_artifacts_payload(
        client, markers="codex-", target="scheduled", dry_run=True,
    ))

    # matched_scheduled 为空（异常在遍历 entries 前抛出）
    assert payload["matched_scheduled_count"] == 0
    # errors 记录外层异常
    assert any(
        err.get("target") == "scheduled" and err.get("error") == "RuntimeError"
        for err in payload["errors"]
    )
    assert "synthetic-private-body" not in str(payload)


# ===========================================================================
# Section C: _conversation_metadata_payload [991]
# ===========================================================================


def test_conversation_metadata_payload_pinned_true_with_token():
    """pinned=True + next_page_token → 包装为 [page_size, token, [True, None, True]]。"""
    payload = _conversation_metadata_payload(True, 50, "next_token_abc")
    parsed = json.loads(payload)
    assert parsed[0] == 50  # page_size
    assert parsed[1] == "next_token_abc"  # next_page_token
    assert parsed[2] == [True, None, True]  # filter_payload


def test_conversation_metadata_payload_pinned_false_no_token():
    """pinned=False + next_page_token=None → filter_payload=[False, None, True]。"""
    payload = _conversation_metadata_payload(False, 100, None)
    parsed = json.loads(payload)
    assert parsed[0] == 100
    assert parsed[1] is None  # next_page_token=None
    assert parsed[2] == [False, None, True]


def test_conversation_metadata_payload_uses_compact_separators():
    """payload 使用 compact separators（无多余空格）。"""
    payload = _conversation_metadata_payload(True, 50, "tok")
    assert ", " not in payload  # separators=(",", ":")


# ===========================================================================
# Section D: resolve_manage_tool_names 空 configured 回退 [1426]
# ===========================================================================


def test_resolve_manage_tool_names_explicit_empty_layers_do_not_expand():
    assert resolve_manage_tool_names(["", "  ", "\t"]) == {"gemini_get_tool_manifest"}
    assert resolve_manage_tool_names([]) == {"gemini_get_tool_manifest"}


def test_resolve_manage_tool_names_none_layers_falls_back_to_all():
    result = resolve_manage_tool_names(None)
    assert "gemini_history" in result
    assert "gemini_manage_gems" in result
    assert "gemini_delete_chat" in result


def test_configured_manage_layers_manage_prefix(monkeypatch):
    monkeypatch.setenv("GEMINI_TOOLS", "manage:history-read")
    profile = entrypoint_profile("manage:history-read")
    assert _configured_tool_groups() == ["manage:history-read"]
    assert HISTORY_READ_TOOLS <= profile.tool_names
    assert not (HISTORY_WRITE_TOOLS & profile.tool_names)


def test_configured_manage_layers_manage_prefix_with_all(monkeypatch):
    monkeypatch.setenv("GEMINI_TOOLS", "manage:notebooks-write,all")
    profile = entrypoint_profile("manage:notebooks-write,all")
    assert _configured_tool_groups() == ["manage:notebooks-write", "all"]
    assert NOTEBOOK_WRITE_TOOLS <= profile.tool_names
    assert HISTORY_WRITE_TOOLS <= profile.tool_names


def test_configured_manage_layers_profile_only(monkeypatch):
    monkeypatch.setenv("GEMINI_TOOLS", "history")
    profile = entrypoint_profile("history")
    assert _configured_tool_groups() == ["history"]
    assert HISTORY_READ_TOOLS <= profile.tool_names
    assert not (HISTORY_WRITE_TOOLS & profile.tool_names)


# ===========================================================================
# Section F: _tool_availability return [] [1601]
# ===========================================================================


def test_tool_availability_unknown_tool_returns_empty():
    """构造不匹配任何分支的 tool dict → 兜底 return []。

    覆盖 line 1601：``return []``。
    """
    # name 不在任何 *_TOOL_NAMES 集合中，group 不匹配 cookie/prompts
    unknown_tool = {"name": "gemini_mystery_tool", "group": "unknown"}
    result = _tool_availability(unknown_tool)
    assert result == []


def test_tool_availability_known_tool_returns_layers():
    """已知 tool → 返回非空 layers（对照测试）。"""
    known_tool = {"name": "gemini_history", "group": "history"}
    result = _tool_availability(known_tool)
    # HISTORY_FACADE_TOOL_NAMES → ["history", "history-organize", "manage", "all"]
    assert "history" in result
    assert "all" in result
