"""Safe local preflight diagnostics independent of management tools."""

from __future__ import annotations

import json
import os
import shutil
import sys
from collections.abc import Collection
from typing import Any, Callable, Literal

from gemini_web_core.client_wrapper import get_cookie_status, list_browser_cookie_profiles
from .manifest import _current_enabled_manifest_groups, tool_manifest_payload
from ..surfaces.profiles import ToolProfile, entrypoint_profile
from .browser_profiles import normalize_browser_profiles, profile_candidates, recommendation_issue, selection_label


DoctorStatus = Literal["ok", "warn", "error", "skip"]


def doctor_check(name: str, status: DoctorStatus, message: str, **details: Any) -> dict[str, Any]:
    return {
        "name": name,
        "status": status,
        "message": message,
        "details": {key: value for key, value in details.items() if value is not None},
    }


def doctor_overall_status(checks: list[dict[str, Any]]) -> DoctorStatus:
    statuses = {check["status"] for check in checks}
    if "error" in statuses:
        return "error"
    if "warn" in statuses:
        return "warn"
    if "skip" in statuses and statuses == {"skip"}:
        return "skip"
    return "ok"


CookieStatusProvider = Callable[[], dict[str, Any]]
ProfileProvider = Callable[..., list[dict[str, Any]]]


def _static_checks(
    profile: ToolProfile | None = None, observed_names: Collection[str] | None = None,
) -> list[dict[str, Any]]:
    selected = profile if profile is not None else entrypoint_profile(os.environ.get("GEMINI_TOOLS"))
    current_tool_groups, enabled_groups = _current_enabled_manifest_groups(selected, observed_names=observed_names)
    manifest = tool_manifest_payload("all", profile=selected, observed_names=observed_names)
    python_check = doctor_check(
        "python_runtime",
        "ok",
        f"Python {sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}",
        executable=sys.executable,
    )
    observed = manifest["availability_source"] == "registered"
    issues = []
    if manifest["unknown_tool_groups"] or (selected.surface == "legacy" and not selected.configured_groups):
        issues.append("unknown or empty legacy group selection was not expanded")
    if manifest["configured_selection_matches_registration"] is False:
        issues.append("actual registration differs from the configured selection")
    evidence = "registered" if observed else "configured (not a running-server observation)"
    message = (f"{manifest['current_enabled_count']} of {manifest['total_count']} manifest tools are enabled; "
               f"{manifest['current_surface_tool_count']} {evidence} surface tools")
    if issues:
        message += "; " + "; ".join(issues)
    surface_check = doctor_check(
        "tool_surface",
        "warn" if issues else "ok",
        message,
        current_tool_groups=current_tool_groups,
        enabled_groups=sorted(enabled_groups),
        total_count=manifest["total_count"],
        current_enabled_count=manifest["current_enabled_count"],
        current_surface_tool_count=manifest["current_surface_tool_count"],
        surface=manifest["surface"],
        availability_source=manifest["availability_source"],
        unknown_tool_groups=manifest["unknown_tool_groups"],
        unlisted_enabled_tools=manifest["unlisted_enabled_tools"],
        configured_selection_matches_registration=manifest["configured_selection_matches_registration"],
    )
    return [python_check, surface_check]


def _cookie_check(cookie_status: dict[str, Any]) -> dict[str, Any]:
    has_cookie = bool(cookie_status.get("has_cookie"))
    needs_refresh = bool(cookie_status.get("needs_refresh", False))
    if not cookie_status.get("available", False):
        return doctor_check("cookie_status", "warn", "Cookie manager is unavailable")
    if not has_cookie:
        return doctor_check("cookie_status", "warn", "No runtime Gemini cookie is configured")
    if needs_refresh:
        return doctor_check(
            "cookie_status",
            "warn",
            "Runtime Gemini cookie exists but should be refreshed",
            source=cookie_status.get("source"),
            cookie_status=cookie_status.get("status"),
        )
    return doctor_check(
        "cookie_status",
        "ok",
        "Runtime Gemini cookie is configured",
        source=cookie_status.get("source"),
        cookie_status=cookie_status.get("status"),
    )


