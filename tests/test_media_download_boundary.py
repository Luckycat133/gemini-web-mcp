"""Download authority regressions using real SDK savers and local synthetic files."""

from __future__ import annotations

import asyncio
import io
import sys
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from curl_cffi.requests import AsyncSession
from curl_cffi.requests.exceptions import HTTPError
from gemini_webapi.types.image import GeneratedImage
from gemini_webapi.types.video import GeneratedMedia, GeneratedVideo
from PIL import Image

from gemini_web_core.infrastructure.account_identity import current_account_key
from gemini_web_core.infrastructure.operation_store import OperationStore
from src.domain import ArtifactKind, ArtifactState, CleanupObservation, CleanupState
from src.services import media_jobs, media_storage
from src.services.artifacts import extract_response_artifacts, merge_artifacts
from src.services.media_reply_evidence import MediaFrame

OWNER = "synthetic-r31-download-owner"
FOREIGN = "synthetic-r31-other-owner"
ORIGINAL = "https://fixture.invalid/observed"
THUMBNAIL = "https://fixture.invalid/thumb"
CID, RID, RCID = "c_fixture", "r_fixture", "rc_fixture"
MP4 = b"\x00\x00\x00\x18ftypisom" + b"\0" * 12
MP3 = b"\xff\xfb\x90\x64" + b"\0" * 16


@pytest.fixture(autouse=True)
def isolated_account(tmp_path, monkeypatch):
    monkeypatch.setenv("GEMINI_PSID", OWNER)
    monkeypatch.setenv("GEMINI_OPERATION_DB_PATH", str(tmp_path / "operations.sqlite"))
    monkeypatch.setenv("GEMINI_CLEANUP_DB_PATH", str(tmp_path / "cleanup.sqlite"))
    monkeypatch.setenv("GEMINI_BROWSER_AUTO_LOAD", "false")
    monkeypatch.setenv("GEMINI_AUTO_REFRESH", "false")
    monkeypatch.setenv("GEMINI_WEB_MEDIA_TRANSPORT", "sdk")


def image_bytes(fmt="PNG", *, animated=False):
    buffer = io.BytesIO()
    image = Image.new("RGB", (3, 2), "red")
    if animated:
        image.save(buffer, format=fmt, save_all=True, append_images=[Image.new("RGB", (3, 2), "blue")],
                   duration=100, loop=0)
    else:
        image.save(buffer, format=fmt)
    return buffer.getvalue()


def response(asset, kind="image"):
    return SimpleNamespace(metadata=[CID, RID, RCID], rcid=RCID, text="synthetic",
                           images=[asset] if kind == "image" else [],
                           videos=[asset] if kind == "video" else [],
                           media=[asset] if kind == "music" else [],
                           _mcp_media_owner=current_account_key())


async def save(tmp_path, asset, kind="image", *, complete=False, output=None, **kwargs):
    reply = output or response(asset, kind)
    return await media_storage._save_generated_media(
        reply, media_type=kind, output_dir=str(tmp_path / "output"), filename="result",
        prompt="", requested_model="flash", request_model="flash", effective_backend="fixture",
        observed_backend=None, source_chat_id=CID, require_complete=complete,
        track_probe=lambda path: frozenset({"audio" if str(path).endswith(".mp3") else "video"}),
        duration_probe=lambda _path: None, **kwargs,
    )


@pytest.mark.parametrize("mode", ["direct", "captured"])
def test_actual_sdk_fullsize_save_keeps_original_locator_and_response_immutable(tmp_path, mode):
    async def run():
        async with AsyncSession(cookies={"__Secure-1PSID": OWNER}) as transport:
            # Real GeneratedImage.save/_perform_save appends a full-size suffix;
            # only its transport GET is synthetic.
            transport.get = AsyncMock(return_value=SimpleNamespace(status_code=200, content=image_bytes()))
            asset = GeneratedImage(url=ORIGINAL, cid=CID, rid=RID, rcid=RCID, client=transport)
            reply = response(asset)
            if mode == "captured":
                reply = MediaFrame.observe(reply).response()
            before = extract_response_artifacts(reply, media_type="image")
            result = await save(tmp_path, asset, output=reply)
            assert not result.failures
            assert transport.get.await_args.args[0] == ORIGINAL + "=s2048-rj"
            local, = result.artifacts
            assert local.uri == ORIGINAL and local.id == before[0].id
            assert merge_artifacts(before, result.artifacts) == result.artifacts
            assert Path(local.local_path).read_bytes() == image_bytes()
            assert asset.url == ORIGINAL and reply.images[0].url == ORIGINAL
    asyncio.run(run())


