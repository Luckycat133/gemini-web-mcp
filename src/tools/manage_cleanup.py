"""Destructive test-artifact cleanup tool and account-fenced adapter."""

from __future__ import annotations

from typing import Any

from ..adapters.mcp_sdk import MCPServer, TextContent
from ..infrastructure.rpc_parsers import extract_rpc_bodies as extract_registered_rpc_bodies
from ..services.cleanup import (
    cleanup_test_artifacts_payload as cleanup_test_artifacts_payload_service,
    format_cleanup_markdown,
    marker_hits,
    split_cleanup_markers,
)
from .annotations import DESTRUCTIVE_REMOTE
from .manage_schedules import _fetch_scheduled_registry, _fetch_scheduled_task_by_id
from .manage_types import (
    CleanupTarget,
    ResponseFormat,
    _active_account_key,
    _auth_failure_response,
    _conditional_tool_decorator,
    _json_or_markdown,
    _logged_manage_error,
    _manage_sym,
    _prepare_fenced_manage_client,
    _prepare_manage_client,
)

_split_cleanup_markers = split_cleanup_markers
_marker_hits = marker_hits
_format_cleanup_markdown = format_cleanup_markdown


async def _cleanup_test_artifacts_payload(
    client: object,
    markers: str = "codex-,Cleanup Verification Marker",
    target: CleanupTarget = "all",
    dry_run: bool = True,
    max_chats: int = 25,
    scan_turns: bool = False,
    *,
    expected_account: str | None = None,
) -> dict[str, Any]:
    """Compatibility adapter over the shared account-fenced cleanup service."""
    return await cleanup_test_artifacts_payload_service(
        client,
        markers=markers,
        target=target,
        dry_run=dry_run,
        max_chats=max_chats,
        scan_turns=scan_turns,
        fetch_registry=_manage_sym("_fetch_scheduled_registry", _fetch_scheduled_registry),
        fetch_by_id=_manage_sym("_fetch_scheduled_task_by_id", _fetch_scheduled_task_by_id),
        extract_bodies=_manage_sym("_extract_rpc_bodies", extract_registered_rpc_bodies),
        expected_account=expected_account,
        account_key_provider=_active_account_key,
    )


def _register_cleanup_tools(mcp: MCPServer, enabled_tool_names: set[str]) -> None:
    _tool = _conditional_tool_decorator(mcp, enabled_tool_names)

    @_tool("gemini_cleanup_test_artifacts", DESTRUCTIVE_REMOTE)
    async def gemini_cleanup_test_artifacts(
        markers: str = "codex-,Cleanup Verification Marker",
        target: CleanupTarget = "all",
        dry_run: bool = True,
        max_chats: int = 25,
        scan_turns: bool = False,
        response_format: ResponseFormat = "markdown",
    ) -> list[TextContent]:
        """
        查找并可选删除测试产物。

        默认 dry_run=true；只有显式 dry_run=false 才删除命中 marker 的聊天或定时任务。
        scan_turns=true 会读取最近聊天正文，仅在需要清理正文 marker 时使用。
        """
        owner: str | None = None
        if dry_run:
            client, err = await _prepare_manage_client("gemini_cleanup_test_artifacts")
        else:
            client, owner, err = await _prepare_fenced_manage_client("gemini_cleanup_test_artifacts")
        if err is not None:
            return err

        payload_fn = _manage_sym("_cleanup_test_artifacts_payload", _cleanup_test_artifacts_payload)
        format_fn = _manage_sym("_format_cleanup_markdown", _format_cleanup_markdown)
        try:
            kwargs: dict[str, Any] = {
                "markers": markers,
                "target": target,
                "dry_run": dry_run,
                "max_chats": max_chats,
                "scan_turns": scan_turns,
            }
            if not dry_run and owner is not None:
                kwargs["expected_account"] = owner
            payload = await payload_fn(client, **kwargs)
            if not dry_run and owner and _active_account_key() != owner:
                return _auth_failure_response()
            return _json_or_markdown(payload, response_format, lambda: format_fn(payload))
        except PermissionError:
            return _auth_failure_response()
        except Exception as exc:
            if not dry_run and owner and _active_account_key() != owner:
                return _auth_failure_response()
            return _logged_manage_error("测试产物清理失败", "❌ 清理失败", exc)
