"""Shared types, dynamic monkeypatch seam resolution, and client guards for manage tools."""

from __future__ import annotations

from collections.abc import Coroutine
from functools import wraps
import inspect
import json
import logging
import sys
from typing import Any, Callable, Literal, Optional, TypeVar, cast

from ..adapters import attach_domain_result, domain_text, exception_text
from ..adapters.mcp_sdk import MCPServer, TextContent
from ..client_manager import ClientAuthenticationRequired, ClientRateLimited
from ..client_wrapper import get_gemini_client, initialize_client
from ..domain import DomainErrorCode, DomainResult
from ..infrastructure.account_identity import current_account_key
from ..infrastructure.rpc_contracts import RawRPCData as _RawRPCData
from ..services.history import account_read_scope, bind_account_read_client, check_account_read
from .manifest_data import WEB_FEATURE_PROBES

_F = TypeVar("_F", bound=Callable[..., Any])
ToolFunctionsMap = dict[str, Callable[..., Coroutine[Any, Any, list[TextContent]]]]

logger = logging.getLogger("src.tools.manage")

_ACCOUNT_CHANGED_MESSAGE = "Gemini account changed or is unavailable."
_AUTH_REQUIRED_MESSAGE = "Gemini authentication is required."

ResponseFormat = Literal["markdown", "json"]
HistoryResponseFormat = Literal["compact", "markdown", "json"]
FeatureSurface = Literal[
    "all",
    "history",
    "library",
    "notebooks",
    "remy",
    "sharing",
    "usage",
    "personalization",
    "import",
    "scheduled",
    "tool_modes",
]
UsageScope = Literal["quota", "model_state", "all"]
ScheduledScope = Literal["active", "inactive", "all"]
HistoryAction = Literal["list", "scan", "search", "read", "export"]
NotebookAction = Literal["list", "chats"]
NotebookSource = Literal["gemini", "notebooklm"]
AccountInventorySurface = Literal[
    "capabilities",
    "status",
    "features",
    "links",
    "usage",
    "library",
    "notebooks",
    "notebook_chats",
    "scheduled",
    "modes",
    "models",
]
ManifestScope = Literal[
    "all",
    "chat",
    "core",
    "history",
    "account",
    "notebooks",
    "scheduled",
    "media",
    "files",
    "research",
    "gems",
    "cookie",
    "prompts",
]
DoctorStatus = Literal["ok", "warn", "error", "skip"]
CleanupTarget = Literal["all", "chats", "scheduled"]

CONVERSATION_HISTORY_FILTERS: tuple[dict[str, Any], ...] = (
    {
        "name": "ui_recent",
        "filter": [False, None, True],
        "description": "Main Gemini Web recent conversation history bucket.",
    },
    {
        "name": "ui_pinned",
        "filter": [True, None, True],
        "description": "Main Gemini Web pinned conversation history bucket.",
    },
    {
        "name": "recent_p3_true",
        "filter": [False, None, True, None, True],
        "description": "Recent bucket with the frontend P3 metadata flag set true.",
    },
    {
        "name": "pinned_p3_true",
        "filter": [True, None, True, None, True],
        "description": "Pinned bucket with the frontend P3 metadata flag set true.",
    },
    {
        "name": "recent_p3_false",
        "filter": [False, None, True, None, False],
        "description": "Recent bucket variant used by frontend refill paths after history mutations.",
    },
    {
        "name": "pinned_p3_false",
        "filter": [True, None, True, None, False],
        "description": "Pinned bucket variant used by frontend refill paths after history mutations.",
    },
    {
        "name": "recent_field3_false_p3_true",
        "filter": [False, None, False, None, True],
        "description": "Recent bucket with the frontend field-3 boolean disabled and P3 set true.",
    },
)