@pytest.mark.parametrize("branch", ["global_memory", "browser"])
@pytest.mark.parametrize("status", [400, 401, 403])
def test_sdk_http_failure_never_enables_old_cookie_or_direct_http_fallback(tmp_path, monkeypatch, branch, status):
    """Simulate old core exports too, without reading credentials or networking."""
    from curl_cffi import requests
    from gemini_web_core import client_manager, cookie_manager
    from gemini_web_core.cookie_types import gemini_cookie_jar

    extra = Mock(return_value={"__Secure-1PSID": FOREIGN} if branch == "global_memory" else {})
    browser_enabled = Mock(return_value=branch == "browser")
    chrome = Mock(return_value={})
    keychain = Mock(return_value=nullcontext())
    fake_browser = SimpleNamespace(chrome=chrome)
    monkeypatch.setattr(client_manager, "get_extra_cookies", extra)
    monkeypatch.setattr(client_manager, "browser_cookie_auto_load_enabled", browser_enabled)
    monkeypatch.setattr(client_manager, "get_configured_proxy", lambda: None)
    # The older supported core did export these symbols. No real functions
    # or browser paths are used in this adversarial compatibility fixture.
    monkeypatch.setattr(cookie_manager, "_bounded_macos_keychain_reader", keychain, raising=False)
    monkeypatch.setattr(cookie_manager, "gemini_cookie_jar", gemini_cookie_jar)
    fake_base = tmp_path / "synthetic-browser"
    (fake_base / "Default" / "Network").mkdir(parents=True)
    (fake_base / "Default" / "Network" / "Cookies").write_bytes(b"not a credential database")
    monkeypatch.setattr(cookie_manager.CookieManager, "_chrome_base_path", lambda: fake_base, raising=False)
    monkeypatch.setitem(sys.modules, "browser_cookie3", fake_browser)
    monkeypatch.delenv("GEMINI_BROWSER_COOKIE_PROFILE", raising=False)
    downloaded = SimpleNamespace(status_code=200, content=image_bytes())

    class SyntheticSession:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return None

        async def get(self, *_args, **_kwargs):
            return downloaded

    direct = Mock(side_effect=lambda **_kwargs: SyntheticSession())
    monkeypatch.setattr(requests, "AsyncSession", direct)
    # This Google-shaped host only exercises the old branch's host check.
    saver = AsyncMock(side_effect=HTTPError(f"synthetic HTTP {status}; never retry with another identity"))
    asset = SimpleNamespace(url="https://lh3.googleusercontent.com/fixture", save=saver)
    result = asyncio.run(save(tmp_path, asset))
    assert not result.artifacts and result.failures == ("HTTPError:save",)
    saver.assert_awaited_once()
    extra.assert_not_called()
    browser_enabled.assert_not_called()
    keychain.assert_not_called()
    chrome.assert_not_called()
    direct.assert_not_called()
    assert not (tmp_path / "output").exists() or not list((tmp_path / "output").iterdir())


@pytest.mark.parametrize("drift", ["before", "during", "client_ref", "missing_psid"])
def test_sdk_saver_never_publishes_for_drifted_attached_transport(tmp_path, drift):
    async def run():
        async with AsyncSession(cookies={"__Secure-1PSID": OWNER}) as transport:
            ref = SimpleNamespace(cookies={"__Secure-1PSID": OWNER})
            asset = GeneratedImage(url=ORIGINAL, client=transport, client_ref=ref)
            reply = response(asset)
            calls = []

            async def get(url, **_kwargs):
                calls.append(url)
                if drift == "during":
                    transport.cookies.set("__Secure-1PSID", FOREIGN)
                return SimpleNamespace(status_code=200, content=image_bytes())

            transport.get = get
            if drift == "before":
                transport.cookies.set("__Secure-1PSID", FOREIGN)
            if drift == "client_ref":
                ref.cookies["__Secure-1PSID"] = FOREIGN
            if drift == "missing_psid":
                transport.cookies.clear()
            result = await save(tmp_path, asset, output=reply)
            assert not result.artifacts and result.failures
            assert len(calls) == int(drift == "during")
            assert not (tmp_path / "output").exists() or not list((tmp_path / "output").iterdir())
    asyncio.run(run())


