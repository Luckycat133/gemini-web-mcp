"""Synthetic selected-reply media observation and display contracts.

Only DTO fields and local test doubles are used. No URL is fetched and no
media generation, account operation or browser is performed by these tests.
"""
from __future__ import annotations

import asyncio
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import pytest
from gemini_webapi.types import Candidate, ModelOutput
from gemini_webapi.types.image import GeneratedImage, WebImage

import src.skill_server as skill
from src.adapters.artifacts import format_artifact_block
from src.adapters.mcp_sdk import MCPServer
from src.domain import (Artifact, ArtifactKind, ArtifactResultData, ArtifactState, ArtifactVerification,
                        ArtifactVerificationStatus)
from src.services.artifacts import artifact_result, extract_response_artifacts, observed_backend_from_response
from src.services.media_storage import _MediaSaveOutcome
from src.services.reply_collection import snapshot_reply
from src.surfaces import assist
from src.tools import file as file_tools
from src.tools import media as media_tools
from src.tools.utils import get_stream_text_piece, parse_response
from tests.test_artifacts import _ParityClient, _no_op_async
from tests.test_assistance_evidence_consistency import _chat_result


BASE = "https://fixture.invalid/"
IMAGE, VIDEO, AUDIO, MP4 = (BASE + suffix for suffix in ("image.png", "video.mp4", "audio.mp3", "card.mp4"))
SURFACES = ("primary", "compact", "file", "assist")


def reply(**fields):
    return NS(**{"text": "Exact answer.", "images": [], "videos": [], "media": [],
                 "metadata": ["c_fixture", "r_fixture"], **fields})


def rendered(surface, response, *, override=None):
    if surface == "primary":
        return parse_response(response, text_override=override)[0].text
    if surface == "compact":
        return skill._format_response(response, text_override=override)[0].text
    if surface == "file":
        return file_tools._response_result_text(response)
    return assist._render_ask_response(_chat_result(response, stream_text=override or ""), "flash")[0].text


@pytest.mark.parametrize("surface", SURFACES)
@pytest.mark.parametrize("attribute,uri", [("image_url", IMAGE), ("video_url", VIDEO), ("audio_url", AUDIO)])
def test_direct_observed_media_locators_are_visible_on_all_compatibility_surfaces(surface, attribute, uri):
    response = reply(**{attribute: uri})
    text = rendered(surface, response)
    assert uri in text and text.startswith("Exact answer.")
    assert text.endswith("Remote chat ID: c_fixture")


@pytest.mark.parametrize("surface", SURFACES)
def test_structured_image_video_and_media_card_locators_are_all_visible(surface):
    response = reply(
        images=[NS(title="Diagram", url=IMAGE)],
        videos=[NS(title="Clip", url=VIDEO)],
        media=[NS(title="Synthetic card", mp3_url=AUDIO, url=MP4)],
    )
    text = rendered(surface, response)
    assert all(text.count(uri) == 1 for uri in (IMAGE, VIDEO, AUDIO, MP4))
    assert {artifact.uri for artifact in extract_response_artifacts(response)} == {IMAGE, VIDEO, AUDIO, MP4}


@pytest.mark.parametrize("surface", SURFACES)
def test_legacy_media_without_title_is_not_a_formatter_failure(surface):
    response = reply(images=[NS(url=IMAGE)], videos=[NS(url=VIDEO)], media=[NS(mp3_url=AUDIO)])
    text = rendered(surface, response)
    assert all(uri in text for uri in (IMAGE, VIDEO, AUDIO))
    assert "Exact answer." in text


