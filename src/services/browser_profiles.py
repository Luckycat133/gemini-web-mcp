"""Compatibility projection for secret-free browser profile diagnostics.

These are observations of local profile labels, never account identities.
No discovery, validation, credential retrieval or account binding occurs here.
"""

from collections.abc import Mapping, Sequence
import re
from typing import Any


_SAFE_ERRORS = {
    "Cookie Manager unavailable",
    "Browser cookie access timed out while waiting for macOS Keychain.",
    "Browser cookie access denied.",
    "Failed to read browser cookie profiles.",
    "Browser Cookie dependency missing.",
    "permission denied",
    "Keychain timeout",
}
_SAFE_VALIDATION_ERRORS = {"Cookie validation failed.", "Cookie validation is unavailable."}


def _text(value: Any, *, limit: int = 256) -> str | None:
    return value if (isinstance(value, str) and value and len(value) <= limit
                     and value == value.strip() and value.isprintable()) else None


def _profile_name(value: Any) -> str | None:
    name = _text(value)
    return name if name and name not in {".", ".."} and "/" not in name and "\\" not in name else None


def _boolean(value: Any) -> bool | None:
    return value if type(value) is bool else None


def _count(value: Any) -> int | str | None:
    if type(value) is int and value >= 0:
        return value
    return "unvalidated" if value == "unvalidated" else None


def _selection_flags(item: Mapping[str, Any], name: str) -> tuple[bool | None, bool]:
    modern = item.get("selected")
    legacy = item.get("chrome_selected_profile")
    invalid = modern is not None and type(modern) is not bool
    if isinstance(legacy, str):
        # Older clients sometimes emitted the selected profile name instead of
        # a boolean. Accept only the row's exact name, never arbitrary truthiness.
        if legacy == name:
            legacy = True
        elif legacy == "":
            legacy = False
        else:
            invalid = True
            legacy = None
    elif legacy is not None and type(legacy) is not bool:
        invalid = True
        legacy = None
    if type(modern) is bool and type(legacy) is bool and modern != legacy:
        invalid = True
    return (_boolean(modern) if modern is not None else _boolean(legacy), invalid)


def _safe_error(item: Mapping[str, Any], browser: str) -> str | None:
    raw = item.get("error")
    if raw is None or raw == "":
        return None
    if isinstance(raw, str) and (raw in _SAFE_ERRORS or raw == f"Unsupported browser: {browser}"):
        return raw
    return "Browser profile diagnostic failed."