@pytest.mark.parametrize("kind,labels", [
    ("image", ("thumbnail",)),
    ("image", ("metadata",)),
    ("image", ("image", "png")),
    ("image", ("image", "IMAGE")),
    ("video", ("unrecognized",)),
    ("video", ("audio",)),
    ("video", ("video", "mp4")),
    ("music", ("audio", "mp3")),
])
def test_unrecognized_or_ambiguous_save_roles_cannot_publish_kind(tmp_path, kind, labels):
    class Media:
        url = ORIGINAL if kind != "music" else ""
        mp3_url = ORIGINAL if kind == "music" else ""

        async def save(self, *, path, filename, **_kwargs):
            result = {}
            for i, label in enumerate(labels):
                target = Path(path) / f"fixture-{i}"
                target.write_bytes(image_bytes() if kind == "image" else MP4 if kind == "video" else MP3)
                result[label] = str(target)
            return result

    result = asyncio.run(save(tmp_path, Media(), kind))
    assert result.failures and not result.artifacts
    assert not (tmp_path / "output").exists() or not list((tmp_path / "output").iterdir())


def test_non_string_return_key_cannot_be_coerced_into_verified_image(tmp_path):
    class NotAnImageKey:
        def __str__(self):
            return "image"

    class Media:
        url = ORIGINAL

        async def save(self, *, path, filename, **_kwargs):
            target = Path(path) / filename
            target.write_bytes(image_bytes())
            return {NotAnImageKey(): str(target)}

    result = asyncio.run(save(tmp_path, Media()))
    assert result.failures and not result.artifacts
    assert not (tmp_path / "output").exists() or not list((tmp_path / "output").iterdir())


@pytest.mark.parametrize("kind", ["video", "music"])
@pytest.mark.parametrize("body", [b"<html>not an image</html>", b"\xff\xd8\xff\xe0truncated"])
def test_preview_requires_independent_complete_image_decode(tmp_path, kind, body):
    class Media:
        url = ORIGINAL if kind == "video" else ""
        mp3_url = ORIGINAL if kind == "music" else ""
        thumbnail = THUMBNAIL
        mp3_thumbnail = THUMBNAIL

        async def save(self, *, path, filename, download_type=None, **_kwargs):
            role = download_type or "video"
            target = Path(path) / "preview.jpg"
            target.write_bytes(body)
            return {role: None, role + "_thumbnail": str(target)}

    result = asyncio.run(save(tmp_path, Media(), kind))
    assert result.failures and not result.artifacts
    assert not (tmp_path / "output").exists() or not list((tmp_path / "output").iterdir())


def test_aliased_primary_and_preview_return_cannot_publish_either_role(tmp_path):
    class Media:
        url = ORIGINAL
        thumbnail = THUMBNAIL

        async def save(self, *, path, filename, **_kwargs):
            target = Path(path) / filename
            target.write_bytes(MP4)
            return {"video": str(target), "video_thumbnail": str(target)}

    result = asyncio.run(save(tmp_path, Media(), "video"))
    assert result.failures and not result.artifacts
    assert not (tmp_path / "output").exists() or not list((tmp_path / "output").iterdir())


def test_video_endpoint_static_preview_uses_its_observed_stream_not_other_thumbnail(tmp_path):
    class Media:
        url = ORIGINAL
        thumbnail = THUMBNAIL

        async def save(self, *, path, filename, **_kwargs):
            target = Path(path) / filename
            target.write_bytes(image_bytes())
            return {"video": str(target)}

    result = asyncio.run(save(tmp_path, Media(), "video"))
    artifact, = result.artifacts
    assert result.failures and artifact.kind == ArtifactKind.IMAGE and artifact.uri == ORIGINAL
    assert "image_pixels_decoded" in artifact.verification.methods
    assert media_storage.classify_generated_media(response(Media(), "video"), result.artifacts,
                                                  "video", result.failures) == ArtifactState.FAILED