_SCOPED_ACCOUNT_READ_TOOLS = {
    "gemini_history",
    "gemini_list_chats",
    "gemini_scan_chat_history_sources",
    "gemini_read_chat",
    "gemini_search_chats",
    "gemini_export_chat",
    "gemini_notebooks",
    "gemini_list_notebooks",
    "gemini_list_notebook_chats",
}


def _manage_sym(name: str, default: Any) -> Any:
    """Resolve symbols through ``src.tools.manage`` so test monkeypatches apply everywhere."""
    facade = sys.modules.get("src.tools.manage")
    if facade is not None and hasattr(facade, name):
        return getattr(facade, name)
    return default


def _active_account_key() -> str | None:
    fn = _manage_sym("current_account_key", current_account_key)
    value = fn()
    return str(value) if isinstance(value, str) and value else None


def _text_response(text: str) -> list[TextContent]:
    return [TextContent(type="text", text=text)]


def _json_response(payload: Any) -> list[TextContent]:
    """Serialize payload as a single JSON TextContent (for response_format='json')."""
    return _text_response(json.dumps(payload, ensure_ascii=False, separators=(",", ":")))


def _json_or_markdown(
    payload: Any,
    response_format: ResponseFormat,
    render_markdown: Callable[[], str],
    *,
    domain_result: DomainResult[Any] | None = None,
) -> list[TextContent]:
    if response_format == "json":
        json_fn = _manage_sym("_json_response", _json_response)
        content: list[TextContent] = json_fn(payload)
        return attach_domain_result(content, domain_result, use_result_data=True) if domain_result is not None else content
    text = render_markdown()
    return domain_text(domain_result, text, use_result_data=True) if domain_result is not None else _text_response(text)


def _auth_failure_response(message: str = _ACCOUNT_CHANGED_MESSAGE) -> list[TextContent]:
    return domain_text(DomainResult.failure(DomainErrorCode.AUTH_REQUIRED, message), message)


def _invalid_arg_response(domain_message: str, display_message: Optional[str] = None) -> list[TextContent]:
    return domain_text(
        DomainResult.failure(DomainErrorCode.INVALID_ARGUMENT, domain_message),
        display_message if display_message is not None else domain_message,
    )


def _logged_manage_error(log_prefix: str, user_prefix: str, exc: Exception) -> list[TextContent]:
    logger.error(f"{log_prefix}: {exc}")
    return _text_response(f"{user_prefix}: {str(exc)}")


async def _ensure_manage_client(operation: str) -> Optional[list[TextContent]]:
    """Initialize the client for manage tools, turning auth/rate-limit bounds into structured errors."""
    init_fn = _manage_sym("initialize_client", initialize_client)
    try:
        await init_fn()
    except (ClientAuthenticationRequired, ClientRateLimited) as error:
        return exception_text(error, logger=logger, operation=operation)
    return None


async def _prepare_manage_client(
    operation: str,
    *,
    unsupported_rpc_message: str | None = None,
    bind_read_scope: bool = False,
) -> tuple[Any, Optional[list[TextContent]]]:
    """Initialize and return a ready client (or structured error content)."""
    get_client_fn = _manage_sym("get_gemini_client", get_gemini_client)
    if bind_read_scope:
        if (init_err := await _ensure_manage_client(operation)) is not None:
            return None, init_err
        client = bind_account_read_client(get_client_fn())
    else:
        client = get_client_fn()
        if (init_err := await _ensure_manage_client(operation)) is not None:
            return None, init_err
    if unsupported_rpc_message and not hasattr(client, "_batch_execute"):
        return None, _text_response(unsupported_rpc_message)
    return client, None


