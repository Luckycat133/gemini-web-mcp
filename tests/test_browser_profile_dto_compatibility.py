"""Synthetic profile-only DTO compatibility; never read a real browser or credential."""

import asyncio
import json

import pytest

from src import server, skill_server
from src.services.doctor import doctor_payload, select_recommended_profile


def _profile(name, *, selected=None, psid=True, available=None, **extra):
    row = {"browser": "chrome", "profile": name, "has_psid": psid, "has_psidts": psid,
           "cookie_count": 2 if psid else 0, "account_available": available, **extra}
    if selected is not None:
        row["selected"] = selected
    return row


def _doctor(rows):
    return doctor_payload(browser="chrome", validate_browser=True,
                          cookie_status_provider=lambda: {"available": True, "has_cookie": False},
                          profile_provider=lambda *_a, **_k: rows)


async def _primary(**kwargs):
    return (await server.mcp.call_tool("gemini_list_browser_cookie_profiles", kwargs)).content[0].text


def test_new_core_selected_dto_restores_old_fields_on_all_surfaces(monkeypatch):
    rows = [_profile("Default", selected=True, psid=False),
            _profile("Profile 1", selected=False, available=True)]
    monkeypatch.setattr(server, "list_browser_cookie_profiles", lambda *_a, **_k: rows)
    monkeypatch.setattr(skill_server, "list_browser_cookie_profiles", lambda *_a, **_k: rows)
    payload = json.loads(asyncio.run(_primary(validate=False, response_format="json")))
    assert [(r["chrome_selected_profile"], r["chrome_selected_profile_directory"]) for r in payload["profiles"]] == [
        (True, "Default"), (False, "Default")]
    primary = asyncio.run(_primary(validate=False))
    assert "Default: psid=no" in primary and "chrome_selected=yes, selected_dir=Default" in primary
    compact = asyncio.run(skill_server.cookie("profiles"))[0].text
    assert "Default: psid=no, chrome_selected=yes" in compact
    result = _doctor(rows)
    alignment = next(check for check in result["checks"] if check["name"] == "browser_profile_alignment")
    assert alignment["status"] == "warn"
    assert alignment["details"]["selected_profile"] == "Default"
    assert alignment["details"]["recommended_profile"] == "Profile 1"
    assert "Profile 1" in result["recommendations"][0]
    assert not any("chrome_selected_profile" in row for row in rows)  # upstream objects untouched


@pytest.mark.parametrize("rows", [
    [_profile("Default", selected=True, available=True), _profile("Profile 1", selected=True, available=True)],
    [_profile("Default", selected=True, chrome_selected_profile=False, available=True),
     _profile("Profile 1", selected=False, available=True)],
    [_profile("Default", selected=True, chrome_selected_profile_directory="Profile 1", available=True),
     _profile("Profile 1", selected=False, available=True)],
    [_profile("Default", selected=True, available=True), _profile("Default", selected=False, available=True)],
    [_profile("Default", selected="false", available=True), _profile("Profile 1", selected=False, available=True)],
    [_profile("auto", selected=True, available=True)],
    [_profile("Default", selected=True, available=True), dict(_profile("Profile 1", selected=False), browser="edge")],
])
def test_ambiguous_selection_has_no_recommended_profile_or_load_command(rows):
    result = _doctor(rows)
    selected, recommended = select_recommended_profile(result["browser_profiles"])
    assert selected is None and recommended is None
    assert not any("gemini_get_cookie_from_browser" in text for text in result["recommendations"])
    assert any(check["name"] == "browser_profile_alignment" and check["status"] == "warn" for check in result["checks"])
    assert any("ambiguous" in text.lower() or "explicit" in text.lower() for text in result["recommendations"])


@pytest.mark.parametrize("rows", [
    [_profile("Default", selected=True, available=True), _profile("Profile 1", selected=False, available=True)],
    [_profile("Default", selected=True, available=True), _profile("Profile 1", selected=False)],
    [_profile("Default", selected=True, available=True), _profile("auto", selected=False)],
    [_profile("Default", selected=False, available=False)],
    [_profile("auto", selected=False, available=True)],
])
def test_doctor_never_arbitrarily_recommends_first_account(rows):
    result = _doctor(rows)
    _, recommended = select_recommended_profile(result["browser_profiles"])
    assert recommended is None
    assert not any("gemini_get_cookie_from_browser" in text for text in result["recommendations"])


