"""Thin compatibility alias for `gemini_web_core.infrastructure.rpc_parsers`."""

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from gemini_web_core.infrastructure.rpc_parsers import *  # noqa: F403
    from gemini_web_core.infrastructure.rpc_parsers import _extract_parts as _extract_parts
else:
    import sys as _sys

    import gemini_web_core.infrastructure.rpc_parsers as _impl

    _sys.modules[__name__] = _impl
