"""Thin compatibility alias for `gemini_web_core.infrastructure.task_confirmation`."""

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from gemini_web_core.infrastructure.task_confirmation import *  # noqa: F403
else:
    import sys as _sys

    import gemini_web_core.infrastructure.task_confirmation as _impl

    _sys.modules[__name__] = _impl
