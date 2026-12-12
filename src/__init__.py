"""Gemini Web MCP package metadata and dependency compatibility boundary."""

from importlib.metadata import PackageNotFoundError, version

DISTRIBUTION_NAME = "gemini-mcp-server"


def _install_gemini_webapi_compatibility_aliases() -> None:
    """Normalize supported ``gemini-webapi`` private enum renames.

    ``gemini-webapi`` 2.1 renamed ``GRPC.READ_CHAT`` to
    ``GRPC.LIST_CONVERSATION_TURNS`` without changing the observed RPC.  Some
    compatibility recovery paths still consume the older attribute name.  Keep
    the alias at the dependency boundary so those paths support both tested
    upstream minor lines without copying a private RPC id into each caller.
    """

    try:
        from gemini_webapi.constants import GRPC
    except ImportError:
        return

    read_chat = getattr(GRPC, "READ_CHAT", None)
    list_turns = getattr(GRPC, "LIST_CONVERSATION_TURNS", None)
    if read_chat is None and list_turns is not None:
        setattr(GRPC, "READ_CHAT", list_turns)
    elif list_turns is None and read_chat is not None:
        setattr(GRPC, "LIST_CONVERSATION_TURNS", read_chat)


def _register_core_lifespan_hooks() -> None:
    """Register MCP-specific background maintenance and browser shutdown hooks on gemini_web_core."""
    try:
        from gemini_web_core import client_wrapper
    except ImportError:
        return

    async def _mcp_maintenance_hook() -> None:
        from gemini_web_core.infrastructure import operation_store
        from .services import background

        await background.maintain_background_operations()
        background.repair_operation_cleanup(
            operation_store.OperationStore(),
            client_wrapper._cleanup_manager.get_cleanup_observation,
            client_wrapper.schedule_remote_chat_cleanup,
        )

    async def _mcp_shutdown_hook() -> None:
        from .services import task_browser_sessions

        await task_browser_sessions.close_task_browser_sessions()

    client_wrapper.register_maintenance_hook(_mcp_maintenance_hook)
    client_wrapper.register_shutdown_hook(_mcp_shutdown_hook)


_install_gemini_webapi_compatibility_aliases()
_register_core_lifespan_hooks()

try:
    __version__ = version(DISTRIBUTION_NAME)
except PackageNotFoundError:
    # A source tree can be imported before installation.  Do not duplicate the
    # release version here; installed distributions always use package metadata.
    __version__ = "0+unknown"


__all__ = ["DISTRIBUTION_NAME", "__version__"]
