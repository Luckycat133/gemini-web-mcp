"""Thin compatibility alias for `gemini_web_core.client_manager`."""

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from gemini_web_core.client_manager import *  # noqa: F403
    from gemini_web_core.client_manager import (
        _configured_browser_profile as _configured_browser_profile,
        _load_verified_browser_session_cache as _load_verified_browser_session_cache,
        _save_verified_browser_session_cache as _save_verified_browser_session_cache,
        _verified_browser_session_cache_path as _verified_browser_session_cache_path,
    )
else:
    import sys as _sys

    import gemini_web_core.client_manager as _impl

    _sys.modules[__name__] = _impl