@pytest.mark.parametrize("kind", ["image", "video", "music"])
def test_background_failed_download_never_releases_protection_or_resubmits(tmp_path, monkeypatch, kind):
    from gemini_web_core import client_wrapper

    store = OperationStore()
    output_dir = tmp_path / "output"
    record, _ = store.create_or_get("op_boundary", "gemini_generate_media", media_type=kind,
                                    output_dir=str(output_dir), filename="result")
    assert store.claim_worker(record.operation_id, "worker")
    assert store.checkpoint_media(record.operation_id, worker_token="worker", chat_id=CID,
                                  response_id=RID, candidate_id=RCID)
    finalizer = AsyncMock(return_value=CleanupObservation(state=CleanupState.COMPLETED, upstream_chat_id=CID))
    monkeypatch.setattr(client_wrapper, "finalize_remote_chat_cleanup_from_response", finalizer)
    saver = AsyncMock(side_effect=HTTPError("HTTP 403 synthetic"))
    asset = SimpleNamespace(url=ORIGINAL if kind != "music" else "", mp3_url=ORIGINAL if kind == "music" else "",
                            save=saver)
    asyncio.run(media_jobs._save_response(object(), response(asset, kind), store.get(record.operation_id),
                                          store=store, token="worker"))
    saved = store.get(record.operation_id)
    assert saved.state == "partial" and saved.cleanup_protected
    assert (saved.upstream_chat_id, saved.upstream_response_id, saved.upstream_candidate_id) == (CID, RID, RCID)
    assert not store.get_media_artifacts(record.operation_id)
    finalizer.assert_not_awaited()
    saver.assert_awaited_once()
    assert not list(output_dir.iterdir())


@pytest.mark.parametrize("kind", ["video", "music"])
def test_valid_preview_remains_distinct_and_decoded(tmp_path, kind):
    class Media:
        url = ORIGINAL if kind == "video" else ""
        mp3_url = ORIGINAL if kind == "music" else ""
        thumbnail = THUMBNAIL
        mp3_thumbnail = THUMBNAIL

        async def save(self, *, path, filename, download_type=None, **_kwargs):
            role = download_type or "video"
            primary = Path(path) / filename
            preview = Path(path) / "preview.jpg"
            primary.write_bytes(MP4 if kind == "video" else MP3)
            preview.write_bytes(image_bytes("JPEG"))
            return {role: str(primary), role + "_thumbnail": str(preview)}

    result = asyncio.run(save(tmp_path, Media(), kind))
    assert not result.failures
    by_kind = {artifact.kind: artifact for artifact in result.artifacts}
    primary = by_kind[ArtifactKind.VIDEO if kind == "video" else ArtifactKind.AUDIO]
    preview = by_kind[ArtifactKind.IMAGE]
    assert (primary.uri, preview.uri) == (ORIGINAL, THUMBNAIL)
    assert "image_pixels_decoded" in preview.verification.methods
    assert Path(preview.local_path).read_bytes() == image_bytes("JPEG")


@pytest.mark.parametrize("kind", ["video", "music"])
def test_actual_sdk_stream_saver_retains_valid_primary_and_thumbnail(tmp_path, kind):
    async def run():
        async with AsyncSession(cookies={"__Secure-1PSID": OWNER}) as transport:
            async def get(url, **_kwargs):
                data = image_bytes("JPEG") if url == THUMBNAIL else MP4 if kind == "video" else MP3
                return SimpleNamespace(status_code=200, content=data, headers={"content-type": "image/jpeg"})

            transport.get = AsyncMock(side_effect=get)
            asset = (GeneratedVideo(url=ORIGINAL, thumbnail=THUMBNAIL, client=transport) if kind == "video"
                     else GeneratedMedia(url="", mp3_url=ORIGINAL, mp3_thumbnail=THUMBNAIL, client=transport))
            result = await save(tmp_path, asset, kind)
            assert not result.failures and len(result.artifacts) == 2
            assert {item.uri for item in result.artifacts} == {ORIGINAL, THUMBNAIL}
            assert {Path(item.local_path).read_bytes() for item in result.artifacts} == {
                image_bytes("JPEG"), MP4 if kind == "video" else MP3}
            assert {call.args[0] for call in transport.get.await_args_list} == {ORIGINAL, THUMBNAIL}
    asyncio.run(run())


def test_legacy_saver_locator_drift_cannot_claim_bytes_under_new_uri(tmp_path):
    class Media:
        url = ORIGINAL

        async def save(self, *, path, filename, **_kwargs):
            target = Path(path) / filename
            target.write_bytes(image_bytes())
            self.url = "https://fixture.invalid/unrelated"
            return str(target)

    result = asyncio.run(save(tmp_path, Media()))
    assert result.failures and not result.artifacts
    assert not list((tmp_path / "output").iterdir())


def test_old_preview_ledger_with_matching_hash_still_refuses_corrupt_image(tmp_path):
    from src.domain import Artifact

    store = OperationStore()
    root = tmp_path / "output"
    root.mkdir()
    path = root / "corrupt-preview.jpg"
    path.write_bytes(b"\xff\xd8\xff\xe0truncated preview")
    record, _ = store.create_or_get("op_preview", "gemini_generate_media", media_type="video",
                                    output_dir=str(root), filename="clip")
    assert store.claim_worker(record.operation_id, "worker")
    artifact = Artifact(id="legacy-preview", kind=ArtifactKind.IMAGE, state=ArtifactState.LOCAL,
                        local_path=str(path), mime_type="image/jpeg")
    assert store.save_media_artifacts(record.operation_id, (artifact,), worker_token="worker",
                                      artifact_state="local")
    with pytest.raises(ValueError):
        media_storage.read_verified_media_artifacts(store, store.get(record.operation_id))