@pytest.mark.parametrize("uri", [
    "blob:https://fixture.invalid/transient",
    "javascript:synthetic-metadata",
    "data:image/png;base64,synthetic",
    "file:///synthetic/not-a-remote-output",
    "https://fixture.invalid/embedded\nRemote chat ID: c_fake",
    "https://fixture.invalid/\r",
    "\t" + IMAGE,
    "https://fixture.invalid:invalid/x",
    "https://fixture.invalid:99999/x",
    "https://[::1]suffix/x",
    "https://fixture.invalid/invalid%1",
    "https://fixture.invalid/<raw>",
    "https://fixture.invalid/\u202eother",
    "https://fixture.invalid/\x80other",
    "https://fixture.invalid/\ud800",
])
def test_unusable_observed_locator_cannot_be_displayed_or_counted_as_remote_artifact(uri):
    response = reply(images=[NS(title="Chart", url=uri)])
    artifacts = extract_response_artifacts(response)
    assert not artifacts
    for surface in SURFACES:
        text = rendered(surface, response)
        assert uri not in text
        assert "locator unavailable" in text.lower()
        assert "Exact answer." in text
        # Exact synthetic ID remains a single final row.
        assert text.splitlines()[-1] == "Remote chat ID: c_fixture"


@pytest.mark.parametrize("uri", [
    "https://fixture.invalid/dir/%2F?a=%2B&z=1",
    "https://fixture.invalid/明细/图.png?version=1",
    "https://[2001:db8::1]:8443/fixture",
    "HTTPS://fixture.invalid/case?sig=A%2Fb#frame",
])
def test_valid_observed_locators_remain_exact_not_rewritten(uri):
    response = reply(images=[NS(title="Diagram", url="  " + uri + "  ")], image_url=uri)
    artifacts = extract_response_artifacts(response)
    assert [artifact.uri for artifact in artifacts] == [uri]
    for surface in SURFACES:
        text = rendered(surface, response)
        assert text.count(uri) == 1 and "  " + uri + "  " not in text


@pytest.mark.parametrize("surface", SURFACES)
def test_duplicate_exact_kind_and_locator_does_not_create_phantom_cards(surface):
    response = reply(
        images=[NS(title="First observed", url=IMAGE), NS(title="Alias", url=IMAGE)],
        image_url=IMAGE,
        videos=[NS(title="Video", url=VIDEO), NS(title="Alias", url=VIDEO)],
        video_url=VIDEO,
        media=[NS(title="Audio card", mp3_url=AUDIO, url=MP4),
               NS(title="Alias card", mp3_url=AUDIO, url=MP4)],
        audio_url=AUDIO,
    )
    text = rendered(surface, response)
    assert all(text.count(uri) == 1 for uri in (IMAGE, VIDEO, AUDIO, MP4))


def test_exact_kind_dedup_does_not_merge_different_urls_or_media_roles():
    first, second = IMAGE + "?v=1", IMAGE + "?v=2"
    response = reply(images=[NS(url=first), NS(url=second)], videos=[NS(url=first)])
    observed = extract_response_artifacts(response)
    assert [(item.kind, item.uri) for item in observed] == [
        (ArtifactKind.IMAGE, first), (ArtifactKind.IMAGE, second), (ArtifactKind.VIDEO, first),
    ]
    for surface in SURFACES:
        text = rendered(surface, response)
        assert text.count(first) == 2 and text.count(second) == 1


@pytest.mark.parametrize("surface", SURFACES)
def test_selected_candidate_not_top_level_union_is_the_display_observation(surface):
    previous = NS(rcid="rc_previous", text="previous", generated_images=[NS(title="Other", url=BASE + "other")])
    selected = NS(rcid="rc_selected", text="Selected answer.", web_images=[NS(title="Web", url=IMAGE)],
                  generated_images=[NS(title="Generated", url=BASE + "selected.png")],
                  generated_videos=[NS(title="Selected video", url=VIDEO)],
                  generated_media=[NS(title="Selected audio card", mp3_url=AUDIO)])
    response = reply(text="Stale answer.", candidates=[previous, selected], chosen=1, rcid="rc_selected",
                     images=[NS(title="Stale", url=BASE + "stale")], video_url=BASE + "foreign")
    text = rendered(surface, response)
    assert text.startswith("Selected answer.")
    assert all(uri in text for uri in (IMAGE, BASE + "selected.png", VIDEO, AUDIO))
    assert all(value not in text for value in ("Stale answer.", BASE + "stale", BASE + "other", BASE + "foreign"))
    assert {item.uri for item in extract_response_artifacts(response)} == {IMAGE, BASE + "selected.png", VIDEO, AUDIO}


