"""Plan read-back, recovery, and transport-model helpers for Deep Research."""

from __future__ import annotations

import asyncio
import logging
import sys
from collections.abc import Callable
from types import SimpleNamespace
from typing import Any

from gemini_web_core.constants import is_research_refusal_reply, resolve_model_name
from gemini_web_core.infrastructure.rpc_contracts import execute_contract, get_contract
from gemini_web_core.infrastructure.rpc_parsers import parse_contract_body, parse_rpc_envelope
from gemini_web_core.services.deadlines import await_before_deadline

logger = logging.getLogger(__name__)


class _ResearchPlanRejection:
    """Typed marker for a rejected Deep Research plan returned by RPC."""

    def __init__(self, metadata: tuple[str, str, str]) -> None:
        self.metadata = metadata


class _ResearchPlanRejectedError(RuntimeError):
    """Raised when Gemini rejects a Deep Research plan."""

    def __init__(self, cid: str | None = None, message: str = "") -> None:
        super().__init__(message)
        self.cid = cid


class null_scope:
    """Context manager fallback for test doubles and older clients."""

    def __enter__(self):
        return None

    def __exit__(self, exc_type, exc_value, traceback):
        return False


def _research_mod() -> Any:
    return sys.modules.get("src.services.research")


def _resolve_patch(name: str, fallback: Any) -> Any:
    mod = _research_mod()
    if mod is not None and hasattr(mod, name):
        return getattr(mod, name)
    return fallback


def _has_ready_research_document(response: Any) -> bool:
    document = getattr(response, "deep_research_document", None)
    content = getattr(document, "content", None)
    return bool(getattr(document, "ready", False)) and isinstance(content, str) and bool(content.strip())


def nonempty_identifier(value: Any) -> str | None:
    return value.strip() if isinstance(value, str) and value.strip() else None


def research_chat_id(
    *,
    plan: Any = None,
    chat: Any = None,
    response: Any = None,
) -> str | None:
    for owner in (chat, plan, response):
        identifier = nonempty_identifier(getattr(owner, "cid", None))
        if identifier:
            return identifier
    metadata = getattr(response, "metadata", None)
    if isinstance(metadata, list) and metadata:
        return nonempty_identifier(metadata[0])
    return None


def _safe_research_failure_reason(error: BaseException) -> str:
    """Classify known SDK errors without returning previews, identifiers, or exception text."""
    text = str(error)
    prefixes = (
        ("Gemini did not return a deep research plan.", "plan_missing"),
        ("Failed to generate contents. No output data found in response.", "no_output"),
        ("Gemini returned no usable output for deep research.", "research_no_output"),
        ("Permission denied. Account status:", "account_restricted"),
        (
            "The connection to Gemini was lost while generating the response, and recovery timed out.",
            "generation_recovery_timeout",
        ),
        ("Cannot poll deep research: the plan carries no chat id.", "research_chat_id_missing"),
    )
    for prefix, code in prefixes:
        if text.startswith(prefix):
            return code
    if " is not available for use. Account status:" in text:
        return "model_unavailable"
    return "unknown"


def is_capability_probe_false_negative(error: Exception) -> bool:
    text = str(error)
    return "appears not eligible for deep research" in text and "Failed: []" in text


def is_default_deep_research_transport(model: Any) -> bool:
    return getattr(model, "model_name", None) == "unspecified" or model == "unspecified"


def research_thinking_scope(
    client: Any,
    research_model: Any,
    resolved_model: str,
    thinking_level: str,
) -> Any:
    """Resolve the thinking scope for one Deep Research start request."""
    if is_default_deep_research_transport(research_model):
        return _resolve_patch("null_scope", null_scope)()
    thinking_scope = getattr(client, "thinking_scope", None)
    if thinking_scope is None:
        return _resolve_patch("null_scope", null_scope)()
    return thinking_scope(resolved_model, thinking_level)


async def read_existing_research_plan(client: Any, cid: str):
    """Read a complete original plan with the evidence-backed RPC contract."""
    contract = _resolve_patch("get_contract", get_contract)("research.chat_plan")
    response = await _resolve_patch("execute_contract", execute_contract)(client, contract.key, chat_id=cid)
    if getattr(response, "status_code", None) != 200:
        return None
    envelope = _resolve_patch("parse_rpc_envelope", parse_rpc_envelope)(
        getattr(response, "text", "") or "", contract.rpc_id
    )
    if envelope.reject_code is not None or not envelope.parsed or not envelope.bodies:
        return None
    parsed = _resolve_patch("parse_contract_body", parse_contract_body)(contract, envelope.bodies[0], chat_id=cid)
    if parsed.status == "rejected" and isinstance(parsed.value, dict):
        metadata = parsed.value.get("metadata")
        if isinstance(metadata, list) and len(metadata) == 3 and all(isinstance(item, str) and item for item in metadata):
            return _ResearchPlanRejection(tuple(metadata))
    if parsed.status != "success" or not isinstance(parsed.value, dict):
        return None
    from gemini_webapi.types import DeepResearchPlan

    payload = dict(parsed.value["plan"])
    payload["metadata"] = parsed.value["metadata"]
    payload["cid"] = cid
    return DeepResearchPlan(**payload)


