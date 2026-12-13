"""Thin compatibility alias for `gemini_web_gateway.http_api`."""

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from gemini_web_gateway.http_api import *  # noqa: F403
else:
    import sys as _sys

    import gemini_web_gateway.http_api as _impl

    _sys.modules[__name__] = _impl