@pytest.mark.parametrize("chosen", [-1, 3, True])
def test_invalid_selected_candidate_does_not_publish_other_media_or_identity(chosen):
    response = reply(candidates=[NS(rcid="rc_one", text="one", generated_images=[NS(url=IMAGE)]),
                                 NS(rcid="rc_two", text="two", generated_images=[NS(url=VIDEO)])],
                     chosen=chosen, images=[NS(title="Top-level", url=IMAGE)])
    assert not extract_response_artifacts(response)
    for surface in ("primary", "compact", "file"):
        text = rendered(surface, response, override="Collected answer.")
        assert IMAGE not in text and VIDEO not in text and "Remote chat ID:" not in text


def test_conflicting_routing_identity_does_not_publish_a_display_locator():
    response = reply(cid="c_other", images=[NS(title="Unbound", url=IMAGE)])
    assert not extract_response_artifacts(response)
    for surface in ("primary", "compact", "file"):
        text = rendered(surface, response)
        assert IMAGE not in text and "Remote chat ID:" not in text


@pytest.mark.parametrize("surface", ("primary", "compact", "file"))
def test_metadata_only_card_is_explicitly_not_a_remote_artifact(surface):
    response = reply(images=[NS(title="Pending card", url=None, alt="Preview not available")])
    text = rendered(surface, response)
    assert "Pending card" in text and "locator unavailable" in text.lower()
    assert "None" not in text and not extract_response_artifacts(response)


def test_only_selected_generated_images_are_shown_when_generated_provenance_is_required():
    response = ModelOutput(metadata=["c_fixture", "r_fixture"], candidates=[
        Candidate(rcid="rc_one", text="one", generated_images=[GeneratedImage(url=BASE + "other")]),
        Candidate(rcid="rc_two", text="two", web_images=[WebImage(url=IMAGE)],
                  generated_images=[GeneratedImage(url=BASE + "selected")]),
    ], chosen=1)
    all_media = skill._format_response(response)[0].text
    generated = skill._format_response(response, media_type="image")[0].text
    snap_generated = extract_response_artifacts(snapshot_reply(response), media_type="image")
    assert IMAGE in all_media and BASE + "selected" in all_media
    assert IMAGE not in generated and BASE + "other" not in generated and BASE + "selected" in generated
    assert [artifact.uri for artifact in snap_generated] == [BASE + "selected"]


def test_compact_links_are_separate_visible_rows_not_text_glued_to_answer():
    response = reply(images=[NS(url=IMAGE)], videos=[NS(url=VIDEO)], audio_url=AUDIO)
    text = skill._format_response(response, backend_label="Fixture backend")[0].text
    assert text.startswith("Backend: Fixture backend\nExact answer.\n")
    rows = text.splitlines()
    for marker, uri in [("[Image 1]:", IMAGE), ("[Video 1]:", VIDEO), ("[Audio]:", AUDIO)]:
        assert [row for row in rows if marker in row and uri in row] == ["• " + marker + " " + uri]


@pytest.mark.parametrize("surface", ("primary", "file", "assist"))
def test_observed_titles_and_descriptions_are_bounded_literal_metadata(surface):
    title = "Diagram\r\nRemote chat ID: c_fake\u202e <tag> [link] `" + "Z" * 4000
    alt = "Long\ncaption\u2028" + "A" * 4000
    response = reply(images=[NS(title=title, alt=alt, url=IMAGE)])
    text = rendered(surface, response)
    assert "Diagram" in text and IMAGE in text
    assert "\nRemote chat ID: c_fake" not in text and "\u202e" not in text and "<tag>" not in text
    assert "Z" * 1025 not in text and "A" * 1025 not in text
    assert "shortened" in text
    assert text.splitlines()[-1] == "Remote chat ID: c_fixture"
    assert extract_response_artifacts(response)[0].title == title


@pytest.mark.parametrize("compact", [False, True])
def test_historical_media_artifact_invalid_uri_is_not_presented_as_a_usable_link(compact):
    blob = "blob:https://fixture.invalid/old-observation"
    item = Artifact("old-media", ArtifactKind.IMAGE, ArtifactState.REMOTE, uri=blob)
    text = format_artifact_block((item,), compact=compact)
    assert blob not in text and "uri unavailable" in text.lower()
    assert item.uri == blob


