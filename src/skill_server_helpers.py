"""Helper utilities, prompt management, and chat service builder for skill_server."""

import json
import logging
import os
import tempfile
import threading
from contextvars import ContextVar
from pathlib import Path
from typing import Any, Optional, cast

from .adapters.mcp_sdk import TextContent
from .domain import CleanupObservation, ConversationLifecycleMetadata, DomainErrorCode, DomainResult, SessionLifecycleState
from .resources import default_prompts_resource
from .services import ChatService, ChatServiceDependencies


_active_skill_server: ContextVar[Any] = ContextVar('_active_skill_server', default=None)

def _s():
    bound = _active_skill_server.get()
    if bound is not None:
        return bound
    from . import skill_server as _skill_server
    return _skill_server


logging.basicConfig(
    level=logging.WARNING,
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s"
)
logger = logging.getLogger(__name__)

CONFIG_DIR = Path(os.environ.get("GEMINI_CONFIG_DIR", ".gemini"))
PROMPTS_FILE = CONFIG_DIR / "prompts.json"
DEFAULT_PROMPTS_FILE = default_prompts_resource()

MODEL_ALIASES = {
    "l": "flash-lite",
    "f": "flash",
    "t": "thinking",
    "p": "pro",
    "lite": "flash-lite",
    "pro": "pro",
}

MEDIA_TYPES = {"img": "image", "picture": "image", "photo": "image"}

SKILL_MODE = os.environ.get("GEMINI_SKILL_MODE", "default")
DEFAULT_SKILL_TOOLS = {"chat", "create", "edit", "session"}
ON_DEMAND_SKILL_TOOLS = {"history", "account", "scheduled", "prompts"}

_prompt_manager: Optional[Any] = None
_prompt_manager_lock = threading.Lock()
_chat_service: Optional[ChatService] = None


def _tool_if(tool_name: str, annotations=None):
    """条件性注册标记：由 skill_server.py 在模块初始化/重载时通过 register_skill_tools 绑定到当前 mcp 实例。"""
    def decorator(func):
        return func
    return decorator


def _normalize_model(model: str) -> str:
    """Normalize model alias to standard name."""
    aliases = _s().MODEL_ALIASES
    return str(aliases.get(model.lower(), model))


def _normalize_media_type(media_type: str) -> str:
    """Normalize media type alias."""
    media_types = _s().MEDIA_TYPES
    return str(media_types.get(media_type.lower(), media_type))


def _ensure_config_dir() -> None:
    """Ensure config directory exists."""
    _s().CONFIG_DIR.mkdir(exist_ok=True)


def _init_default_prompts() -> None:
    """Initialize with default prompts if none exist."""
    _s()._ensure_config_dir()
    if not _s().PROMPTS_FILE.exists() and _s().DEFAULT_PROMPTS_FILE.is_file():
        _s().PROMPTS_FILE.write_text(_s().DEFAULT_PROMPTS_FILE.read_text(encoding="utf-8"), encoding="utf-8")
        logger.info("Initialized default prompts")