def test_unvalidated_or_failed_candidate_not_promoted_over_verified_unique_named_profile():
    rows = [_profile("Default", selected=True, available=False),
            _profile("Profile 1", selected=False, available=True)]
    result = _doctor(rows)
    selected, recommended = select_recommended_profile(result["browser_profiles"])
    assert selected["profile"] == "Default"
    assert recommended["profile"] == "Profile 1"
    assert "confirm" in " ".join(result["recommendations"]).lower()
    alignment = next(check for check in result["checks"] if check["name"] == "browser_profile_alignment")
    assert alignment["status"] == "warn"


def test_profile_diagnostics_do_not_leak_unknown_credentials_or_untrusted_errors(monkeypatch):
    rows = [_profile("Default", selected=True, available=True,
                     cookies={"__Secure-1PSID": "sensitive-synthetic"}, token="another-sensitive-synthetic"),
            {"profile": "Broken", "error": "private body __Secure-1PSID=sensitive-synthetic"}]
    monkeypatch.setattr(server, "list_browser_cookie_profiles", lambda *_a, **_k: rows)
    monkeypatch.setattr(skill_server, "list_browser_cookie_profiles", lambda *_a, **_k: rows)
    for text in (asyncio.run(_primary(validate=False, response_format="json")),
                 asyncio.run(_primary(validate=False)),
                 asyncio.run(skill_server.cookie("profiles"))[0].text,
                 json.dumps(_doctor(rows))):
        assert "sensitive-synthetic" not in text and "__Secure-1PSID" not in text


def test_legacy_flag_and_explicit_directory_remain_compatible(monkeypatch):
    rows = [_profile("Default", chrome_selected_profile="Default",
                     chrome_selected_profile_directory="/synthetic/chrome/Default"),
            _profile("Profile 1", chrome_selected_profile=False,
                     chrome_selected_profile_directory="/synthetic/chrome/Default", psid=False)]
    monkeypatch.setattr(server, "list_browser_cookie_profiles", lambda *_a, **_k: rows)
    data = json.loads(asyncio.run(_primary(validate=False, response_format="json")))["profiles"]
    assert data[0]["chrome_selected_profile"] is True
    assert data[1]["chrome_selected_profile"] is False
    assert all(r["chrome_selected_profile_directory"] == "/synthetic/chrome/Default" for r in data)


def test_selection_unknown_is_not_rendered_as_false_or_verified_alignment(monkeypatch):
    rows = [_profile("Default", available=True)]
    monkeypatch.setattr(server, "list_browser_cookie_profiles", lambda *_a, **_k: rows)
    result = _doctor(rows)
    assert "chrome_selected=unknown" in asyncio.run(_primary(validate=False))
    assert result["browser_profiles"][0]["chrome_selected_profile"] is None
    alignment = next(c for c in result["checks"] if c["name"] == "browser_profile_alignment")
    assert alignment["status"] == "warn"


def test_requested_validation_without_account_evidence_cannot_recommend_loading():
    result = _doctor([_profile("Default", selected=True)])
    _, recommended = select_recommended_profile(result["browser_profiles"], validate_browser=True)
    assert recommended is None
    assert not any("gemini_get_cookie_from_browser" in text for text in result["recommendations"])
    assert any(check["name"] == "browser_profile_alignment" and check["status"] == "warn" for check in result["checks"])


def test_failed_validation_on_second_cookie_candidate_does_not_choose_first():
    result = _doctor([_profile("Default", selected=True, available=True),
                      _profile("Profile 1", selected=False, available=False,
                               validation_error="Cookie validation failed.", error_code="BROWSER_COOKIE_RATE_LIMITED")])
    _, recommended = select_recommended_profile(result["browser_profiles"], validate_browser=True)
    assert recommended is None
    assert not any("gemini_get_cookie_from_browser" in text for text in result["recommendations"])


def test_missing_selected_directory_is_not_substituted_with_other_profile():
    result = _doctor([_profile("Profile 1", selected=False, available=True,
                               chrome_selected_profile_directory="Default")])
    selected, recommended = select_recommended_profile(result["browser_profiles"], validate_browser=True)
    assert selected is None and recommended is None
    assert result["browser_profiles"][0]["chrome_selected_profile_directory"] == "Default"
    assert not any("gemini_get_cookie_from_browser" in text for text in result["recommendations"])


def test_credential_text_in_directory_claim_is_not_projected(monkeypatch):
    rows = [_profile("Default", selected=True, available=True,
                     chrome_selected_profile_directory="/__Secure-1PSID=synthetic-private/Default")]
    monkeypatch.setattr(server, "list_browser_cookie_profiles", lambda *_a, **_k: rows)
    text = asyncio.run(_primary(validate=False, response_format="json"))
    assert "synthetic-private" not in text
    assert json.loads(text)["profiles"][0]["selection_status"] == "ambiguous"
