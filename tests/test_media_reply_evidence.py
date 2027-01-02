"""Account and exact selected-turn evidence for synthetic media observations."""

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from gemini_webapi.types import Candidate, ModelOutput
from gemini_webapi.types.image import GeneratedImage
from gemini_webapi.types.video import GeneratedMedia, GeneratedVideo

from gemini_web_core.domain.operations import LongOperationData, OperationReadData
from src.domain import Artifact, ArtifactKind, ArtifactState, CleanupObservation, CleanupState, DomainResult, OperationState
from src.services import media_jobs, native_media_generation as native
from src.services.media_generation import generate_media_response
from src.services.music_recovery import fetch_music_media_from_chat, MusicReadbackUnverified
from src.services.native_media_inline import submit_and_wait_native_media
from tests.test_native_media_generation import setup, ready, generate, driver, CID, RID, RCID  # noqa: F401
from src.infrastructure.native_media_browser import NativeMediaObservation

OTHER = "c_fedcba9876543210"
ORIGINAL_URL = "https://synthetic.invalid/original.png"
OTHER_URL = "https://synthetic.invalid/unrelated.png"
OWNER = "synthetic-r30-original"
FOREIGN_OWNER = "synthetic-r30-foreign"


@pytest.fixture(autouse=True)
def owner(monkeypatch):
    monkeypatch.setenv("GEMINI_PSID", OWNER)
    monkeypatch.setenv("GEMINI_WEB_MEDIA_TRANSPORT", "sdk")


def frame(*, cid=CID, rid=RID, rcid=RCID, asset=None, kind="image"):
    return ModelOutput(metadata=[cid, rid], candidates=[Candidate(rcid=rcid, text="fixture",
        generated_images=[asset] if asset is not None and kind == "image" else [],
        generated_media=[asset] if asset is not None and kind == "music" else [],
        generated_videos=[asset] if asset is not None and kind == "video" else [])])


def collect(stream, *, schedule=None, checkpoint=None):
    schedule = schedule or Mock(return_value=CleanupObservation(state=CleanupState.PENDING, upstream_chat_id=CID))
    return asyncio.run(generate_media_response(SimpleNamespace(generate_content_stream=stream),
                       arguments={}, schedule_cleanup=schedule, retain_chat=False, delete_after_seconds=None,
                       source="synthetic-media", checkpoint=checkpoint))


@pytest.mark.parametrize("kind,collection,asset", [
    ("image", "images", GeneratedImage(url=OTHER_URL)),
    ("music", "media", GeneratedMedia(mp3_url=OTHER_URL, url="")),
    ("video", "videos", GeneratedVideo(url=OTHER_URL)),
])
def test_reused_earlier_sdk_object_cannot_promote_another_turn_asset(kind, collection, asset):
    old = frame(rid="r_old", rcid="rc_old", asset=asset, kind=kind)

    async def stream(**_kwargs):
        yield old
        old.metadata[1] = RID
        old.candidates[0].rcid = RCID  # Reused DTO, not a new observation.
        yield frame()

    response = collect(stream)
    assert list(getattr(response, collection)) == []
    assert response.rcid == RCID


@pytest.mark.parametrize("kind,collection,asset", [
    ("image", "images", GeneratedImage(url=ORIGINAL_URL)),
    ("music", "media", GeneratedMedia(mp3_url=ORIGINAL_URL, url="")),
    ("video", "videos", GeneratedVideo(url=ORIGINAL_URL)),
])
def test_sdk_asset_routing_and_url_are_snapshotted_at_observation(kind, collection, asset):
    attr = "mp3_url" if kind == "music" else "url"

    async def stream(**_kwargs):
        yield frame(asset=asset, kind=kind)
        setattr(asset, attr, OTHER_URL)
        asset.rid = "r_other"
        yield frame()

    response = collect(stream)
    result, = getattr(response, collection)
    assert getattr(result, attr) == ORIGINAL_URL and result.rid != "r_other"


