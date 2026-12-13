"""Thin compatibility alias for `gemini_web_core.cookie_manager`."""

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from gemini_web_core.cookie_manager import *  # noqa: F403
    from gemini_web_core.cookie_manager import (
        _bounded_macos_keychain_reader as _bounded_macos_keychain_reader,
    )
else:
    import sys as _sys

    import gemini_web_core.cookie_manager as _impl

    _sys.modules[__name__] = _impl