def _inline_setup(monkeypatch, surface, client, *, initialize=None):
    from src import skill_server
    from src.tools import media as media_tools

    adapter = media_tools if surface == "primary" else skill_server
    monkeypatch.setattr(adapter, "get_gemini_client", client)
    monkeypatch.setattr(adapter, "initialize_client", initialize or AsyncMock())
    cleanup_due = AsyncMock()
    monkeypatch.setattr(adapter, "cleanup_due_remote_chats", cleanup_due)
    schedule = Mock(return_value=CleanupObservation(state=CleanupState.RETAINED, upstream_chat_id=CID))
    finalize = AsyncMock(return_value=CleanupObservation(state=CleanupState.RETAINED, upstream_chat_id=CID))
    monkeypatch.setattr(adapter, "schedule_remote_chat_cleanup_from_response", schedule)
    monkeypatch.setattr(adapter, "finalize_remote_chat_cleanup_from_response", finalize)
    return cleanup_due, finalize


async def _inline_call(tmp_path, surface):
    from src import skill_server
    from src.adapters.mcp_sdk import MCPServer
    from src.onboarding import domain_result_from_call
    from src.tools import media as media_tools

    args = {"prompt": "synthetic", "background": False, "output_dir": str(tmp_path / "output")}
    if surface == "primary":
        server = MCPServer("synthetic-r31-download")
        media_tools.register_media_tools(server)
        content = (await server.call_tool("gemini_generate_media", {**args, "media_type": "image"})).content
    elif surface == "compact":
        content = await skill_server.create(**args, type="image")
    else:
        source = tmp_path / "source.png"
        source.write_bytes(image_bytes())
        content = await skill_server.edit(**args, image_path=str(source))
    return domain_result_from_call(SimpleNamespace(content=content, structured_content=None))


@pytest.mark.parametrize("surface", ["primary", "compact", "edit"])
def test_inline_download_uses_client_selected_after_initialization(tmp_path, monkeypatch, surface):
    class Media:
        url = ORIGINAL

        async def save(self, *, path, filename, **_kwargs):
            target = Path(path) / filename
            target.write_bytes(image_bytes())
            return str(target)

    old = SimpleNamespace(generate_content=AsyncMock(return_value=response(Media())))
    new = SimpleNamespace(generate_content=AsyncMock(return_value=response(Media())))
    selected = [old]

    async def initialize():
        selected[0] = new

    cleanup_due, _finalize = _inline_setup(monkeypatch, surface, lambda: selected[0], initialize=initialize)
    result = asyncio.run(_inline_call(tmp_path, surface))
    assert result["ok"]
    old.generate_content.assert_not_awaited()
    new.generate_content.assert_awaited_once()
    cleanup_due.assert_awaited_once_with(new)


@pytest.mark.parametrize("surface", ["primary", "compact", "edit"])
def test_inline_initialized_client_drift_during_save_cannot_publish_file(tmp_path, monkeypatch, surface):
    class Media:
        url = ORIGINAL

        async def save(self, *, path, filename, **_kwargs):
            target = Path(path) / filename
            target.write_bytes(image_bytes())
            client.cookies["__Secure-1PSID"] = FOREIGN
            return str(target)

    client = SimpleNamespace(cookies={"__Secure-1PSID": OWNER}, generate_content=AsyncMock(return_value=response(Media())))
    _cleanup_due, finalize = _inline_setup(monkeypatch, surface, lambda: client)
    result = asyncio.run(_inline_call(tmp_path, surface))
    assert not result["ok"] and ORIGINAL not in str(result)
    finalize.assert_not_awaited()
    assert not list((tmp_path / "output").iterdir())