def test_terminal_missing_metadata_recovers_only_a_unique_previously_observed_candidate():
    asset = GeneratedImage(url=ORIGINAL_URL)

    async def stream(**_kwargs):
        yield frame(asset=asset)
        output = frame()
        output.metadata.clear()
        yield output

    response = collect(stream)
    assert response.metadata[:2] == [CID, RID] and response.rcid == RCID
    assert [item.url for item in response.images] == [ORIGINAL_URL]


@pytest.mark.parametrize("failure", ["wrong_asset_cid", "wrong_asset_rid", "wrong_asset_rcid",
                                     "ambiguous_selected", "wrong_explicit_cid"])
def test_conflicting_candidate_or_asset_identity_cannot_publish_media(failure):
    asset = GeneratedImage(url=OTHER_URL)
    response = frame(asset=asset)
    if failure == "wrong_asset_cid":
        asset.cid = OTHER
    elif failure == "wrong_asset_rid":
        asset.rid = "r_other"
    elif failure == "wrong_asset_rcid":
        asset.rcid = "rc_other"
    elif failure == "ambiguous_selected":
        response.candidates.append(Candidate(rcid=RCID, text="duplicate"))
    else:
        response = SimpleNamespace(cid=OTHER, metadata=[CID, RID], rcid=RCID, candidates=response.candidates,
                                   chosen=0, images=[asset], text="")
    schedule = Mock(return_value=CleanupObservation(state=CleanupState.PENDING, upstream_chat_id=CID))

    async def stream(**_kwargs):
        yield response

    try:
        result = collect(stream, schedule=schedule)
    except RuntimeError:
        pass
    else:
        assert not result.images
    if failure == "wrong_explicit_cid":
        assert not schedule.called


@pytest.mark.parametrize("change", ["another_chat", "another_account"])
def test_generation_never_schedules_or_publishes_a_second_untrusted_chat(monkeypatch, change):
    scheduled = []
    checkpoints = []

    def schedule(response, **kwargs):
        scheduled.append(response.metadata[0])
        return CleanupObservation(state=CleanupState.PENDING, upstream_chat_id=response.metadata[0])

    async def stream(**_kwargs):
        yield frame()
        if change == "another_account":
            monkeypatch.setenv("GEMINI_PSID", FOREIGN_OWNER)
        yield frame(cid=OTHER, asset=GeneratedImage(url=OTHER_URL))

    with pytest.raises(RuntimeError):
        collect(stream, schedule=schedule, checkpoint=checkpoints.append)
    assert scheduled == [CID]
    assert all(getattr(item, "cid", None) in (None, CID) and item.metadata[0] == CID for item in checkpoints)


@pytest.mark.parametrize("failure", ["foreign_history", "duplicate_turn", "duplicate_candidate", "wrong_metadata",
                                     "wrong_explicit_cid", "wrong_asset"])
@pytest.mark.parametrize("recover_missing", [False, True])
def test_media_history_cannot_credit_ambiguous_or_foreign_response(failure, recover_missing):
    response = frame(asset=GeneratedImage(url=OTHER_URL))
    history = SimpleNamespace(cid=CID, turns=[SimpleNamespace(role="model", model_output=response)])
    if failure == "foreign_history":
        history.cid = OTHER
    elif failure == "duplicate_turn":
        history.turns.append(SimpleNamespace(role="model", model_output=frame()))
    elif failure == "duplicate_candidate":
        response.candidates.append(Candidate(rcid=RCID, text="duplicate"))
    elif failure == "wrong_metadata":
        response.metadata.append("rc_unknown")
    elif failure == "wrong_explicit_cid":
        history.turns[0].model_output = SimpleNamespace(cid=OTHER, metadata=[CID, RID], rcid=RCID,
                                                       candidates=response.candidates, chosen=0)
    else:
        response.candidates[0].generated_images[0].rid = "r_other"
    found = (media_jobs._recover_exact_chat_response(history, CID, RID) if recover_missing else
             media_jobs._matching_response(history, CID, RID, RCID))
    assert found is None


