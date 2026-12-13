"""Thin compatibility alias for `gemini_web_core.services.history`."""

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from gemini_web_core.services.history import *  # noqa: F403
    from gemini_web_core.services.history import (
        _format_chat_export_markdown as _format_chat_export_markdown,
    )
else:
    import sys as _sys

    import gemini_web_core.services.history as _impl

    _sys.modules[__name__] = _impl