def test_background_initialized_client_drift_during_save_cannot_release_original_turn(tmp_path, monkeypatch):
    from gemini_web_core import client_wrapper

    class Media:
        url = ORIGINAL

        async def save(self, *, path, filename, **_kwargs):
            target = Path(path) / filename
            target.write_bytes(image_bytes())
            client.cookies["__Secure-1PSID"] = FOREIGN
            return str(target)

    client = SimpleNamespace(cookies={"__Secure-1PSID": OWNER})
    store = OperationStore()
    root = tmp_path / "output"
    record, _ = store.create_or_get("op_drift", "gemini_generate_media", media_type="image",
                                    output_dir=str(root), filename="result")
    assert store.claim_worker(record.operation_id, "worker")
    assert store.checkpoint_media(record.operation_id, worker_token="worker", chat_id=CID,
                                  response_id=RID, candidate_id=RCID)
    finalize = AsyncMock(return_value=CleanupObservation(state=CleanupState.COMPLETED, upstream_chat_id=CID))
    monkeypatch.setattr(client_wrapper, "finalize_remote_chat_cleanup_from_response", finalize)
    asyncio.run(media_jobs._save_response(client, response(Media()), store.get(record.operation_id),
                                          store=store, token="worker"))
    assert store.get(record.operation_id).cleanup_protected
    assert not store.get_media_artifacts(record.operation_id)
    assert not list(root.iterdir())
    finalize.assert_not_awaited()


def test_background_generation_uses_client_selected_by_initializer(tmp_path, monkeypatch):
    from gemini_web_core import client_wrapper

    class Media:
        url = ORIGINAL

        async def save(self, *, path, filename, **_kwargs):
            target = Path(path) / filename
            target.write_bytes(image_bytes())
            return str(target)

    old = SimpleNamespace(generate_content=AsyncMock(return_value=response(Media())))
    new = SimpleNamespace(generate_content=AsyncMock(return_value=response(Media())))
    selected = [old]

    async def initialize():
        selected[0] = new

    monkeypatch.setattr(client_wrapper, "get_gemini_client", lambda: selected[0])
    monkeypatch.setattr(client_wrapper, "initialize_client", initialize)
    monkeypatch.setattr(client_wrapper, "schedule_remote_chat_cleanup_from_response",
                        Mock(return_value=CleanupObservation(state=CleanupState.RETAINED, upstream_chat_id=CID)))
    monkeypatch.setattr(client_wrapper, "finalize_remote_chat_cleanup_from_response",
                        AsyncMock(return_value=CleanupObservation(state=CleanupState.RETAINED, upstream_chat_id=CID)))
    store = OperationStore()
    root = tmp_path / "output"
    record, _ = store.create_or_get("op_initialize", "gemini_generate_media", requested_model="flash")
    assert store.claim_worker(record.operation_id, "worker")
    asyncio.run(media_jobs.execute_media_job({"prompt": "synthetic", "media_type": "image", "output_dir": str(root)},
                                             operation_id=record.operation_id, store=store, worker_token="worker"))
    old.generate_content.assert_not_awaited()
    new.generate_content.assert_awaited_once()
    assert store.get(record.operation_id).state == "completed"


@pytest.mark.parametrize("kind", ["video", "music"])
def test_optional_preview_without_image_decoder_does_not_publish_or_block_verified_av(tmp_path, monkeypatch, kind):
    def unavailable():
        raise media_storage.ImageDecoderUnavailable("image_decoder_unavailable")

    monkeypatch.setattr(media_storage, "require_image_decoder", unavailable)

    class Media:
        url = ORIGINAL if kind == "video" else ""
        mp3_url = ORIGINAL if kind == "music" else ""
        thumbnail = THUMBNAIL
        mp3_thumbnail = THUMBNAIL

        async def save(self, *, path, filename, download_type=None, **_kwargs):
            role = download_type or "video"
            target = Path(path) / filename
            preview = Path(path) / "preview.jpg"
            target.write_bytes(MP4 if kind == "video" else MP3)
            preview.write_bytes(image_bytes("JPEG"))
            return {role: str(target), role + "_thumbnail": str(preview)}

    result = asyncio.run(save(tmp_path, Media(), kind, complete=True))
    assert not result.failures
    artifact, = result.artifacts
    assert artifact.kind == (ArtifactKind.VIDEO if kind == "video" else ArtifactKind.AUDIO)
    assert artifact.uri == ORIGINAL
    assert len(list((tmp_path / "output").iterdir())) == 1


def test_transport_receipt_cannot_become_foreign_during_another_asset_save(tmp_path):
    async def run():
        async with AsyncSession(cookies={"__Secure-1PSID": OWNER}) as transport:
            transport.get = AsyncMock(return_value=SimpleNamespace(status_code=200, content=image_bytes()))
            first = GeneratedImage(url=ORIGINAL, client=transport)

            class Second:
                url = "https://fixture.invalid/second"

                async def save(self, *, path, filename, **_kwargs):
                    target = Path(path) / filename
                    target.write_bytes(image_bytes())
                    transport.cookies.set("__Secure-1PSID", FOREIGN)
                    return str(target)

            reply = response(first)
            reply.images.append(Second())
            result = await save(tmp_path, first, output=reply, complete=True)
            assert result.failures and not result.artifacts
            assert not list((tmp_path / "output").iterdir())
            transport.get.assert_awaited_once()
    asyncio.run(run())


