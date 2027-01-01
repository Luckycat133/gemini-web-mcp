"""Internal maintenance handlers (cookie, doctor, cleanup) for skill_server."""

from typing import Literal

from .adapters.mcp_sdk import TextContent
from .skill_server_helpers import _error_text, _s


# cookie 工具下沉到服务器后台自动化，不在技能服务器暴露
async def cookie(
    action: Literal["status", "get", "profiles"],
    browser: Literal["chrome", "firefox", "edge"] = "chrome",
    profile: str = "",
) -> list[TextContent]:
    """Manage authentication cookies."""
    try:
        if action == "status":
            status = _s().get_cookie_status()
            return [
                TextContent(
                    type="text",
                    text=f"Cookie: {'OK' if status.get('has_cookie') else 'Missing'}",
                )
            ]

        elif action == "profiles":
            profiles = _s().list_browser_cookie_profiles(browser, validate=True)
            lines = []
            for item in profiles:
                if item.get("error"):
                    error_code = f" [{item['error_code']}]" if item.get("error_code") else ""
                    lines.append(f"error: {item['error']}{error_code}")
                    continue
                available = "yes" if item.get("account_available") is True else "no"
                selected = "yes" if item.get("chrome_selected_profile") else "no"
                lines.append(
                    f"{item.get('profile', 'unknown')}: "
                    f"psid={'yes' if item.get('has_psid') else 'no'}, "
                    f"chrome_selected={selected}, "
                    f"account_available={available}, "
                    f"scheduled_registry_count={item.get('scheduled_registry_count', 'unvalidated')}"
                )
            return [TextContent(type="text", text="\n".join(lines) or "No profiles")]

        elif action == "get":
            success = _s().get_cookie_from_browser(browser, profile=profile)
            suffix = f" {profile}" if profile else ""
            return [
                TextContent(
                    type="text",
                    text=f"Cookie{suffix}: {'Loaded' if success else 'Failed'}",
                )
            ]

        return [TextContent(type="text", text="Invalid action")]

    except Exception as e:
        return _error_text(e, "Cookie")


# doctor 工具下沉到服务器后台自动化，不在技能服务器暴露
async def doctor(
    browser: Literal["chrome", "firefox", "edge"] = "chrome",
    validate_browser: bool = False,
) -> list[TextContent]:
    """Run local preflight diagnostics without exposing cookie values."""
    try:
        payload = _s()._doctor_payload(browser=browser, validate_browser=validate_browser)
        return [TextContent(type="text", text=_s()._format_doctor_markdown(payload))]
    except Exception as e:
        return _error_text(e, "Doctor")


# cleanup 工具下沉到服务器后台自动化，不在技能服务器暴露
async def cleanup(
    markers: str = "codex-,Cleanup Verification Marker",
    target: Literal["all", "chats", "scheduled"] = "all",
    dry_run: bool = True,
    max_chats: int = 25,
    scan_turns: bool = False,
) -> list[TextContent]:
    """Find or delete test artifacts by explicit marker. Defaults to dry-run."""
    try:
        client = _s().get_gemini_client()
        await _s().initialize_client()
        payload = await _s()._cleanup_test_artifacts_payload(
            client,
            markers=markers,
            target=target,
            dry_run=dry_run,
            max_chats=max_chats,
            scan_turns=scan_turns,
        )
        return [TextContent(type="text", text=_s()._format_cleanup_markdown(payload))]
    except Exception as e:
        return _error_text(e, "Cleanup")