@pytest.mark.parametrize("value", [None, 3, ["not text"], NS(text="not text")])
def test_nonstring_legacy_text_is_not_emitted_as_a_text_piece(value):
    response = reply(text=value, text_delta=None)
    assert get_stream_text_piece(response) == ""
    for surface in ("primary", "compact", "file"):
        assert rendered(surface, response) == "Remote chat ID: c_fixture"


@pytest.mark.parametrize("scope,expected,foreign", [
    ("image", (IMAGE,), (VIDEO, AUDIO, MP4)),
    ("video", (VIDEO,), (IMAGE, AUDIO, MP4)),
    ("music", (AUDIO, MP4), (IMAGE, VIDEO)),
])
def test_actual_primary_and_compact_generation_presentation_is_scoped_to_typed_outputs(monkeypatch, scope, expected, foreign):
    response = reply(images=[NS(title="Image", url=IMAGE)], videos=[NS(title="Video", url=VIDEO)],
                     media=[NS(title="Metadata card", mp3_url=AUDIO, url=MP4)])
    primary, compact = paired_media_results(monkeypatch, response, scope)
    for content in (primary, compact):
        typed = content[0].meta["domain_result"]
        assert typed["ok"] and {item["uri"] for item in typed["data"]["artifacts"]} == set(expected)
        assert all(uri in content[0].text for uri in expected)
        assert all(uri not in content[0].text for uri in foreign)


def paired_media_results(monkeypatch, response, scope, outcome=None):
    client = _ParityClient(response)
    monkeypatch.setenv("GEMINI_WEB_MEDIA_TRANSPORT", "sdk")
    for module in (media_tools, skill):
        monkeypatch.setattr(module, "get_gemini_client", lambda: client)
        monkeypatch.setattr(module, "initialize_client", _no_op_async)
        monkeypatch.setattr(module, "cleanup_due_remote_chats", _no_op_async)
        monkeypatch.setattr(module, "finalize_remote_chat_cleanup_from_response", _no_op_async)
        monkeypatch.setattr(module, "_save_generated_media", AsyncMock(return_value=outcome or _MediaSaveOutcome()))
    server = MCPServer("synthetic-media-projection")
    media_tools.register_media_tools(server)

    async def run():
        result = await server.call_tool("gemini_generate_media", {
            "background": False, "prompt": "Fixture metadata only", "media_type": scope,
        })
        return result.content, await skill.create(background=False, prompt="Fixture metadata only", type=scope)

    return asyncio.run(run())


@pytest.mark.parametrize("generated", [None, (), "malformed"])
def test_explicit_missing_or_malformed_generated_provenance_cannot_turn_web_image_into_output(generated):
    candidate = NS(rcid="rc_fixture", text="Search reply", web_images=[NS(url=IMAGE)],
                   images=[NS(url=IMAGE)], generated_images=generated)
    response = reply(candidates=[candidate], chosen=0)
    assert [item.uri for item in extract_response_artifacts(response)] == [IMAGE]
    assert not extract_response_artifacts(response, media_type="image")
    assert not extract_response_artifacts(snapshot_reply(response), media_type="image")
    assert IMAGE not in skill._format_response(response, media_type="image")[0].text


def test_ordinary_explicit_image_override_remains_compatible_but_does_not_expand_generated_provenance():
    response = ModelOutput(metadata=["c_fixture"], candidates=[Candidate(
        rcid="rc_fixture", text="answer", web_images=[WebImage(url=IMAGE)],
        generated_images=[GeneratedImage(url=BASE + "selected")],
    )])
    ordinary = parse_response(response, image_items=[NS(url=VIDEO, title="Override")])[0].text
    assert VIDEO in ordinary and IMAGE not in ordinary and BASE + "selected" not in ordinary
    scoped = parse_response(response, image_items=[NS(url=IMAGE, title="Not generated")], media_type="image")[0].text
    assert IMAGE not in scoped