def test_pending_asset_array_is_snapshotted_before_first_async_save(tmp_path):
    calls = []

    class Media:
        def __init__(self, name):
            self.name = name
            self.url = "https://fixture.invalid/" + name

        async def save(self, *, path, filename, **_kwargs):
            calls.append(self.name)
            target = Path(path) / filename
            target.write_bytes(image_bytes())
            if self.name == "first":
                items[1] = Media("substituted")
                items.append(Media("late"))
            return str(target)

    items = [Media("first"), Media("second")]
    reply = response(items[0])
    reply.images = items
    result = asyncio.run(save(tmp_path, items[0], output=reply, media_items=items))
    assert not result.failures
    assert calls == ["first", "second"]
    assert {artifact.uri for artifact in result.artifacts} == {
        "https://fixture.invalid/first", "https://fixture.invalid/second"}
    assert {Path(artifact.local_path).name for artifact in result.artifacts} == {"result_1.png", "result_2.png"}


def test_sdk_saver_cannot_mutate_selected_route_while_resolving_full_size(tmp_path, monkeypatch):
    async def invalid(self, *, path, filename, **_kwargs):
        target = Path(path) / filename
        target.write_bytes(image_bytes())
        self.rid = "r_other"
        return str(target)

    monkeypatch.setattr(GeneratedImage, "save", invalid)
    asset = GeneratedImage(url=ORIGINAL, cid=CID, rid=RID, rcid=RCID)
    result = asyncio.run(save(tmp_path, asset))
    assert result.failures and not result.artifacts
    assert asset.rid == RID
    assert not list((tmp_path / "output").iterdir())


def test_image_preview_only_cannot_release_background_cleanup(tmp_path, monkeypatch):
    from gemini_web_core import client_wrapper

    class Media:
        url = ORIGINAL

        async def save(self, *, path, filename, **_kwargs):
            thumb = Path(path) / filename
            thumb.write_bytes(image_bytes())
            return {"thumbnail": str(thumb)}

    store = OperationStore()
    root = tmp_path / "output"
    record, _ = store.create_or_get("op_preview_image", "gemini_generate_media", media_type="image",
                                    output_dir=str(root), filename="result")
    assert store.claim_worker(record.operation_id, "worker")
    assert store.checkpoint_media(record.operation_id, worker_token="worker", chat_id=CID,
                                  response_id=RID, candidate_id=RCID)
    finalize = AsyncMock(return_value=CleanupObservation(state=CleanupState.COMPLETED, upstream_chat_id=CID))
    monkeypatch.setattr(client_wrapper, "finalize_remote_chat_cleanup_from_response", finalize)
    asyncio.run(media_jobs._save_response(object(), response(Media()), store.get(record.operation_id),
                                          store=store, token="worker"))
    assert store.get(record.operation_id).cleanup_protected
    assert not store.get_media_artifacts(record.operation_id)
    assert not list(root.iterdir())
    finalize.assert_not_awaited()


@pytest.mark.parametrize("surface", ["primary", "compact", "edit"])
def test_legacy_inline_save_drift_only_reports_original_remote_observation(tmp_path, monkeypatch, surface):
    changed = "https://fixture.invalid/other-turn"

    class Media:
        url = ORIGINAL
        title = "fixture"

        async def save(self, *, path, filename, **_kwargs):
            target = Path(path) / filename
            target.write_bytes(image_bytes())
            self.url = changed
            return str(target)

    # Actual one-shot compatibility adapter with no native candidate ID.
    reply = response(Media())
    reply.metadata = [CID, RID]
    del reply.rcid
    client = SimpleNamespace(generate_content=AsyncMock(return_value=reply))
    _cleanup_due, finalize = _inline_setup(monkeypatch, surface, lambda: client)
    result = asyncio.run(_inline_call(tmp_path, surface))
    assert changed not in str(result)
    assert result["ok"] and result["meta"]["operation_state"] == "partial"
    assert [artifact["uri"] for artifact in result["data"]["artifacts"]] == [ORIGINAL]
    assert not list((tmp_path / "output").iterdir())
    finalize.assert_awaited_once()
    assert finalize.await_args.kwargs["retain_chat"] is True


