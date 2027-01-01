"""
Static manifest data extracted from manage.py to keep the tools module focused on logic.

These structures are pure data literals (no function/constant references) and are safe
to import anywhere. They describe the observed Gemini Web Pro UI surface, the read-only
RPC probes, and the agent-facing tool manifest with safety/privacy metadata.
"""

from typing import Any

from .manifest_capabilities import (
    RPC_WEB_FEATURE_PROBES as RPC_WEB_FEATURE_PROBES,
    WEB_FEATURE_PROBES as WEB_FEATURE_PROBES,
    WEB_UI_CAPABILITIES as WEB_UI_CAPABILITIES,
)
from .manifest_tools_account import ACCOUNT_AND_SURFACE_TOOL_MANIFEST
from .manifest_tools_core import CORE_TOOL_MANIFEST

TOOL_MANIFEST: list[dict[str, Any]] = [
    *CORE_TOOL_MANIFEST,
    *ACCOUNT_AND_SURFACE_TOOL_MANIFEST,
]