async def create_deep_research_plan(client: Any, query: str, chat: Any, model: Any):
    try:
        return await client.create_deep_research_plan(query, chat=chat, model=model)
    except Exception as e:
        cid = research_chat_id(chat=chat)
        last_output = getattr(chat, "last_output", None)
        last_text = getattr(last_output, "text", None)
        if is_research_refusal_reply(last_text):
            raise _ResearchPlanRejectedError(cid=cid, message=str(last_text)) from None
        err_text = str(e)
        if err_text.startswith("Gemini did not return a deep research plan. Preview: "):
            preview = err_text.split("Preview: ", 1)[1].strip()
            if len(preview) >= 2 and preview[0] == preview[-1] and preview[0] in ("'", '"'):
                preview = preview[1:-1]
            if is_research_refusal_reply(preview):
                raise _ResearchPlanRejectedError(cid=cid, message=preview) from None
        if (
            cid
            and _safe_research_failure_reason(e) in {"plan_missing", "no_output", "research_no_output"}
            and not _has_ready_research_document(last_output)
        ):
            try:
                recovered = await _resolve_patch("read_existing_research_plan", read_existing_research_plan)(client, cid)
                if isinstance(recovered, _ResearchPlanRejection):
                    chat.metadata = list(recovered.metadata)
                    chat.cid, chat.rid, chat.rcid = recovered.metadata[:3]
                    raise _ResearchPlanRejectedError(cid=cid) from None
                if recovered is not None:
                    chat.metadata = list(recovered.metadata)
                    chat.cid, chat.rid, chat.rcid = recovered.metadata[:3]
                    return recovered
            except _ResearchPlanRejectedError:
                raise
            except Exception:
                logger.warning("Research plan readback could not be verified")
        if not is_capability_probe_false_negative(e) or not all(
            hasattr(client, attr) for attr in ("_deep_research_preflight", "_collect_research_output")
        ):
            raise

        logger.warning("Deep Research capability probe failed; trying direct research request")
        await client._deep_research_preflight()
        output = await client._collect_research_output(chat, query)
        plan = getattr(output, "deep_research_plan", None)
        if not plan:
            raise
        plan.metadata = list(getattr(chat, "metadata", []) or [])
        plan.cid = getattr(chat, "cid", "") or getattr(plan, "cid", "")
        if not getattr(plan, "confirm_prompt", ""):
            plan.confirm_prompt = "Start research"
        if not getattr(plan, "response_text", ""):
            plan.response_text = getattr(output, "text", "")
        return plan


def start_fresh_research_chat(client: Any, model: Any):
    """Create a chat that is not polluted by gemini_webapi's shared default metadata."""
    chat = client.start_chat(model=model)
    for attr in ("cid", "rid", "rcid"):
        try:
            setattr(chat, attr, "")
        except Exception:
            logger.debug("Could not clear fresh research chat %s", attr)
    return chat


async def start_deep_research_with_recovery(
    client: Any,
    plan: Any,
    chat: Any,
    on_late: Callable[[asyncio.Future[Any]], None] | None = None,
):
    try:
        return await _resolve_patch("await_before_deadline", await_before_deadline)(
            client.start_deep_research(plan, chat=chat),
            timeout=None,
            on_late=on_late,
        )
    except asyncio.TimeoutError:
        logger.warning("Deep Research start response was lost; reading the original chat")
        latest = None
        cid = getattr(chat, "cid", None) or getattr(plan, "cid", None)
        if cid and hasattr(client, "fetch_latest_chat_response"):
            latest = await client.fetch_latest_chat_response(cid)
        return latest or SimpleNamespace(text="", timeout_during_start=True)