def test_explicit_recovery_selects_requested_candidate_not_first_candidate_metadata():
    actual = GeneratedImage(url=ORIGINAL_URL, cid=CID, rid=RID, rcid=RCID)
    response = ModelOutput(metadata=[CID, RID, "rc_first"], candidates=[
        Candidate(rcid="rc_first", text="first", generated_images=[GeneratedImage(url=OTHER_URL)]),
        Candidate(rcid=RCID, text="requested", generated_images=[actual]),
    ])
    found = media_jobs._matching_response(SimpleNamespace(cid=CID, turns=[
        SimpleNamespace(role="model", model_output=response)]), CID, RID, RCID)
    assert found is not None and found.rcid == RCID and found.text == "requested"
    assert [item.url for item in found.images] == [ORIGINAL_URL]
    assert len(found.metadata) < 3 or found.metadata[2] in ("", RCID)


@pytest.mark.parametrize("phase", ["callback", "terminal"])
def test_native_generation_rejects_second_conversation_without_checkpointing_it(setup, monkeypatch, phase):  # noqa: F811
    client, _ = setup
    events = []

    async def browser(kind, prompt, model_label, cookies, *, on_chat, account_matches):
        await on_chat(CID)
        if phase == "callback":
            await on_chat(OTHER)
        observation = ready()
        return NativeMediaObservation(observation.state, OTHER, True, observation.media, submitted=True)

    monkeypatch.setattr(native, "run_native_media_browser", browser)
    with pytest.raises(native.NativeMediaGenerationError) as error:
        asyncio.run(generate(client, observe=events.append))
    assert error.value.submitted and error.value.chat_id == CID
    assert events and all(item.metadata[0] == CID for item in events)


@pytest.mark.parametrize("failure", ["foreign_url", "wrong_kind", "missing_blob", "bad_size"])
def test_native_result_asset_must_retain_browser_validated_kind_url_and_bytes(setup, monkeypatch, failure):  # noqa: F811
    client, _ = setup
    observation = ready()
    asset = dict(observation.media[0])
    if failure == "foreign_url":
        asset["url"] = "https://synthetic.invalid/not-a-gemini-media.png"
    elif failure == "wrong_kind":
        asset["kind"] = "video"
    elif failure == "missing_blob":
        asset["content"] = None
    else:
        asset["byte_size"] = len(asset["content"]) + 1
    driver(monkeypatch, NativeMediaObservation("ready", CID, True, (asset,), submitted=True))
    with pytest.raises(native.NativeMediaGenerationError) as error:
        asyncio.run(generate(client))
    assert error.value.submitted and error.value.chat_id == CID


@pytest.mark.parametrize("change", ["foreign_history", "jar_switch", "account_switch"])
def test_native_recovery_helper_fences_exact_history_and_current_client(setup, monkeypatch, change):  # noqa: F811
    client, history = setup
    seen = []

    async def read(_cid, **kwargs):
        assert _cid == CID and kwargs.get("limit") == 10
        if change == "foreign_history":
            history.cid = OTHER
        elif change == "jar_switch":
            client.cookies["__Secure-1PSID"] = FOREIGN_OWNER
        else:
            monkeypatch.setenv("GEMINI_PSID", FOREIGN_OWNER)
        return history

    monkeypatch.setattr(type(client), "read_chat", AsyncMock(side_effect=read))
    try:
        result = asyncio.run(native.read_native_media_response(client, CID, "music", observe=seen.append))
    except (PermissionError, native.NativeMediaGenerationError):
        result = None
    assert result is None and seen == []