def _sanitize_profiles(browser: str, raw_profiles: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return normalize_browser_profiles(browser, raw_profiles)


def _collect_profiles(
    browser: str,
    validate_browser: bool,
    profile_provider: ProfileProvider,
) -> list[dict[str, Any]]:
    if not browser:
        return []
    try:
        raw_profiles = profile_provider(browser, validate=validate_browser)
    except Exception as exc:
        return [{"browser": browser, "error": type(exc).__name__}]
    return _sanitize_profiles(browser, raw_profiles)


def select_recommended_profile(browser_profiles: list[dict[str, Any]], *, validate_browser: bool = False) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    # This helper accepts either core DTO generation as well as already
    # projected rows. A profile label is not a Gemini account identity.
    observed_browser = next((item.get("browser") for item in browser_profiles
                             if isinstance(item, dict) and isinstance(item.get("browser"), str)), "chrome")
    browser = observed_browser if isinstance(observed_browser, str) else "chrome"
    profiles = normalize_browser_profiles(browser, browser_profiles)
    selected = [item for item in profiles if item.get("chrome_selected_profile") is True]
    candidates = profile_candidates(profiles)
    recommended = candidates[0] if recommendation_issue(profiles, require_validated=validate_browser) is None and len(candidates) == 1 else None
    return selected[0] if len(selected) == 1 else None, recommended


def _browser_profile_check(browser: str, validate_browser: bool, browser_profiles: list[dict[str, Any]]) -> dict[str, Any]:
    profile_errors = [item for item in browser_profiles if item.get("error")]
    profiles_with_psid = [item for item in browser_profiles if item.get("has_psid") is True]
    selected_profile, recommended_profile = select_recommended_profile(browser_profiles, validate_browser=validate_browser)

    if not browser:
        return doctor_check("browser_profiles", "skip", "Browser profile diagnostics were disabled")
    if any(item.get("selection_status") == "ambiguous" for item in browser_profiles):
        return doctor_check("browser_profile_alignment", "warn",
                            "Browser profile identity or selection is ambiguous.", validate_browser=validate_browser)
    if profile_errors and not profiles_with_psid:
        return doctor_check(
            "browser_profiles",
            "warn",
            f"Could not read usable {browser} Gemini cookies",
            errors=profile_errors,
        )
    if not profiles_with_psid:
        return doctor_check(
            "browser_profiles",
            "warn",
            f"No {browser} profile has a Gemini PSID",
            profiles=browser_profiles,
        )
    if issue := recommendation_issue(browser_profiles, require_validated=validate_browser):
        return doctor_check("browser_profile_alignment", "warn", issue,
                            selected_profile=selected_profile.get("profile") if selected_profile else None,
                            validate_browser=validate_browser)
    if browser == "chrome" and selected_profile is None:
        return doctor_check("browser_profile_alignment", "warn", "Chrome selected profile was not observed.",
                            recommended_profile=recommended_profile.get("profile") if recommended_profile else None,
                            validate_browser=validate_browser)
    if selected_profile and selected_profile.get("has_psid") is not True:
        return doctor_check(
            "browser_profile_alignment",
            "warn",
            "Chrome selected profile has no Gemini PSID, but another profile does",
            selected_profile=selected_profile.get("profile"),
            selected_profile_directory=selected_profile.get("chrome_selected_profile_directory"),
            recommended_profile=recommended_profile.get("profile") if recommended_profile else None,
            validate_browser=validate_browser,
        )
    if selected_profile and (selected_profile.get("account_available") is False
                             or selected_profile.get("validation_error") or selected_profile.get("error_code")):
        return doctor_check("browser_profile_alignment", "warn",
                            "Chrome selected profile did not validate as an available Gemini account.",
                            selected_profile=selected_profile.get("profile"),
                            recommended_profile=recommended_profile.get("profile") if recommended_profile else None,
                            validate_browser=validate_browser)
    return doctor_check(
        "browser_profile_alignment",
        "ok",
        f"{browser} has a usable Gemini cookie profile",
        selected_profile=selected_profile.get("profile") if selected_profile else None,
        recommended_profile=recommended_profile.get("profile") if recommended_profile else None,
        validate_browser=validate_browser,
    )


def _environment_checks(ffprobe_path: str | None) -> list[dict[str, Any]]:
    generated_media_dir = os.path.abspath("generated_media")
    ffprobe_check = doctor_check(
        "ffprobe",
        "ok" if ffprobe_path else "warn",
        "ffprobe is available for media duration verification" if ffprobe_path else "ffprobe was not found in PATH",
        path=ffprobe_path,
    )
    media_dir_check = doctor_check(
        "generated_media_dir",
        "ok" if os.path.isdir(generated_media_dir) else "warn",
        "generated_media directory exists"
        if os.path.isdir(generated_media_dir)
        else "generated_media directory does not exist yet",
        path=generated_media_dir,
    )
    return [ffprobe_check, media_dir_check]


def _recommendations(browser: str, validate_browser: bool, profile_state: dict[str, Any]) -> list[str]:
    has_cookie = profile_state["has_cookie"]
    selected_profile = profile_state["selected_profile"]
    recommended_profile = profile_state["recommended_profile"]
    ffprobe_path = profile_state["ffprobe_path"]

    recommendations: list[str] = []
    profile_argument = json.dumps(recommended_profile.get("profile"), ensure_ascii=False) if recommended_profile else None
    browser_argument = json.dumps(browser, ensure_ascii=False)
    if profile_state.get("recommendation_issue") and browser and profile_state.get("browser_profiles"):
        recommendations.append("Confirm the intended account and choose an explicit named browser profile; no profile was selected automatically.")
    elif recommended_profile and selected_profile and selected_profile.get("has_psid") is not True:
        recommendations.append(
            f'After confirming the intended account, use gemini_get_cookie_from_browser(browser={browser_argument}, profile={profile_argument}) before live account checks.'
        )
    elif not has_cookie and recommended_profile:
        recommendations.append(
            f'After confirming the intended account, load cookies with gemini_get_cookie_from_browser(browser={browser_argument}, profile={profile_argument}).'
        )
    if validate_browser is False:
        recommendations.append(
            "Run gemini_doctor(validate_browser=true) when you need live account/profile validation."
        )
    if not ffprobe_path:
        recommendations.append("Install ffmpeg/ffprobe before relying on music/video duration checks.")
    return recommendations


def doctor_payload(
    browser: str = "chrome",
    validate_browser: bool = False,
    *,
    cookie_status_provider: CookieStatusProvider = get_cookie_status,
    profile_provider: ProfileProvider = list_browser_cookie_profiles,
    profile: ToolProfile | None = None,
    observed_names: Collection[str] | None = None,
) -> dict[str, Any]:
    """Build a safe preflight report without exposing cookie values."""
    checks = _static_checks(profile, observed_names)

    cookie_status = cookie_status_provider()
    has_cookie = bool(cookie_status.get("has_cookie"))
    checks.append(_cookie_check(cookie_status))

    browser_profiles = _collect_profiles(browser, validate_browser, profile_provider)
    checks.append(_browser_profile_check(browser, validate_browser, browser_profiles))

    ffprobe_path = shutil.which("ffprobe")
    checks.extend(_environment_checks(ffprobe_path))

    selected_profile, recommended_profile = select_recommended_profile(browser_profiles, validate_browser=validate_browser)
    profile_state = {
        "has_cookie": has_cookie,
        "selected_profile": selected_profile,
        "recommended_profile": recommended_profile,
        "ffprobe_path": ffprobe_path,
        "browser_profiles": browser_profiles,
        "recommendation_issue": recommendation_issue(browser_profiles, require_validated=validate_browser),
    }

    return {
        "name": "gemini_doctor",
        "overall_status": doctor_overall_status(checks),
        "safe": True,
        "validate_browser": validate_browser,
        "browser": browser,
        "checks": checks,
        "browser_profiles": browser_profiles,
        "recommendations": _recommendations(browser, validate_browser, profile_state),
    }


def format_doctor_markdown(payload: dict[str, Any]) -> str:
    lines = [
        "## Gemini Web MCP Doctor",
        f"Overall: {payload['overall_status']}",
        f"Browser: {payload['browser'] or 'disabled'} · validate_browser={payload['validate_browser']}",
        "",
        "### Checks",
    ]
    for check in payload["checks"]:
        lines.append(f"- {check['name']}: {check['status']} - {check['message']}")
        details = check.get("details") if isinstance(check.get("details"), dict) else {}
        for key in ("source", "selected_profile", "recommended_profile", "path"):
            if details.get(key):
                lines.append(f"  {key}: {details[key]}")
    if payload.get("browser_profiles"):
        lines.extend(["", "### Browser Profiles"])
        for item in payload["browser_profiles"]:
            if item.get("error"):
                error_code = f" [{item['error_code']}]" if item.get("error_code") else ""
                lines.append(f"- {item.get('profile') or item.get('browser')}: error={item['error']}{error_code}")
                continue
            selected = selection_label(item)
            account = item.get("account_available")
            account_text = "yes" if account is True else "no" if account is False else "unvalidated"
            lines.append(
                f"- {item.get('profile')}: psid={'yes' if item.get('has_psid') else 'no'}, "
                f"selected={selected}, account={account_text}, "
                f"scheduled_registry_count={item.get('scheduled_registry_count', 'unvalidated')}"
            )
    if payload.get("recommendations"):
        lines.extend(["", "### Recommendations"])
        lines.extend(f"- {item}" for item in payload["recommendations"])
    return "\n".join(lines)


_doctor_check = doctor_check
_doctor_overall_status = doctor_overall_status
_doctor_payload = doctor_payload
_format_doctor_markdown = format_doctor_markdown