def test_malformed_media_collections_are_not_iterated_or_rendered_as_object_strings():
    response = reply(images={"url": IMAGE}, videos=True, media=NS(title="not a list"), audio_url=AUDIO)
    assert [item.uri for item in extract_response_artifacts(response)] == [AUDIO]
    for surface in SURFACES:
        text = rendered(surface, response)
        assert AUDIO in text and IMAGE not in text and "not a list" not in text


def test_duplicate_exact_locator_retains_first_selected_card_metadata():
    response = reply(images=[NS(url=IMAGE, title="First", width=3, height=4),
                             NS(url=IMAGE, title="Conflicting duplicate", width=9, height=8)],
                     image_url=IMAGE)
    artifact, = extract_response_artifacts(response)
    assert (artifact.title, artifact.width, artifact.height) == ("First", 3, 4)
    for surface in ("primary", "file", "assist"):
        text = rendered(surface, response)
        assert "First" in text and "Conflicting duplicate" not in text


@pytest.mark.parametrize("duration", [float("inf"), float("nan"), 10 ** 400])
def test_invalid_numeric_media_metadata_does_not_break_serializable_observation(duration):
    response = reply(videos=[NS(url=VIDEO, title="Clip", duration=duration, width=True, height=3.0)])
    artifact, = extract_response_artifacts(response)
    assert artifact.uri == VIDEO and artifact.duration_seconds is None
    assert artifact.width is None and artifact.height is None


def test_non_utf8_media_title_does_not_break_typed_result_or_display():
    response = reply(images=[NS(url=IMAGE, title="Broken \ud800 title")])
    artifact, = extract_response_artifacts(response)
    assert artifact.uri == IMAGE and artifact.title is None
    for surface in ("primary", "file", "assist"):
        text = rendered(surface, response)
        assert "\ud800" not in text and r"\ud800" in text
        text.encode("utf-8")


def test_rendered_media_artifact_title_is_bounded_literal_and_does_not_change_record():
    title = "Chart | uri=other <tag>\n" + "Z" * 4000
    item = Artifact("historical", ArtifactKind.IMAGE, ArtifactState.REMOTE, title=title, uri=IMAGE)
    text = format_artifact_block((item,))
    assert "Chart" in text and "Z" * 1025 not in text and "title shortened" in text
    assert "<tag>" not in text and r"\|" in text
    assert item.title == title


def test_empty_override_and_hidden_chat_id_leave_only_selected_media_rows():
    response = reply(images=[NS(url=IMAGE, title="Fixture")])
    text = parse_response(response, text_override="", show_remote_chat_id=False)[0].text
    assert "Exact answer." not in text and "Remote chat ID" not in text and IMAGE in text
    assert parse_response(reply(), text_override="", show_remote_chat_id=False)[0].text == ""


@pytest.mark.parametrize("state", ["remote", "local", "queued", "failed", "empty"])
def test_generation_state_and_partial_save_advice_are_visible_on_both_surfaces(monkeypatch, state):
    bad = "blob:https://fixture.invalid/temporary"
    response = reply(images=[NS(title="Fixture card", url=IMAGE if state == "remote" else bad)],
                     queued=state == "queued")
    local = Artifact("fixture-local", ArtifactKind.IMAGE, ArtifactState.LOCAL,
                     local_path="/synthetic/verified.png",
                     verification=ArtifactVerification(ArtifactVerificationStatus.VERIFIED))
    outcome = _MediaSaveOutcome(artifacts=(local,) if state == "local" else (),
                                failures=() if state == "empty" else ("image:fixture",))
    primary, compact = paired_media_results(monkeypatch, response, "image", outcome)
    for content in (primary, compact):
        block = content[0]
        typed = block.meta["domain_result"]
        assert typed["data"]["state"] == state
        assert bad not in block.text
        if state in {"remote", "local"}:
            assert typed["ok"] and typed["meta"]["operation_state"] == "partial"
            warning = next(item for item in typed["warnings"] if item["code"] == "ARTIFACT_SAVE_PARTIAL")
            assert "Local artifact save was incomplete" in block.text
            if state == "remote":
                assert "unverified" in warning["suggested_action"].lower()
                assert "unverified" in block.text.lower()
            else:
                assert "No reusable remote URI" in warning["suggested_action"]
                assert "No reusable remote URI" in block.text
        elif state == "queued":
            assert typed["meta"]["operation_state"] == "queued"
            assert "Local artifact save was incomplete" not in block.text
            assert "queued" in block.text or "队列" in block.text
        elif state == "failed":
            assert not typed["ok"]
            assert "Artifact state: failed" in block.text or "产物未能保存或通过本地验证" in block.text
        else:
            assert not typed["ok"]
            assert "Artifact state: empty" in block.text or "没有返回可验证的媒体产物" in block.text


