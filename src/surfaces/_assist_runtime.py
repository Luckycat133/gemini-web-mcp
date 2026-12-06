"""Focused ``gemini_assist_mcp`` surface for task-first Gemini assistance.

This is the dedicated assistance server from the focused-product topology.
It exposes a small, deterministic catalog and delegates every request to the
shared ChatService/SearchService/UnderstandService/ResearchService instead of
keeping a second copy of request construction, parsing, or persistence.
"""

import logging
import re
from pathlib import Path
from typing import Annotated, Any, Literal, Optional
from urllib.parse import urlsplit

from pydantic import Field

from .. import __version__
from ..adapters import (
    Context,
    MCPServer,
    TextContent,
    append_artifact_block,
    attach_domain_result,
    domain_error_boundary,
    domain_failure_text,
    domain_text,
    make_progress_callback,
    report_tool_progress,
)
from ..client_wrapper import (
    cleanup_due_remote_chats,
    create_session,
    finalize_remote_chat_cleanup_from_response,
    finalize_remote_chat_cleanup,
    get_gemini_client,
    init_startup_infrastructure,
    initialize_client,
    lookup_session,
    schedule_remote_chat_cleanup,
    schedule_remote_chat_cleanup_from_response,
    send_session_message,
    send_session_message_stream,
    server_lifespan,
)
from ..constants import normalize_model_alias, resolve_model_name
from ..domain import DomainErrorCode, DomainResult, LongOperationData, OperationState, result_from_exception
from ..services.search import response_evidence
from ..services import (
    DEFAULT_MAX_RESULTS,
    MAX_UNDERSTAND_INPUTS,
    ChatOperationData,
    ChatRequest,
    ChatService,
    ChatServiceDependencies,
    GroundingState,
    ResearchRequest,
    ResearchService,
    ResearchServiceDependencies,
    SearchOperationData,
    SearchRequest,
    SearchService,
    SessionMessageRequest,
    StartSessionRequest,
    UnderstandImageRequest,
    UnderstandInput,
    UnderstandInputKind,
    UnderstandOperationData,
    UnderstandRequest,
    UnderstandService,
    observed_backend_from_response,
)
from ..tools.annotations import DESTRUCTIVE_REMOTE, MUTATES_REMOTE
from ..tools.utils import parse_response

logger = logging.getLogger(__name__)

SERVER_NAME = "gemini_assist_mcp"

mcp = MCPServer(
    lifespan=server_lifespan,
    name=SERVER_NAME,
    version=__version__,
    instructions=f"""
# gemini-assist (v{__version__})

Focused assistance surface: extend an agent with Gemini second opinions,
critique, code/design review, grounded web search, visual or mixed-input
understanding, and asynchronous Deep Research starts. It deliberately exposes
no history, Cookie, Scheduled, Gem, Prompt, or cleanup tools.

## Tools
- **gemini_ask**: ask naturally, including requests to use an available app such as Google Maps
- **gemini_search**: grounded web search with observed source evidence;
  grounding_state is grounded only when source URLs were observed
- **gemini_understand_image**: understand one image from a local path or
  image URI, with the input image keeping a stable artifact identity
- **gemini_understand**: typed mixed-input understanding over text, image
  path/URI, file path/URI, and URL inputs (max 16); each input keeps its id
  and a per-input outcome (accepted, analyzed, skipped, or failed), where
  analyzed means the completed analysis acknowledged that input
- **gemini_research**: start one Deep Research run asynchronously and return
  an opaque operation handle with the upstream operation/chat IDs preserved;
  unfinished work gets a finite cleanup grace period; report retrieval cleans
  the chat unless the caller explicitly selected retain_chat=true

## Models
- flash (default), argon for writing or especially difficult reasoning, pro when explicitly needed
- All models support image understanding and reasoning; start search and multimodal work with Flash
- flash-lite is runtime-gated to fresh, same-account basic Flash quota exhaustion; it has no selectable thinking level
- thinking_level: low, medium or high (standard/extended remain low/high aliases)
""",
)


def _assist_mod():
    from . import assist as _mod
    return _mod


def _build_chat_service() -> ChatService:
    """Bind the shared chat service to the shared client/session seams."""
    return ChatService(
        ChatServiceDependencies(
            client_provider=lambda: _assist_mod().get_gemini_client(),
            client_initializer=lambda: _assist_mod().initialize_client(),
            cleanup_due_remote_chats=lambda client: _assist_mod().cleanup_due_remote_chats(client),
            create_session=lambda *args, **kwargs: create_session(*args, **kwargs),
            lookup_session=lambda session_id: lookup_session(session_id),
            send_session_message=lambda *args, **kwargs: send_session_message(*args, **kwargs),
            send_session_message_stream=lambda *args, **kwargs: send_session_message_stream(*args, **kwargs),
            schedule_response_cleanup=lambda *args, **kwargs: _assist_mod().schedule_remote_chat_cleanup_from_response(
                *args,
                **kwargs,
            ),
            schedule_chat_cleanup=lambda *args, **kwargs: _assist_mod().schedule_remote_chat_cleanup(*args, **kwargs),
            normalize_model=lambda model: normalize_model_alias(model),
            resolve_model=lambda model: resolve_model_name(model),
            finalize_response_cleanup=lambda response, *, retain_chat, delete_after_seconds, source, expected_account: (
                _assist_mod().finalize_remote_chat_cleanup_from_response(
                    response, retain_chat=retain_chat, delete_after_seconds=delete_after_seconds,
                    source=source, client=_assist_mod().get_gemini_client(), expected_account=expected_account,
                )
            ),
        )
    )


_chat_service = _build_chat_service()
_search_service = SearchService(_chat_service)
_understand_service = UnderstandService(_chat_service)


def _build_research_service() -> ResearchService:
    """Bind the shared research service to the shared client/session seams."""
    return ResearchService(
        ResearchServiceDependencies(
            client_provider=lambda: _assist_mod().get_gemini_client(),
            client_initializer=lambda: _assist_mod().initialize_client(),
            cleanup_due_remote_chats=lambda client: _assist_mod().cleanup_due_remote_chats(client),
            schedule_chat_cleanup=lambda *args, **kwargs: _assist_mod().schedule_remote_chat_cleanup(*args, **kwargs),
            resolve_model=lambda model: resolve_model_name(model),
            finalize_chat_cleanup=lambda *args, **kwargs: _assist_mod().finalize_remote_chat_cleanup(*args, **kwargs),
        )
    )


_research_service = _build_research_service()


_invalid_argument = DomainResult[None].input_rejected



_TRAILING_FOLLOW_UPS = re.compile(r'(?:\s*<FollowUp label="[^"]*" query="[^"]*"\s*/>)+\s*$')

_IMAGE_EXTS = frozenset({".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp", ".heic", ".avif", ".svg"})

__all__ = ['SERVER_NAME', '_IMAGE_EXTS', '_TRAILING_FOLLOW_UPS', '_build_chat_service', '_build_research_service', '_chat_service', '_invalid_argument', '_research_service', '_search_service', '_understand_service', 'logger', 'mcp']