class PromptManager:
    """Simple prompt storage manager."""

    _default_owner: Any = None

    def __init__(self, file_path: Path, *, owner_mod: Any = None):
        self.file_path = file_path
        self._owner = owner_mod if owner_mod is not None else self._default_owner
        self._write_lock = threading.Lock()
        self._data: dict[str, dict] = {}
        self._load()

    def _load(self) -> None:
        """Load prompts from file."""
        try:
            with self.file_path.open(encoding="utf-8") as f:
                data = json.load(f)
            if not isinstance(data, dict) or not isinstance(data.get("prompts"), dict):
                raise ValueError("Invalid prompt catalog structure")
        except FileNotFoundError:
            return
        except (OSError, ValueError) as e:
            # Do not cache an empty manager: a later create would replace the original.
            raise ValueError("Cannot read the prompt catalog; restore or repair it and retry.") from e
        self._data = data["prompts"]

    @staticmethod
    def _normalize_name(name: str) -> str:
        return str(name or "").casefold()

    def _entry_folded_name(self, entry: dict[str, Any]) -> str:
        return self._normalize_name(entry.get("name", ""))

    def _save(self, data: dict[str, dict]) -> None:
        """Publish a complete catalog before making the mutation visible in memory."""
        owner = self._owner if self._owner is not None else _s()
        owner._ensure_config_dir()
        # Preserve a user-selected catalog path without following a symlink on the file or any ancestor.
        raw_target = Path(self.file_path)
        for ancestor in reversed((raw_target, *raw_target.parents)):
            if ancestor != raw_target and os.path.islink(ancestor):
                raise ValueError(f"Refusing to write through symlink prompt catalog directory: {ancestor}")
        parent = raw_target.parent
        target = parent / raw_target.name
        try:
            st = os.lstat(target)
            if os.path.islink(target):
                raise ValueError(f"Refusing to write through symlink prompt catalog: {target}")
            mode = st.st_mode & 0o777
        except FileNotFoundError:
            mode = None
        temp_path = None
        fd = None
        try:
            fd, temp_name = tempfile.mkstemp(
                dir=parent,
                prefix=f".{target.name}.",
                suffix=".tmp",
            )
            temp_path = Path(temp_name)
            os.fchmod(fd, mode if mode is not None else 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                fd = None
                json.dump({"version": "1.0", "prompts": data}, f, ensure_ascii=False, indent=2)
                f.flush()
                os.fsync(f.fileno())
            os.replace(temp_path, target)
            temp_path = None
            dir_flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
            try:
                dir_fd = os.open(parent, dir_flags)
            except OSError:
                dir_fd = None
            if dir_fd is not None:
                try:
                    os.fsync(dir_fd)
                finally:
                    os.close(dir_fd)
        finally:
            if fd is not None:
                os.close(fd)
            if temp_path is not None:
                temp_path.unlink(missing_ok=True)
        self._data = data

    def list_all(self) -> list[dict]:
        """List all prompts."""
        return sorted(self._data.values(), key=self._entry_folded_name)

    def get_by_name(self, name: str) -> Optional[dict]:
        """Get prompt by name."""
        folded = self._normalize_name(name)
        for p in self._data.values():
            if self._entry_folded_name(p) == folded:
                return p
        return None

    def _mutation_key(self, name_key: str) -> Optional[str]:
        """Resolve a single actual storage key; never guess between imported records."""
        folded = self._normalize_name(name_key)
        keys = (key for key, entry in self._data.items()
                if self._entry_folded_name(entry) == folded)
        first = next(keys, None)
        if next(keys, None) is not None:
            raise ValueError("Ambiguous prompt name; use a catalog with distinct names before changing it.")
        return first

    def create(self, name: str, content: str, category: str = "general") -> str:
        """Create new prompt."""
        name_key = self._normalize_name(name)
        with self._write_lock:
            data = self._data.copy()
            # Display names are case-insensitive, but spaces and underscores are distinct.
            # Reuse an imported prompt's actual key, not a slug guessed from its name.
            prompt_id = self._mutation_key(name_key)
            if prompt_id is None:
                base = name_key.replace(" ", "_")
                prompt_id = base
                suffix = 2
                while prompt_id in data:
                    prompt_id = f"{base}_{suffix}"
                    suffix += 1
            data[prompt_id] = {
                **data.get(prompt_id, {}),
                "id": prompt_id,
                "name": name,
                "content": content,
                "category": category,
            }
            self._save(data)
        return prompt_id

    def delete(self, name: str) -> bool:
        """Delete prompt by name."""
        with self._write_lock:
            key = self._mutation_key(self._normalize_name(name))
            if key is not None:
                data = self._data.copy()
                del data[key]
                self._save(data)
                return True
        return False


def get_prompts() -> PromptManager:
    """Get singleton prompt manager."""
    s = _s()
    resolved_path = Path(s.PROMPTS_FILE).resolve()
    with _prompt_manager_lock:
        current = getattr(s, "_prompt_manager", None)
        if current is None or Path(current.file_path).resolve() != resolved_path:
            s._prompt_manager = PromptManager(s.PROMPTS_FILE, owner_mod=s)
        return cast(PromptManager, s._prompt_manager)


def _truncate_text(text: Any, max_chars: int = 2000) -> str:
    value = str(text or "")
    if len(value) <= max_chars:
        return value
    return value[:max_chars].rstrip() + "\n...[truncated]"


def _error_text(e: Exception, tool_name: str) -> list[TextContent]:
    """统一的工具错误返回：记录日志并返回给 agent 简短错误文本。"""
    err_type = type(e).__name__
    logger.error("%s error (%s): %s", tool_name, err_type, e)
    return [TextContent(type="text", text=f"Error [{err_type}]: {e}")]


def _invalid_argument_result(message: str) -> DomainResult[None]:
    return DomainResult.failure(
        DomainErrorCode.INVALID_ARGUMENT,
        message,
        suggested_action="Correct the arguments and retry.",
        verification_status="input_rejected",
    )


def _session_not_found_result() -> DomainResult[None]:
    return DomainResult.failure(
        DomainErrorCode.SESSION_NOT_FOUND,
        "The requested session does not exist.",
        suggested_action="Create a session and use the returned ID.",
        verification_status="local_state_absent",
        details={
            "lifecycle": ConversationLifecycleMetadata(
                session_state=SessionLifecycleState.ABSENT,
            )
        },
    )


def _schedule_skill_response_cleanup(response: Any, source: str, session: Any = None) -> None:
    """Mirror the primary MCP server's default remote-chat cleanup behavior."""
    cid = _s().schedule_remote_chat_cleanup_from_response(response, source=source)
    if not cid and session is not None:
        _s().schedule_remote_chat_cleanup(getattr(session, "cid", None), source=source)


def _schedule_compact_response_cleanup(
    response: Any,
    *,
    retain_chat: bool,
    delete_after_seconds: int | None,
    source: str,
) -> str | None:
    """Apply the same retention policy as the primary adapter."""
    result = _s().schedule_remote_chat_cleanup_from_response(
        response,
        retain_chat=retain_chat,
        delete_after_seconds=delete_after_seconds,
        source=source,
    )
    return cast(str | None, result)


def _schedule_compact_chat_cleanup(
    chat_id: str | None,
    *,
    retain_chat: bool,
    delete_after_seconds: int | None,
    source: str,
    reschedule_pending: bool = False,
    _owner_account: str | None = None,
) -> CleanupObservation | None:
    """Apply the same retention policy as the primary adapter."""
    result = _s().schedule_remote_chat_cleanup(
        chat_id,
        retain_chat=retain_chat,
        delete_after_seconds=delete_after_seconds,
        source=source,
        reschedule_pending=reschedule_pending,
        _owner_account=_owner_account,
    )
    return cast(CleanupObservation | None, result)


def _build_chat_service(owner_mod: Any = None) -> ChatService:
    """Bind compact presentation behavior to the shared chat service."""
    def _owner() -> Any:
        return owner_mod if owner_mod is not None else _s()

    def _cleanup_resp(
        response: Any,
        *,
        retain_chat: bool,
        delete_after_seconds: int | None,
        source: str,
    ) -> str | None:
        token = _active_skill_server.set(_owner())
        try:
            return _schedule_compact_response_cleanup(
                response,
                retain_chat=retain_chat,
                delete_after_seconds=delete_after_seconds,
                source=source,
            )
        finally:
            _active_skill_server.reset(token)

    def _cleanup_chat(
        chat_id: str | None,
        *,
        retain_chat: bool,
        delete_after_seconds: int | None,
        source: str,
        reschedule_pending: bool = False,
        _owner_account: str | None = None,
    ) -> CleanupObservation | None:
        token = _active_skill_server.set(_owner())
        try:
            return _schedule_compact_chat_cleanup(
                chat_id,
                retain_chat=retain_chat,
                delete_after_seconds=delete_after_seconds,
                source=source,
                reschedule_pending=reschedule_pending,
                _owner_account=_owner_account,
            )
        finally:
            _active_skill_server.reset(token)

    return ChatService(
        ChatServiceDependencies(
            client_provider=lambda: _owner().get_gemini_client(),
            client_initializer=lambda: _owner().initialize_client(),
            cleanup_due_remote_chats=lambda client: _owner().cleanup_due_remote_chats(client),
            create_session=lambda *args, **kwargs: _owner().create_session(*args, **kwargs),
            lookup_session=lambda session_id: _owner().lookup_session(session_id),
            send_session_message=lambda *args, **kwargs: _owner().send_session_message(
                *args,
                **kwargs,
            ),
            send_session_message_stream=lambda *args, **kwargs: _owner().send_session_message_stream(
                *args,
                **kwargs,
            ),
            schedule_response_cleanup=_cleanup_resp,
            schedule_chat_cleanup=_cleanup_chat,
            finalize_response_cleanup=lambda *args, **kwargs: _owner().finalize_remote_chat_cleanup_from_response(
                *args, **kwargs
            ),
            normalize_model=lambda model: str(_owner().MODEL_ALIASES.get(model.lower(), model)),
            resolve_model=lambda model: _owner().resolve_model_name(model),
        )
    )


_chat_service = _build_chat_service()

