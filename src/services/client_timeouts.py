"""Thin compatibility alias for `gemini_web_core.services.client_timeouts`."""

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from gemini_web_core.services.client_timeouts import *  # noqa: F403
else:
    import sys as _sys

    import gemini_web_core.services.client_timeouts as _impl

    _sys.modules[__name__] = _impl
