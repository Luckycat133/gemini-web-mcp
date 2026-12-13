"""Thin compatibility alias for `gemini_web_core.infrastructure.task_approval_browser`."""

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from gemini_web_core.infrastructure.task_approval_browser import *  # noqa: F403
    from gemini_web_core.infrastructure.task_approval_browser import (
        _DevToolsPipe as _DevToolsPipe,
        _chrome_executable as _chrome_executable,
        _cookie_parameters as _cookie_parameters,
        _open_browser as _open_browser,
        _ready_context as _ready_context,
    )
else:
    import sys as _sys

    import gemini_web_core.infrastructure.task_approval_browser as _impl

    _sys.modules[__name__] = _impl
