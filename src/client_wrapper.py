"""Thin compatibility alias for `gemini_web_core.client_wrapper` with MCP lifespan hooks."""

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from gemini_web_core.client_wrapper import *  # noqa: F403
    from gemini_web_core.client_wrapper import (
        _cleanup_manager as _cleanup_manager,
        _client_manager as _client_manager,
        _drain_due_cleanup as _drain_due_cleanup,
    )
else:
    import sys as _sys

    import gemini_web_core.client_wrapper as _impl

    async def _mcp_maintenance_hook() -> None:
        from src.infrastructure.operation_store import OperationStore
        from src.services.background import maintain_background_operations, repair_operation_cleanup

        await maintain_background_operations()
        repair_operation_cleanup(
            OperationStore(),
            _impl._cleanup_manager.get_cleanup_observation,
            _impl.schedule_remote_chat_cleanup,
        )

    async def _mcp_shutdown_hook() -> None:
        from src.services.task_browser_sessions import close_task_browser_sessions

        await close_task_browser_sessions()

    _impl.register_maintenance_hook(_mcp_maintenance_hook)
    _impl.register_shutdown_hook(_mcp_shutdown_hook)
    _sys.modules[__name__] = _impl
