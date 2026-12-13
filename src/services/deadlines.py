"""Thin compatibility alias for `gemini_web_core.services.deadlines`."""

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from gemini_web_core.services.deadlines import *  # noqa: F403
else:
    import sys as _sys

    import gemini_web_core.services.deadlines as _impl

    _sys.modules[__name__] = _impl