async def _prepare_fenced_manage_client(
    operation: str,
    *,
    unsupported_rpc_message: str | None = None,
) -> tuple[Any, str, Optional[list[TextContent]]]:
    """Initialize client and verify account-owner continuity before remote mutations."""
    initial_owner = _active_account_key()
    get_client_fn = _manage_sym("get_gemini_client", get_gemini_client)
    client = get_client_fn()
    if (init_err := await _ensure_manage_client(operation)) is not None:
        return None, "", init_err
    current_owner = _active_account_key()
    if not current_owner or (initial_owner and current_owner != initial_owner):
        return None, "", _auth_failure_response()
    if unsupported_rpc_message and not hasattr(client, "_batch_execute"):
        return None, "", _text_response(unsupported_rpc_message)
    return client, current_owner, None


def _get_probe(surface: str, name: str) -> dict[str, str]:
    probes = _manage_sym("WEB_FEATURE_PROBES", WEB_FEATURE_PROBES)
    for probe in probes:
        if probe["surface"] == surface and probe["name"] == name:
            return dict(probe)
    raise KeyError(f"Unknown Gemini Web probe: {surface}.{name}")


async def _execute_observed_rpc(client: Any, probe: dict[str, str]) -> Any:
    return await client._batch_execute(
        [_RawRPCData(probe["rpcid"], probe["payload"])],
        source_path=probe["source_path"],
        close_on_error=False,
    )


def _client_rpc_context_diagnostic(client: Any) -> dict[str, Any]:
    return {
        "client_language": getattr(client, "language", None),
        "client_build_label": getattr(client, "client_build_label", None) or getattr(client, "build_label", None),
        "has_session_id": bool(getattr(client, "session_id", None)),
        "account_status": str(getattr(client, "account_status", "")),
    }


def _conditional_tool_decorator(mcp: MCPServer, enabled_tool_names: set[str]):
    """Register selected tools; fence history/Notebook reads to the starting account."""

    def _tool(tool_name: str, annotations: Any) -> Callable[[_F], _F]:
        def decorator(func: _F) -> _F:
            registered: Any = func
            if tool_name in _SCOPED_ACCOUNT_READ_TOOLS:

                @wraps(func)
                async def scoped(*args: Any, **kwargs: Any) -> Any:
                    bound = inspect.signature(func).bind_partial(*args, **kwargs)
                    bound.apply_defaults()
                    inputs = bound.arguments
                    if tool_name == "gemini_notebooks" and inputs.get("source") == "notebooklm":
                        return await func(*args, **kwargs)
                    action = inputs.get("action")
                    if (
                        (
                            tool_name in {"gemini_read_chat", "gemini_export_chat"}
                            or (tool_name == "gemini_history" and action in {"read", "export"})
                        )
                        and not str(inputs.get("chat_id") or "").strip()
                    ):
                        text = (
                            "❌ 导出聊天需要提供 chat_id。"
                            if tool_name == "gemini_export_chat"
                            else "❌ 读取聊天需要提供 chat_id。"
                        )
                        return _invalid_arg_response("chat_id is required.", text)
                    if (
                        (tool_name == "gemini_search_chats" or (tool_name == "gemini_history" and action == "search"))
                        and not str(inputs.get("query") or "").strip()
                    ):
                        return _invalid_arg_response("query is required.")
                    original = _active_account_key()
                    init_fn = _manage_sym("initialize_client", initialize_client)
                    try:
                        await init_fn()
                    except ClientRateLimited as e:
                        return exception_text(e, logger=logger, operation=tool_name)
                    except PermissionError:
                        return _auth_failure_response(_AUTH_REQUIRED_MESSAGE)
                    owner = _active_account_key()
                    if not owner or (original and owner != original):
                        return _auth_failure_response()
                    try:
                        with account_read_scope(owner):
                            output = await func(*args, **kwargs)
                            check_account_read()
                            return output
                    except PermissionError:
                        return _auth_failure_response()
                    except Exception:
                        if _active_account_key() != owner:
                            return _auth_failure_response()
                        raise

                registered = scoped
            if tool_name in enabled_tool_names:
                mcp.tool(annotations=annotations)(registered)
            return cast(_F, registered)

        return decorator

    return _tool