def normalize_browser_profiles(browser: str, raw_profiles: object) -> list[dict[str, Any]]:
    """Expose legacy and new selection fields only from consistent observations."""
    if not isinstance(raw_profiles, (list, tuple)):
        return [{"browser": browser, "error": "Browser profile diagnostic shape is invalid.",
                 "selection_status": "ambiguous"}]
    profiles: list[dict[str, Any]] = []
    flags: list[tuple[int, bool | None]] = []
    directory_claims: set[str] = set()
    names: set[str] = set()
    ambiguous = False

    for raw in raw_profiles:
        if not isinstance(raw, Mapping) or raw.get("browser", browser) != browser:
            ambiguous = True
            profiles.append({"browser": browser, "error": "Browser profile diagnostic identity is invalid."})
            continue
        name = _profile_name(raw.get("profile"))
        error = _safe_error(raw, browser)
        if raw.get("selection_status") == "ambiguous":
            ambiguous = True
        if not name and not error:
            ambiguous = True
            profiles.append({"browser": browser, "error": "Browser profile diagnostic identity is invalid."})
            continue
        row: dict[str, Any] = {
            "browser": browser,
            "profile": name,
            "has_psid": _boolean(raw.get("has_psid")),
            "has_psidts": _boolean(raw.get("has_psidts")),
            "cookie_count": _count(raw.get("cookie_count")),
            "account_available": _boolean(raw.get("account_available")),
            "scheduled_registry_count": _count(raw.get("scheduled_registry_count")),
        }
        for field in ("account_status", "language", "build_label", "error_type"):
            value = _text(raw.get(field), limit=128)
            if value is not None and re.fullmatch(r"[\w.() +:-]+", value):
                row[field] = value
        error_code = _text(raw.get("error_code"), limit=80)
        if error_code and re.fullmatch(r"[A-Z][A-Z0-9_]+", error_code):
            row["error_code"] = error_code
        if error:
            row["error"] = error
        if raw.get("validation_error"):
            msg = raw.get("validation_error")
            row["validation_error"] = msg if isinstance(msg, str) and msg in _SAFE_VALIDATION_ERRORS else "Cookie validation failed."
        if name:
            if name in names:
                ambiguous = True
            names.add(name)
        if name and not error:
            flag, invalid = _selection_flags(raw, name)
            ambiguous |= invalid or (flag is True and name == "auto")
            flags.append((len(profiles), flag))
            for field in ("has_psid", "has_psidts", "account_available"):
                if raw.get(field) is not None and type(raw.get(field)) is not bool:
                    ambiguous = True
            directory = raw.get("chrome_selected_profile_directory")
            if directory is not None and directory != "":
                clean_directory = _text(directory, limit=1024)
                if (clean_directory is None or "__secure-" in clean_directory.lower()
                        or "://" in clean_directory or "cookie=" in clean_directory.lower()):
                    ambiguous = True
                else:
                    directory_claims.add(clean_directory)
        profiles.append(row)

    selected_indices = [index for index, flag in flags if flag is True]
    if len(selected_indices) > 1 or len(directory_claims) > 1:
        ambiguous = True
    selected_index = selected_indices[0] if len(selected_indices) == 1 else None
    directory = next(iter(directory_claims)) if len(directory_claims) == 1 else None
    if directory:
        directory_name = directory.replace("\\", "/").rstrip("/").rsplit("/", 1)[-1]
        if not _profile_name(directory_name):
            ambiguous = True
        if selected_index is not None and profiles[selected_index]["profile"] != directory_name:
            ambiguous = True
        if any(flag is False and profiles[index]["profile"] == directory_name for index, flag in flags):
            ambiguous = True
    if browser != "chrome":
        # The compatibility fields describe Chrome Local State, not generic
        # aliases or the authenticated account of another browser.
        selected_index, directory = None, None
    status = "ambiguous" if ambiguous else "observed" if selected_index is not None else "unobserved"
    if not ambiguous and selected_index is not None and directory is None:
        directory = profiles[selected_index]["profile"]

    explicit_flags = dict(flags)
    for index, row in enumerate(profiles):
        row["selection_status"] = status
        if ambiguous or row.get("error") or browser != "chrome":
            selected = None
        elif selected_index is not None:
            selected = index == selected_index
        else:
            selected = explicit_flags.get(index)
        row["selected"] = selected
        row["chrome_selected_profile"] = selected
        row["chrome_selected_profile_directory"] = directory if not ambiguous else None
    return profiles


def selection_label(profile: Mapping[str, Any]) -> str:
    flag = profile.get("chrome_selected_profile")
    if profile.get("selection_status") == "ambiguous":
        return "unknown"
    return "yes" if flag is True else "no" if flag is False else "unknown"


def profile_candidates(profiles: Sequence[dict[str, Any]]) -> list[dict[str, Any]]:
    return [item for item in profiles if item.get("has_psid") is True
            and item.get("account_available") is not False and item.get("profile")
            and not any(item.get(key) for key in ("error", "error_code", "validation_error"))]


def recommendation_issue(profiles: Sequence[dict[str, Any]], *, require_validated: bool = False) -> str | None:
    """No recommendation across ambiguous, incomplete or aggregate observations."""
    if any(item.get("selection_status") == "ambiguous" or item.get("error") for item in profiles):
        return "Browser profile identity or selection is ambiguous or incomplete."
    if any(item.get("has_psid") is True and (
            item.get("validation_error") or item.get("error_code") in {
                "BROWSER_COOKIE_RATE_LIMITED", "BROWSER_COOKIE_AUTH_UNVERIFIED", "BROWSER_COOKIE_ACCESS_TIMEOUT",
            } or (item.get("account_available") is True and item.get("error_code"))
        ) for item in profiles):
        return "Browser account validation is incomplete or contradictory."
    candidates = profile_candidates(profiles)
    if len(candidates) > 1 or any(item.get("has_psid") is None for item in profiles):
        return "Multiple or unobserved Gemini cookie candidates; choose an explicit intended profile."
    if candidates and candidates[0]["profile"] == "auto":
        return "The automatic browser candidate is not an exact named profile."
    if not candidates:
        return "No usable Gemini cookie candidate was verified."
    if require_validated and candidates[0].get("account_available") is not True:
        return "Requested Gemini account validation was not observed."
    directory = next((item.get("chrome_selected_profile_directory") for item in profiles
                      if item.get("chrome_selected_profile_directory")), None)
    if directory and not any(item.get("chrome_selected_profile") is True for item in profiles):
        return "The selected Chrome directory is known but its exact profile is not observed."
    return None