def resolve_deep_research_transport_model(requested_model: str, client: Any = None) -> tuple[Any, str]:
    """Preserve the requested family; the client rejects unavailable models."""
    if requested_model in {"", None}:
        requested_model = "flash"
    normalized = str(requested_model).strip().lower()
    resolved = _resolve_patch("resolve_model_name", resolve_model_name)(normalized)

    _helium_family = {
        "gemini-4-helium", "gemini-helium", "gemini-氦", "gemini-4-hydrogen", "gemini-hydrogen"
    }
    _flash_family = {"gemini-3-flash", "gemini-flash", *_helium_family}
    families = {
        "flash": ("gemini-3-flash", _flash_family),
        "fast": ("gemini-3-flash", _flash_family),
        "thinking": ("gemini-3-flash", _flash_family),
        "gemini-3-flash-thinking": ("gemini-3-flash", {"gemini-3-flash", "gemini-flash"}),
        "gemini-flash": ("gemini-3-flash", {"gemini-3-flash", "gemini-flash"}),
        "gemini-3-flash": ("gemini-3-flash", {"gemini-3-flash", "gemini-flash"}),
        "helium": ("helium", _helium_family),
        "4 helium": ("helium", _helium_family),
        "gemini-helium": ("helium", _helium_family),
        "gemini-4-helium": ("helium", _helium_family),
        "氦": ("helium", _helium_family),
        "gemini-氦": ("helium", _helium_family),
        "hydrogen": ("helium", _helium_family),
        "4 hydrogen": ("helium", _helium_family),
        "gemini-hydrogen": ("helium", _helium_family),
        "gemini-4-hydrogen": ("helium", _helium_family),
        "pro": ("gemini-3-pro", {"gemini-3-pro", "gemini-pro"}),
        "gemini-pro": ("gemini-3-pro", {"gemini-3-pro", "gemini-pro"}),
        "gemini-3-pro": ("gemini-3-pro", {"gemini-3-pro", "gemini-pro"}),
        "neon": ("neon", {"gemini-neon", "gemini-4-neon"}),
        "4 neon": ("neon", {"gemini-neon", "gemini-4-neon"}),
        "gemini-neon": ("neon", {"gemini-neon", "gemini-4-neon"}),
        "gemini-4-neon": ("neon", {"gemini-neon", "gemini-4-neon"}),
        "carbon": ("carbon", {"gemini-carbon", "gemini-4-carbon"}),
        "4 carbon": ("carbon", {"gemini-carbon", "gemini-4-carbon"}),
        "gemini-carbon": ("carbon", {"gemini-carbon", "gemini-4-carbon"}),
        "gemini-4-carbon": ("carbon", {"gemini-carbon", "gemini-4-carbon"}),
        "argon": ("gemini-argon", {"gemini-argon", "gemini-4-argon"}),
        "4 argon": ("gemini-argon", {"gemini-argon", "gemini-4-argon"}),
        "gemini-argon": ("gemini-argon", {"gemini-argon", "gemini-4-argon"}),
        "gemini-4-argon": ("gemini-argon", {"gemini-argon", "gemini-4-argon"}),
        "auto": ("auto", {"auto", "gemini-auto", "gemini-自动", "自动"}),
        "gemini-auto": ("auto", {"auto", "gemini-auto", "gemini-自动", "自动"}),
        "gemini-自动": ("auto", {"auto", "gemini-auto", "gemini-自动", "自动"}),
        "自动": ("auto", {"auto", "gemini-auto", "gemini-自动", "自动"}),
        "flash-lite": ("flash-lite", {"gemini-flash-lite", "gemini-3-flash-lite"}),
        "lite": ("flash-lite", {"gemini-flash-lite", "gemini-3-flash-lite"}),
        "gemini-flash-lite": ("flash-lite", {"gemini-flash-lite", "gemini-3-flash-lite"}),
        "gemini-3-flash-lite": ("flash-lite", {"gemini-flash-lite", "gemini-3-flash-lite"}),
    }
    family = families.get(normalized)
    registry = getattr(client, "_model_registry", None)
    resolver = getattr(client, "_resolve_model_by_name", None)
    if family and isinstance(registry, dict) and callable(resolver):
        try:
            selected = resolver(family[0])
        except ValueError:
            selected = None
        if selected is not None and any(selected is item for item in registry.values()):
            name = getattr(selected, "model_name", "")
            if isinstance(name, str) and name.lower() in family[1]:
                return selected, f"discovered model {name}"

    return resolved, resolved


def format_research_query(query: str, requested_model: str, model_note: str) -> str:
    return (
        f"{query}\n\n"
        "Deep Research request metadata:\n"
        f"- Requested MCP model alias: {requested_model}\n"
        f"- Transport model selection: {model_note}\n"
        "The client enforces this model selection; report capability limits "
        "rather than claiming that this text selected a different model."
    )
