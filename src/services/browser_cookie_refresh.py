"""Thin compatibility alias for `gemini_web_core.services.browser_cookie_refresh`."""

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from gemini_web_core.services.browser_cookie_refresh import *  # noqa: F403
else:
    import sys as _sys

    import gemini_web_core.services.browser_cookie_refresh as _impl

    _sys.modules[__name__] = _impl