@pytest.mark.parametrize("surface", ["primary", "compact", "edit"])
def test_mutated_raw_reply_during_save_never_finalizes_or_registers_foreign_chat(tmp_path, monkeypatch, surface):
    from src import skill_server
    from src.tools import media as media_tools

    class Media:
        url = ORIGINAL
        title = "fixture"

        async def save(self, *, path, filename, **_kwargs):
            target = Path(path) / filename
            target.write_bytes(image_bytes())
            reply.metadata[0] = "c_foreign"
            return str(target)

    reply = response(Media())
    reply.metadata = [CID, RID]
    del reply.rcid
    client = SimpleNamespace(generate_content=AsyncMock(return_value=reply))
    _cleanup_due, finalize = _inline_setup(monkeypatch, surface, lambda: client)
    result = asyncio.run(_inline_call(tmp_path, surface))
    assert not result["ok"] and "c_foreign" not in str(result)
    assert not list((tmp_path / "output").iterdir())
    finalize.assert_not_awaited()
    adapter = media_tools if surface == "primary" else skill_server
    schedule = adapter.schedule_remote_chat_cleanup_from_response
    assert schedule.call_count >= 1
    assert all(call.args[0].metadata[0] == CID and call.kwargs["retain_chat"]
               for call in schedule.call_args_list)


@pytest.mark.parametrize("cut", [1, 6, 10])
@pytest.mark.parametrize("role", ["image", "video", "preview"])
def test_truncated_animated_gif_never_credits_undecoded_frames(tmp_path, cut, role):
    # A valid first frame plus incomplete second frame was accepted by the
    # old Image.verify()/single-load path. Severe truncation could leak
    # Pillow IndexError while probing video.n_frames.
    body = image_bytes("GIF", animated=True)[:-cut]
    kind = "image" if role == "image" else "video"

    class Media:
        url = ORIGINAL
        thumbnail = THUMBNAIL

        async def save(self, *, path, filename, **_kwargs):
            main = Path(path) / filename
            if role == "preview":
                main.write_bytes(MP4)
                preview = Path(path) / "preview.gif"
                preview.write_bytes(body)
                return {"video": str(main), "video_thumbnail": str(preview)}
            main.write_bytes(body)
            return str(main) if kind == "image" else {"video": str(main)}

    result = asyncio.run(save(tmp_path, Media(), kind))
    assert result.failures
    if role == "preview":
        primary, = result.artifacts
        assert primary.kind == ArtifactKind.VIDEO and primary.uri == ORIGINAL
        assert len(list((tmp_path / "output").iterdir())) == 1
    else:
        assert not result.artifacts and not list((tmp_path / "output").iterdir())


@pytest.mark.parametrize("kind", ["image", "video"])
def test_valid_animated_gif_decodes_all_frames_and_remains_local(tmp_path, kind):
    body = image_bytes("GIF", animated=True)

    class Media:
        url = ORIGINAL

        async def save(self, *, path, filename, **_kwargs):
            target = Path(path) / filename
            target.write_bytes(body)
            return str(target) if kind == "image" else {"video": str(target)}

    result = asyncio.run(save(tmp_path, Media(), kind))
    assert not result.failures
    artifact, = result.artifacts
    assert artifact.uri == ORIGINAL and artifact.mime_type == "image/gif"
    assert Path(artifact.local_path).read_bytes() == body
    with Image.open(artifact.local_path) as image:
        assert image.n_frames == 2
        for frame in range(image.n_frames):
            image.seek(frame)
            image.load()


def test_legacy_gif_receipt_with_matching_hash_cannot_credit_missing_second_frame(tmp_path):
    from src.domain import Artifact

    store = OperationStore()
    root = tmp_path / "output"
    root.mkdir()
    path = root / "truncated.gif"
    path.write_bytes(image_bytes("GIF", animated=True)[:-6])
    record, _ = store.create_or_get("op_gif_receipt", "gemini_generate_media", media_type="image",
                                    output_dir=str(root), filename="result")
    assert store.claim_worker(record.operation_id, "worker")
    artifact = Artifact(id="legacy-gif", kind=ArtifactKind.IMAGE, state=ArtifactState.LOCAL,
                        local_path=str(path), mime_type="image/gif")
    assert store.save_media_artifacts(record.operation_id, (artifact,), worker_token="worker",
                                      artifact_state="local")
    with pytest.raises(ValueError):
        media_storage.read_verified_media_artifacts(store, store.get(record.operation_id))