@pytest.mark.parametrize("strict", [False, True])
@pytest.mark.parametrize("failure", ["http", "duplicate_envelope", "account_switch", "wrong_rid"])
def test_music_card_readback_requires_accepted_exact_observation(monkeypatch, strict, failure):
    from tests.test_music_recovery import _strict_music_turn
    from tests.test_music_recovery import _strict_music_client

    title = "track.mp3"
    cards = [[None, [None, 4, title, None, None, None, None, ["thumb", "https://synthetic.invalid/track.mp3"]]]]
    turn = _strict_music_turn(rid=RID, rcid=RCID, cards=cards)
    if failure == "wrong_rid":
        turn[0][1] = "r_unrelated"
    client = _strict_music_client([[turn]])
    original = client._batch_execute
    async def reply(*args, **kwargs):
        response = await original(*args, **kwargs)
        response.status_code = 503 if failure == "http" else 200
        if failure == "duplicate_envelope":
            response.text = json.dumps(json.loads(response.text) * 2)
        if failure == "account_switch":
            monkeypatch.setenv("GEMINI_PSID", FOREIGN_OWNER)
        return response
    client._batch_execute = reply
    try:
        media = asyncio.run(fetch_music_media_from_chat(client, CID, rid=RID, rcid=RCID, strict=strict))
    except MusicReadbackUnverified:
        media = []
    assert not media


@pytest.mark.parametrize("state", ["local", "wait_elapsed"])
def test_native_inline_never_accepts_another_operation_receipt(monkeypatch, state):
    from src.services import background, native_media_inline
    handle = "op_" + "a" * 32
    foreign = "op_" + "b" * 32
    accepted = LongOperationData("gemini_generate_music", OperationState.QUEUED, operation_id=handle,
                                continuation_possible=True, media_type="music")
    monkeypatch.setattr(background, "submit_media", AsyncMock(return_value=DomainResult.success(accepted)))
    artifact = Artifact(id="foreign_artifact", kind=ArtifactKind.AUDIO, state=ArtifactState.LOCAL,
                        local_path="/tmp/foreign-private-audio.wav")
    wrong = OperationReadData(foreign, "gemini_generate_music", OperationState.COMPLETED, False, False,
                              state, media_type="music", artifact_state=ArtifactState.LOCAL, artifacts=(artifact,))
    after = OperationReadData(handle, "gemini_generate_music", OperationState.PARTIAL, True, False, "not_observed",
                              media_type="music")
    read = AsyncMock(side_effect=[DomainResult.success(wrong), DomainResult.success(after)])
    monkeypatch.setattr(native_media_inline.OperationService, "get_result", read)
    result = asyncio.run(submit_and_wait_native_media({"media_type": "music"}, operation="gemini_generate_music"))
    assert not result.ok and result.data.operation_id == handle
    assert "foreign-private-audio" not in str(result.to_dict())
    read.assert_awaited_once()


def test_storage_never_saves_captured_media_under_a_later_account(monkeypatch, tmp_path):
    from src.services.media_storage import _save_generated_media
    asset = GeneratedImage(url=ORIGINAL_URL)

    async def stream(**_kwargs):
        yield frame(asset=asset)

    response = collect(stream)
    save = AsyncMock(return_value=None)
    monkeypatch.setattr(GeneratedImage, "save", save)
    monkeypatch.setenv("GEMINI_PSID", FOREIGN_OWNER)
    result = asyncio.run(_save_generated_media(
        response, media_type="image", output_dir=str(tmp_path), filename="fixture",
        prompt="synthetic", requested_model="flash", request_model="flash", effective_backend="image",
        observed_backend=None, source_chat_id=CID,
    ))
    assert not result.artifacts and "media_owner_changed" in result.failures
    save.assert_not_awaited()


