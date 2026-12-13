"""Thin compatibility alias for `gemini_web_core.services.lifecycle`."""

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from gemini_web_core.services.lifecycle import *  # noqa: F403
else:
    import sys as _sys

    import gemini_web_core.services.lifecycle as _impl

    _sys.modules[__name__] = _impl
