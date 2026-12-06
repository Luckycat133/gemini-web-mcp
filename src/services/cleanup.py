"""Narrow cleanup workflow for explicitly marked test artifacts."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Awaitable, Callable, Literal

from ..infrastructure.account_identity import current_account_key
from ..infrastructure.rpc_parsers import extract_rpc_bodies
from .history import chat_to_dict, clamp_int, delete_chat_result, read_chat_turns
from .scheduled import delete_action, fetch_scheduled_registry, fetch_scheduled_task_by_id

CleanupTarget = Literal["all", "chats", "scheduled"]
FetchRegistry = Callable[[Any, int], Awaitable[tuple[list[dict[str, Any]], dict[str, Any]]]]
FetchByID = Callable[[Any, str, int], Awaitable[tuple[dict[str, Any] | None, dict[str, Any]]]]
ExtractBodies = Callable[[str, str], list[Any]]


def split_cleanup_markers(markers: str) -> list[str]:
    return [item for item in (value.strip() for value in markers.split(",")) if item]


def marker_hits(text: object, markers: list[str]) -> list[str]:
    haystack = str(text or "").lower()
    return [marker for marker in markers if marker.lower() in haystack]


def _verify_cleanup_account(
    expected_account: str | None,
    account_key_provider: Callable[[], str | None] = current_account_key,
) -> None:
    if expected_account is not None and account_key_provider() != expected_account:
        raise PermissionError("Gemini account changed or is unavailable.")


@dataclass(frozen=True)
class _CleanupScanOptions:
    """Immutable inputs shared by both cleanup scan phases."""

    markers: list[str]
    chat_limit: int
    scan_turns: bool
    dry_run: bool
    expected_account: str | None = None


async def _cleanup_matching_chats(
    client: object,
    options: _CleanupScanOptions,
    *,
    account_key_provider: Callable[[], str | None] = current_account_key,
) -> tuple[list[dict[str, Any]], list[dict[str, str]]]:
    matched_chats: list[dict[str, Any]] = []
    errors: list[dict[str, str]] = []
    if not options.dry_run:
        _verify_cleanup_account(options.expected_account, account_key_provider)
    if not hasattr(client, "list_chats"):
        errors.append({"target": "chats", "error": "list_chats unavailable"})
        return matched_chats, errors

    chats = (client.list_chats() or [])[: options.chat_limit]  # type: ignore[attr-defined]
    if not options.dry_run:
        _verify_cleanup_account(options.expected_account, account_key_provider)
    for chat in chats:
        if not options.dry_run:
            _verify_cleanup_account(options.expected_account, account_key_provider)
        item = chat_to_dict(chat)
        matched_fields: list[str] = []
        matched_markers = marker_hits(item.get("id"), options.markers)
        if matched_markers:
            matched_fields.append("id")
        title_hits = marker_hits(item.get("title"), options.markers)
        if title_hits:
            matched_fields.append("title")
            matched_markers.extend(title_hits)
        if options.scan_turns and item.get("id") and hasattr(client, "read_chat"):
            try:
                _history, turns = await read_chat_turns(client, item["id"], 20, 300)
                if not options.dry_run:
                    _verify_cleanup_account(options.expected_account, account_key_provider)
                for turn in turns:
                    hits = marker_hits(turn.get("text"), options.markers)
                    if hits:
                        matched_fields.append("turn")
                        matched_markers.extend(hits)
                        break
            except PermissionError:
                if not options.dry_run:
                    raise
                errors.append({"target": f"chat:{item.get('id')}", "error": "PermissionError"})
            except Exception as exc:
                if not options.dry_run:
                    _verify_cleanup_account(options.expected_account, account_key_provider)
                errors.append({"target": f"chat:{item.get('id')}", "error": type(exc).__name__})
        if matched_fields:
            deleted = False
            delete_error = ""
            verification_status = "dry_run" if options.dry_run else "not_attempted"
            if not options.dry_run:
                _verify_cleanup_account(options.expected_account, account_key_provider)
                if not hasattr(client, "delete_chat"):
                    delete_error = "delete_chat unavailable"
                    verification_status = "capability_unavailable"
                else:
                    try:
                        delete_kwargs: dict[str, Any] = {}
                        if options.expected_account is not None:
                            delete_kwargs["expected_account"] = options.expected_account
                        result = await delete_chat_result(client, item["id"], **delete_kwargs)
                        _verify_cleanup_account(options.expected_account, account_key_provider)
                        if not result.ok and result.error_code == "AUTH_REQUIRED" and options.expected_account is not None:
                            raise PermissionError("Gemini account changed or is unavailable.")
                        deleted = bool(result.data and result.data.get("deleted") is True)
                        verification_status = result.meta.verification_status
                        if not result.ok and result.error is not None:
                            delete_error = f"{result.error.code.value}: {result.error.message}"
                    except PermissionError:
                        raise
                    except Exception as exc:
                        _verify_cleanup_account(options.expected_account, account_key_provider)
                        delete_error = type(exc).__name__
                        verification_status = "delete_error"
            matched_chats.append(
                {
                    "id": item.get("id"),
                    "title": item.get("title"),
                    "matched_fields": sorted(set(matched_fields)),
                    "matched_markers": sorted(set(matched_markers)),
                    "deleted": deleted,
                    "verification_status": verification_status,
                    "delete_error": delete_error,
                }
            )
    return matched_chats, errors


async def _cleanup_matching_scheduled(
    client: object,
    options: _CleanupScanOptions,
    *,
    fetch_registry: FetchRegistry,
    fetch_by_id: FetchByID,
    extract_bodies: ExtractBodies,
    account_key_provider: Callable[[], str | None] = current_account_key,
) -> tuple[list[dict[str, Any]], list[dict[str, str]]]:
    matched_scheduled: list[dict[str, Any]] = []
    errors: list[dict[str, str]] = []
    if not options.dry_run:
        _verify_cleanup_account(options.expected_account, account_key_provider)
    if not hasattr(client, "_batch_execute"):
        errors.append({"target": "scheduled", "error": "_batch_execute unavailable"})
        return matched_scheduled, errors

    try:
        entries, _diagnostic = await fetch_registry(client, 300)
        if not options.dry_run:
            _verify_cleanup_account(options.expected_account, account_key_provider)
        for item in entries:
            if not options.dry_run:
                _verify_cleanup_account(options.expected_account, account_key_provider)
            search_text = "\n".join(
                str(item.get(key, "")) for key in ("id", "title", "instructions", "schedule_label")
            )
            matched_markers = marker_hits(search_text, options.markers)
            if not matched_markers:
                continue
            deleted = False
            delete_error = ""
            verification_status = "dry_run"
            if not options.dry_run:
                try:
                    _verify_cleanup_account(options.expected_account, account_key_provider)
                    del_kwargs: dict[str, Any] = {}
                    if options.expected_account is not None:
                        del_kwargs["expected_account"] = options.expected_account
                    result = await delete_action(
                        client,
                        action_id=str(item["id"]),
                        max_chars=300,
                        fetch_registry=fetch_registry,
                        fetch_by_id=fetch_by_id,
                        extract_bodies=extract_bodies,
                        **del_kwargs,
                    )
                    _verify_cleanup_account(options.expected_account, account_key_provider)
                    verification_status = str(result["verification_status"])
                    deleted = bool(
                        result["ok"]
                        and (
                            result.get("deleted_by_id_after_delete") is True
                            or verification_status == "not_visible_not_readable_by_id"
                        )
                    )
                except PermissionError:
                    raise
                except Exception as exc:
                    _verify_cleanup_account(options.expected_account, account_key_provider)
                    delete_error = type(exc).__name__
                    verification_status = "delete_error"
            matched_scheduled.append(
                {
                    "id": item.get("id"),
                    "title": item.get("title"),
                    "task_state": item.get("task_state"),
                    "matched_markers": sorted(set(matched_markers)),
                    "deleted": deleted,
                    "verification_status": verification_status,
                    "delete_error": delete_error,
                }
            )
    except PermissionError:
        raise
    except Exception as exc:
        if not options.dry_run:
            _verify_cleanup_account(options.expected_account, account_key_provider)
        errors.append({"target": "scheduled", "error": type(exc).__name__})
    return matched_scheduled, errors


async def cleanup_test_artifacts_payload(
    client: object,
    markers: str = "codex-,Cleanup Verification Marker",
    target: CleanupTarget = "all",
    dry_run: bool = True,
    max_chats: int = 25,
    scan_turns: bool = False,
    *,
    fetch_registry: FetchRegistry = fetch_scheduled_registry,
    fetch_by_id: FetchByID = fetch_scheduled_task_by_id,
    extract_bodies: ExtractBodies = extract_rpc_bodies,
    expected_account: str | None = None,
    account_key_provider: Callable[[], str | None] = current_account_key,
) -> dict[str, Any]:
    marker_list = split_cleanup_markers(markers) or ["codex-"]
    effective_account: str | None = None
    if not dry_run:
        if expected_account is not None:
            if not expected_account:
                raise PermissionError("Gemini account changed or is unavailable.")
            effective_account = expected_account
            _verify_cleanup_account(effective_account, account_key_provider)
        else:
            effective_account = account_key_provider()
    options = _CleanupScanOptions(
        markers=marker_list,
        chat_limit=clamp_int(max_chats, default=25, minimum=1, maximum=100),
        scan_turns=scan_turns,
        dry_run=dry_run,
        expected_account=effective_account,
    )

    matched_chats: list[dict[str, Any]] = []
    matched_scheduled: list[dict[str, Any]] = []
    errors: list[dict[str, str]] = []
    if target in {"all", "chats"}:
        matched_chats, chat_errors = await _cleanup_matching_chats(
            client,
            options,
            account_key_provider=account_key_provider,
        )
        errors.extend(chat_errors)
    if target in {"all", "scheduled"}:
        matched_scheduled, scheduled_errors = await _cleanup_matching_scheduled(
            client,
            options,
            fetch_registry=fetch_registry,
            fetch_by_id=fetch_by_id,
            extract_bodies=extract_bodies,
            account_key_provider=account_key_provider,
        )
        errors.extend(scheduled_errors)

    return {
        "name": "gemini_cleanup_test_artifacts",
        "dry_run": dry_run,
        "target": target,
        "markers": marker_list,
        "scan_turns": scan_turns,
        "max_chats": options.chat_limit,
        "matched_chat_count": len(matched_chats),
        "matched_scheduled_count": len(matched_scheduled),
        "deleted_chat_count": sum(1 for item in matched_chats if item.get("deleted")),
        "deleted_scheduled_count": sum(1 for item in matched_scheduled if item.get("deleted")),
        "matched_chats": matched_chats,
        "matched_scheduled_actions": matched_scheduled,
        "errors": errors,
    }


def format_cleanup_markdown(payload: dict[str, Any]) -> str:
    lines = [
        "## Gemini Test Artifact Cleanup",
        f"Dry run: {payload['dry_run']} · Target: {payload['target']} · Markers: {', '.join(payload['markers'])}",
        (
            f"Matches: chats={payload['matched_chat_count']}, "
            f"scheduled={payload['matched_scheduled_count']} · "
            f"Deleted: chats={payload['deleted_chat_count']}, scheduled={payload['deleted_scheduled_count']}"
        ),
    ]
    if payload["matched_chats"]:
        lines.extend(["", "### Chats"])
        for item in payload["matched_chats"]:
            status = "deleted" if item.get("deleted") else item.get("verification_status") or "matched"
            if item.get("delete_error"):
                status = f"error={item['delete_error']}"
            lines.append(
                f"- {item.get('title') or '(untitled)'} ({item.get('id')}) "
                f"[{status}; fields={','.join(item.get('matched_fields', []))}]"
            )
    if payload["matched_scheduled_actions"]:
        lines.extend(["", "### Scheduled Actions"])
        for item in payload["matched_scheduled_actions"]:
            status = item.get("verification_status") or ("deleted" if item.get("deleted") else "matched")
            if item.get("delete_error"):
                status = f"error={item['delete_error']}"
            lines.append(f"- {item.get('title') or '(untitled)'} ({item.get('id')}) [{status}]")
    if payload["errors"]:
        lines.extend(["", "### Errors"])
        for item in payload["errors"]:
            lines.append(f"- {item['target']}: {item['error']}")
    if payload["dry_run"]:
        lines.extend(["", "Set dry_run=false to delete the matched test artifacts."])
    return "\n".join(lines)


_cleanup_test_artifacts_payload = cleanup_test_artifacts_payload
_format_cleanup_markdown = format_cleanup_markdown