def test_recovery_uses_actual_client_selected_by_initialization(monkeypatch, tmp_path):
    from gemini_web_core import client_wrapper as wrapper
    from tests.test_media_jobs import Store, _record
    record = _record()
    record.upstream_chat_id, record.upstream_response_id, record.upstream_candidate_id = CID, RID, RCID
    history = SimpleNamespace(cid=CID, turns=[SimpleNamespace(role="model", model_output=frame())])
    previous = SimpleNamespace(read_chat=AsyncMock(return_value=None))
    current = SimpleNamespace(read_chat=AsyncMock(return_value=history))
    selected = [previous]

    async def initialize():
        selected[0] = current

    monkeypatch.setattr(wrapper, "initialize_client", initialize)
    monkeypatch.setattr(wrapper, "get_gemini_client", lambda: selected[0])
    store = Store()
    store.path = tmp_path / "operations.sqlite"
    save = AsyncMock()
    monkeypatch.setattr(media_jobs, "_save_response", save)
    asyncio.run(media_jobs.recover_media_job(record, store=store, worker_token="worker"))
    previous.read_chat.assert_not_awaited()
    current.read_chat.assert_awaited_once_with(CID, limit=10)
    save.assert_awaited_once()
    assert save.await_args.args[0] is current


@pytest.mark.parametrize("surface", ["primary", "compact"])
def test_inline_media_account_switch_during_save_never_exposes_old_locator_or_finalizes(monkeypatch, surface):
    from src import skill_server
    from src.adapters.mcp_sdk import MCPServer
    from src.onboarding import domain_result_from_call
    from src.services.media_storage import _MediaSaveOutcome
    from src.tools import media as media_tools

    async def stream(**kwargs):
        yield frame(asset=GeneratedImage(url=ORIGINAL_URL))

    client = SimpleNamespace(generate_content_stream=stream)
    adapter = media_tools if surface == "primary" else skill_server
    monkeypatch.setattr(adapter, "get_gemini_client", lambda: client)
    monkeypatch.setattr(adapter, "initialize_client", AsyncMock())
    monkeypatch.setattr(adapter, "cleanup_due_remote_chats", AsyncMock())
    schedule = Mock(return_value=CleanupObservation(state=CleanupState.RETAINED, upstream_chat_id=CID))
    finalize = AsyncMock()
    monkeypatch.setattr(adapter, "schedule_remote_chat_cleanup_from_response", schedule)
    monkeypatch.setattr(adapter, "finalize_remote_chat_cleanup_from_response", finalize)

    async def save(*_args, **_kwargs):
        monkeypatch.setenv("GEMINI_PSID", FOREIGN_OWNER)
        return _MediaSaveOutcome()

    monkeypatch.setattr(adapter, "_save_generated_media", save)

    async def run():
        if surface == "compact":
            return await skill_server.create(prompt="synthetic", type="image", background=False)
        server = MCPServer("synthetic-media-account")
        media_tools.register_media_tools(server)
        return (await server.call_tool("gemini_generate_media", {
            "prompt": "synthetic", "media_type": "image", "background": False,
        })).content

    payload = domain_result_from_call(SimpleNamespace(content=asyncio.run(run()), structured_content=None))
    assert not payload["ok"]
    assert CID not in str(payload) and ORIGINAL_URL not in str(payload)
    finalize.assert_not_awaited()
    schedule.assert_called_once()


def test_unidentified_final_heartbeat_cannot_discard_earlier_observed_assets_and_authorize_cleanup():
    asset = GeneratedImage(url=ORIGINAL_URL)

    async def stream(**_kwargs):
        yield frame(asset=asset)
        yield SimpleNamespace(metadata=[CID], text="done", images=[], videos=[], media=[])

    schedule = Mock(return_value=CleanupObservation(state=CleanupState.PENDING, upstream_chat_id=CID))
    with pytest.raises(RuntimeError):
        collect(stream, schedule=schedule)
    # The original in-progress cleanup registration remains protected.
    schedule.assert_called_once()
    assert schedule.call_args.kwargs["retain_chat"] is True
