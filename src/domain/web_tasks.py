"""Thin compatibility alias for `gemini_web_core.domain.web_tasks`."""

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from gemini_web_core.domain.web_tasks import *  # noqa: F403
else:
    import sys as _sys

    import gemini_web_core.domain.web_tasks as _impl

    _sys.modules[__name__] = _impl