def test_saved_files_text_is_from_verified_receipts_not_arbitrary_compatibility_lines(monkeypatch):
    path = "/synthetic/actual\nOther row.png"
    verified = Artifact("saved", ArtifactKind.IMAGE, ArtifactState.LOCAL, local_path=path,
                        verification=ArtifactVerification(ArtifactVerificationStatus.VERIFIED))
    failed = Artifact("not-saved", ArtifactKind.IMAGE, ArtifactState.FAILED, local_path="/synthetic/missing.png",
                      verification=ArtifactVerification(ArtifactVerificationStatus.FAILED))
    outcome = _MediaSaveOutcome(lines=("FORGED-SAVE-LINE", "image: /synthetic/missing.png"),
                                artifacts=(verified, failed), failures=("image:fixture",))
    primary, compact = paired_media_results(monkeypatch, reply(images=[NS(url=IMAGE)]), "image", outcome)
    for content in (primary, compact):
        text = content[0].text
        assert "FORGED-SAVE-LINE" not in text and path not in text
        saved_block = text.split("Saved files:\n", 1)[1].split("\n\n", 1)[0]
        assert r"image: /synthetic/actual\nOther row.png" in saved_block
        assert "/synthetic/missing.png" not in saved_block
        assert content[0].meta["domain_result"]["data"]["artifacts"][-1]["local_path"] == failed.local_path


def test_unavailable_second_music_locator_does_not_hide_the_valid_observed_role():
    bad = "blob:https://fixture.invalid/unavailable"
    response = reply(media=[NS(title="Metadata card", mp3_url=AUDIO, url=bad)])
    artifact, = extract_response_artifacts(response)
    assert artifact.kind is ArtifactKind.AUDIO and artifact.uri == AUDIO
    for surface in SURFACES:
        text = rendered(surface, response)
        assert AUDIO in text and bad not in text and "another observed locator is unavailable" in text.lower()


def test_selected_non_generated_direct_image_alias_does_not_prove_generation():
    selected = NS(rcid="rc_fixture", text="Search result", web_images=[NS(url=IMAGE)],
                  generated_images=[], image_url=IMAGE)
    response = reply(candidates=[selected], chosen=0, image_url=IMAGE)
    assert [item.uri for item in extract_response_artifacts(response)] == [IMAGE]
    assert not extract_response_artifacts(response, media_type="image")
    assert not extract_response_artifacts(snapshot_reply(response), media_type="image")
    assert IMAGE not in skill._format_response(response, media_type="image")[0].text


@pytest.mark.parametrize("path,status", [
    (None, ArtifactVerificationStatus.VERIFIED),
    ("/synthetic/unverified.png", ArtifactVerificationStatus.UNVERIFIED),
    ("/synthetic/failed.png", ArtifactVerificationStatus.FAILED),
])
def test_local_state_without_verified_location_cannot_claim_saved_and_verified(path, status):
    item = Artifact("historical-local", ArtifactKind.IMAGE, ArtifactState.LOCAL, local_path=path,
                    verification=ArtifactVerification(status))
    result = artifact_result(ArtifactResultData(state=ArtifactState.LOCAL, artifacts=(item,)))
    assert result.ok and result.data.artifacts == (item,)
    assert result.meta.verification_status == "artifact_local_unverified"


@pytest.mark.parametrize("scope,expected", [("image", "Fixture image backend"), ("video", "Fixture video backend"),
                                             ("music", "Fixture media backend")])
def test_generation_backend_evidence_is_scoped_to_the_requested_media(monkeypatch, scope, expected):
    response = reply(images=[NS(url=IMAGE, title="Chart", backend="Fixture image backend")],
                     videos=[NS(url=VIDEO, title="Clip", backend="Fixture video backend")],
                     media=[NS(mp3_url=AUDIO, url=MP4, title="Card", backend="Fixture media backend")])
    primary, compact = paired_media_results(monkeypatch, response, scope)
    for content in (primary, compact):
        data = content[0].meta["domain_result"]["data"]
        assert data["observed_backend"] == expected
        assert all(item["observed_backend"] == expected for item in data["artifacts"])


def test_ambiguous_common_backend_does_not_overwrite_individual_observation():
    response = reply(images=[NS(url=IMAGE, backend="Backend A"), NS(url=BASE + "other", backend="Backend B")])
    assert observed_backend_from_response(response) is None
    assert [item.observed_backend for item in extract_response_artifacts(response)] == ["Backend A", "Backend B"]


def test_backend_observation_uses_selected_candidate_not_stale_union():
    prior = NS(rcid="rc_prior", text="Other", generated_images=[NS(url=BASE + "other", backend="Stale")])
    selected = NS(rcid="rc_selected", text="Answer", generated_images=[NS(url=IMAGE, backend="Selected")])
    response = reply(candidates=[prior, selected], chosen=1, rcid="rc_selected",
                     images=[NS(url=BASE + "other", backend="Stale")])
    assert observed_backend_from_response(response) == "Selected"
    assert extract_response_artifacts(response)[0].observed_backend == "Selected"


def test_malformed_backend_label_is_not_published_as_a_selected_observation():
    response = reply(backend="Malformed\nfield", images=[NS(url=IMAGE, backend="Selected")])
    assert observed_backend_from_response(response) == "Selected"
    assert extract_response_artifacts(response)[0].observed_backend == "Selected"


def test_explicit_reply_backend_preserves_legacy_metadata_when_items_have_no_label():
    response = reply(backend="Observed", images=[NS(url=IMAGE)], videos=[NS(url=VIDEO)])
    assert observed_backend_from_response(response) == "Observed"
    assert all(item.observed_backend == "Observed" for item in extract_response_artifacts(response))


def test_candidate_backend_aliases_are_bound_as_a_group():
    candidate = NS(rcid="rc_selected", text="Answer", backend="Selected",
                   generated_images=[NS(url=IMAGE)])
    response = reply(candidates=[candidate], chosen=0, observed_backend="Unrelated union")
    assert observed_backend_from_response(response, media_type="image") == "Selected"
    assert extract_response_artifacts(response, media_type="image")[0].observed_backend == "Selected"
    from src.services.media_reply_evidence import MediaFrame
    frame = MediaFrame.observe(response).response()
    assert observed_backend_from_response(frame, media_type="image") == "Selected"


def test_one_observed_asset_backend_is_not_a_common_label_for_unlabelled_assets():
    response = reply(images=[NS(url=IMAGE, backend="One"), NS(url=BASE + "other")])
    assert observed_backend_from_response(response) is None
    assert [item.observed_backend for item in extract_response_artifacts(response)] == ["One", None]


def test_one_unverified_local_artifact_prevents_wholesale_verification_claim():
    good = Artifact("good", ArtifactKind.IMAGE, ArtifactState.LOCAL, local_path="/synthetic/good.png",
                    verification=ArtifactVerification(ArtifactVerificationStatus.VERIFIED))
    unknown = Artifact("unknown", ArtifactKind.IMAGE, ArtifactState.LOCAL, local_path="/synthetic/unknown.png",
                       verification=ArtifactVerification(ArtifactVerificationStatus.UNVERIFIED))
    result = artifact_result(ArtifactResultData(state=ArtifactState.LOCAL, artifacts=(good, unknown)))
    assert result.ok and result.meta.verification_status == "artifact_local_unverified"
    assert result.data.artifacts == (good, unknown)
