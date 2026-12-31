"""Synthetic media publication, receipt verification and cleanup boundaries."""

import asyncio
import hashlib
import os
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from PIL import Image

from gemini_web_core.infrastructure.operation_store import OperationStore
from src.domain import ArtifactKind, ArtifactState, CleanupObservation, CleanupState
from src.services import background, media_jobs, media_storage
from src.services.artifacts import artifact_from_local_path
from src.services.operations import OperationService


@pytest.fixture(autouse=True)
def synthetic_account(tmp_path, monkeypatch):
    monkeypatch.setenv("GEMINI_PSID", "synthetic-media-lifecycle-account")
    monkeypatch.setenv("GEMINI_OPERATION_DB_PATH", str(tmp_path / "operations.sqlite"))
    monkeypatch.setenv("GEMINI_CLEANUP_DB_PATH", str(tmp_path / "cleanup.sqlite"))
    monkeypatch.setenv("GEMINI_BROWSER_AUTO_LOAD", "false")
    monkeypatch.setenv("GEMINI_AUTO_REFRESH", "false")


@pytest.fixture
def image_bytes(tmp_path):
    source = tmp_path / "source.png"
    Image.new("RGB", (2, 2), "blue").save(source)
    return source.read_bytes()


async def save_image(destination, media, **kwargs):
    return await media_storage._save_generated_media(
        SimpleNamespace(), media_type="image", output_dir=str(destination),
        filename="result.png", prompt="", media_items=[media], requested_model="flash",
        request_model="flash", effective_backend="Gemini Web image mode", observed_backend=None,
        source_chat_id="c_one", **kwargs,
    )


@pytest.mark.parametrize("kind", ["outside", "preexisting", "symlink", "hardlink"])
def test_media_save_cannot_claim_or_rename_another_tasks_existing_file(tmp_path, image_bytes, kind):
    output = tmp_path / "outputs"
    output.mkdir()
    existing = (output if kind == "preexisting" else tmp_path) / "other-task.png"
    existing.write_bytes(image_bytes)

    class SyntheticMedia:
        async def save(self, *, path, filename, verbose):
            if kind in {"outside", "preexisting"}:
                return str(existing)
            alias = Path(path) / "alias.png"
            if kind == "symlink":
                alias.symlink_to(existing)
            else:
                os.link(existing, alias)
            return str(alias)

    result = asyncio.run(save_image(output, SyntheticMedia()))
    assert result.failures and not any(item.state == ArtifactState.LOCAL for item in result.artifacts)
    assert existing.read_bytes() == image_bytes
    assert sorted(p.name for p in output.iterdir()) == (["other-task.png"] if kind == "preexisting" else [])


def test_inflight_media_never_exposes_partial_public_output(tmp_path, image_bytes):
    output = tmp_path / "outputs"

    async def exercise():
        started, release = asyncio.Event(), asyncio.Event()

        class SyntheticMedia:
            async def save(self, *, path, filename, verbose):
                target = Path(path) / filename
                target.write_bytes(b"partial")
                started.set()
                await release.wait()
                target.write_bytes(image_bytes)
                return str(target)

        work = asyncio.create_task(save_image(output, SyntheticMedia()))
        await started.wait()
        try:
            assert not [p for p in output.iterdir() if not p.name.startswith(".")]
        finally:
            release.set()
            await work
        assert work.result().artifacts[0].local_path == str(output / "result.png")
        assert (output / "result.png").read_bytes() == image_bytes

    asyncio.run(exercise())


def test_cancelled_media_save_discards_unreported_ancillary_files(tmp_path):
    output = tmp_path / "outputs"

    async def exercise():
        started = asyncio.Event()

        class SyntheticMedia:
            async def save(self, *, path, filename, verbose):
                (Path(path) / filename).write_bytes(b"partial")
                (Path(path) / "unreported-preview.png").write_bytes(b"partial preview")
                started.set()
                await asyncio.Event().wait()

        work = asyncio.create_task(save_image(output, SyntheticMedia()))
        await started.wait()
        work.cancel()
        with pytest.raises(asyncio.CancelledError):
            await work
        assert not list(output.iterdir())

    asyncio.run(exercise())


def test_dangling_symlink_is_not_an_available_filename(tmp_path):
    (tmp_path / "result.png").symlink_to(tmp_path / "missing")
    assert media_storage._unused_media_filename(tmp_path, "result.png") == "result_2.png"


@pytest.mark.parametrize("failure", ["file", "directory"])
def test_media_fsync_failure_never_publishes_verified_locator(tmp_path, image_bytes, monkeypatch, failure):
    import stat
    output = tmp_path / "outputs"

    class SyntheticMedia:
        async def save(self, *, path, filename, verbose):
            target = Path(path) / filename
            target.write_bytes(image_bytes)
            return str(target)

    original = os.fsync

    def interrupted(fd):
        is_directory = stat.S_ISDIR(os.fstat(fd).st_mode)
        if is_directory == (failure == "directory"):
            raise OSError("synthetic durability interruption")
        return original(fd)

    monkeypatch.setattr(os, "fsync", interrupted)
    result = asyncio.run(save_image(output, SyntheticMedia()))
    assert result.failures and not any(item.state == ArtifactState.LOCAL for item in result.artifacts)
    assert not list(output.iterdir())


def completed_media(tmp_path, image_bytes):
    store = OperationStore()
    output = tmp_path / "outputs"
    output.mkdir()
    path = output / "result.png"
    path.write_bytes(image_bytes)
    record, _ = store.create_or_get("op_media", "gemini_generate_media", media_type="image",
                                    output_dir=str(output), filename="result.png")
    assert store.claim_worker(record.operation_id, "worker")
    assert store.checkpoint_media(record.operation_id, worker_token="worker", chat_id="c_one",
                                  response_id="r_one", candidate_id="rc_one")
    artifact = artifact_from_local_path(ArtifactKind.IMAGE, str(path), source_chat_id="c_one")
    assert store.save_media_artifacts(record.operation_id, (artifact,), worker_token="worker", artifact_state="local")
    store.retire_worker(record.operation_id, "worker")
    return store, path


@pytest.mark.parametrize("alias", ["symlink", "hardlink"])
def test_cached_media_cannot_follow_a_rebound_local_path(tmp_path, image_bytes, alias):
    store, path = completed_media(tmp_path, image_bytes)
    other = tmp_path / "foreign.png"
    other.write_bytes(image_bytes)
    path.unlink()
    if alias == "symlink":
        path.symlink_to(other)
    else:
        os.link(other, path)
    result = asyncio.run(OperationService(store, lambda: None, AsyncMock()).get_result("op_media"))
    assert not result.ok and result.data is None
    assert store.get("op_media").cleanup_protected


def test_cached_media_mutated_during_probe_is_not_returned(tmp_path, image_bytes, monkeypatch):
    store, path = completed_media(tmp_path, image_bytes)
    original = media_storage.artifact_from_local_path

    def altered(*args, **kwargs):
        artifact = original(*args, **kwargs)
        path.write_bytes(b"changed during verification")
        return artifact

    monkeypatch.setattr(media_storage, "artifact_from_local_path", altered)
    result = asyncio.run(OperationService(store, lambda: None, AsyncMock()).get_result("op_media"))
    assert not result.ok and result.data is None
    assert store.get("op_media").cleanup_protected


@pytest.mark.parametrize("raises", [False, True])
def test_media_changed_while_finalizer_runs_never_returns_stale_locator(tmp_path, image_bytes, raises):
    store, path = completed_media(tmp_path, image_bytes)

    async def finalize(*args, **kwargs):
        path.unlink()
        if raises:
            raise OSError("synthetic cleanup timeout")
        return CleanupObservation(state=CleanupState.COMPLETED, upstream_chat_id="c_one")

    result = asyncio.run(OperationService(store, lambda: None, AsyncMock(), finalize).get_result("op_media"))
    assert not result.ok and result.data is None
    assert result.meta.verification_status == "local_artifact_unavailable"
    assert store.get("op_media").cleanup_state == ("not_scheduled" if raises else "completed")


def test_media_resume_returns_fresh_committed_artifacts_not_stale_empty_status(tmp_path, image_bytes, monkeypatch):
    store = OperationStore()
    output = tmp_path / "outputs"
    output.mkdir()
    record, _ = store.create_or_get("op_media", "gemini_generate_media", media_type="image",
                                    output_dir=str(output), filename="result.png")
    assert store.claim_worker(record.operation_id, "old")
    assert store.checkpoint_media(record.operation_id, worker_token="old", chat_id="c_one",
                                  response_id="r_one", candidate_id="rc_one")
    store.retire_worker(record.operation_id, "old")

    async def resume(*args):
        assert store.claim_worker(record.operation_id, "new")
        path = output / "result.png"
        path.write_bytes(image_bytes)
        artifact = artifact_from_local_path(ArtifactKind.IMAGE, str(path), source_chat_id="c_one")
        assert store.save_media_artifacts(record.operation_id, (artifact,), worker_token="new", artifact_state="local")

    monkeypatch.setattr(background, "resume_media_worker", resume)
    result = asyncio.run(OperationService(store, lambda: None, AsyncMock()).get_result("op_media"))
    assert result.ok and result.data.state.value == "completed"
    assert result.data.artifact_state == ArtifactState.LOCAL and len(result.data.artifacts) == 1
    assert result.data.artifacts[0].local_path == str(output / "result.png")


def running_media(tmp_path):
    store = OperationStore()
    output = tmp_path / "outputs"
    output.mkdir()
    record, _ = store.create_or_get("op_media", "gemini_generate_media", media_type="image",
                                    output_dir=str(output), filename="result.png")
    assert store.claim_worker(record.operation_id, "worker")
    assert store.checkpoint_media(record.operation_id, worker_token="worker", chat_id="c_one",
                                  response_id="r_one", candidate_id="rc_one")
    return store, store.get(record.operation_id), output


@pytest.mark.parametrize("identity", [("c_other", "r_one", "rc_one"), ("c_one", "r_other", "rc_one"),
                                       ("c_one", "r_one", "rc_other")])
def test_nonrejection_media_save_never_credits_wrong_response_identity(tmp_path, image_bytes, monkeypatch, identity):
    from gemini_web_core import client_wrapper
    store, record, _ = running_media(tmp_path)
    saver = AsyncMock(return_value=SimpleNamespace(artifacts=(), failures=()))
    monkeypatch.setattr(media_jobs, "_save_generated_media", saver)
    monkeypatch.setattr(client_wrapper, "finalize_remote_chat_cleanup_from_response", AsyncMock())
    response = SimpleNamespace(metadata=list(identity[:2]), rcid=identity[2], images=[object()])
    asyncio.run(media_jobs._save_response(None, response, record, store=store, token="worker"))
    saver.assert_not_awaited()
    assert store.get(record.operation_id).cleanup_protected


def test_background_partial_image_batch_is_not_completed_or_cleaned(tmp_path, image_bytes, monkeypatch):
    from gemini_web_core import client_wrapper
    store, record, output = running_media(tmp_path)

    class SyntheticMedia:
        def __init__(self, data):
            self.data = data

        async def save(self, *, path, filename, verbose):
            target = Path(path) / filename
            target.write_bytes(self.data)
            return str(target)

    response = SimpleNamespace(metadata=["c_one", "r_one"], rcid="rc_one",
                               images=[SyntheticMedia(image_bytes), SyntheticMedia(b"broken")])
    finalize = AsyncMock(return_value=CleanupObservation(state=CleanupState.COMPLETED, upstream_chat_id="c_one"))
    monkeypatch.setattr(client_wrapper, "finalize_remote_chat_cleanup_from_response", finalize)
    asyncio.run(media_jobs._save_response(None, response, record, store=store, token="worker"))
    assert store.get(record.operation_id).state == "partial"
    assert store.get(record.operation_id).cleanup_protected
    assert not store.get_media_artifacts(record.operation_id)
    assert not list(output.iterdir())
    finalize.assert_not_awaited()


def test_media_save_checkpoint_records_the_verified_bytes_digest(tmp_path, image_bytes):
    class SyntheticMedia:
        async def save(self, *, path, filename, verbose):
            target = Path(path) / filename
            target.write_bytes(image_bytes)
            return str(target)

    result = asyncio.run(save_image(tmp_path / "outputs", SyntheticMedia()))
    artifact = result.artifacts[0]
    assert artifact.verification.details["sha256"] == hashlib.sha256(image_bytes).hexdigest()


def synthetic_image_response(image_bytes, downloads):
    class SyntheticMedia:
        url = "https://example.invalid/synthetic-image"

        async def save(self, *, path, filename, verbose):
            downloads.append(filename)
            target = Path(path) / filename
            target.write_bytes(image_bytes)
            return str(target)

    image = SyntheticMedia()
    candidate = SimpleNamespace(rcid="rc_one", generated_images=[image], generated_videos=[], generated_media=[])
    return SimpleNamespace(metadata=["c_one", "r_one"], rcid="rc_one", candidates=[candidate], chosen=0,
                           images=[image], media=[], videos=[])


def test_crash_after_publication_before_ledger_commit_reuses_original_verified_files(tmp_path, image_bytes, monkeypatch):
    from gemini_web_core import client_wrapper
    store, record, output = running_media(tmp_path)
    downloads = []
    response = synthetic_image_response(image_bytes, downloads)
    finalize = AsyncMock(return_value=CleanupObservation(state=CleanupState.COMPLETED, upstream_chat_id="c_one"))
    monkeypatch.setattr(client_wrapper, "finalize_remote_chat_cleanup_from_response", finalize)
    original_save = store.save_media_artifacts

    def abruptly_interrupted(*args, **kwargs):
        raise KeyboardInterrupt("simulated exit before SQLite commit")

    monkeypatch.setattr(store, "save_media_artifacts", abruptly_interrupted)
    with pytest.raises(KeyboardInterrupt):
        asyncio.run(media_jobs._save_response(None, response, record, store=store, token="worker"))
    assert not store.get_media_artifacts(record.operation_id)
    assert (output / "result.png").read_bytes() == image_bytes
    finalize.assert_not_awaited()
    assert store.get(record.operation_id).cleanup_protected
    monkeypatch.setattr(store, "save_media_artifacts", original_save)

    store.retire_worker(record.operation_id, "worker")
    reopened = OperationStore(store.path)
    assert reopened.claim_worker(record.operation_id, "restart")
    history = SimpleNamespace(turns=[SimpleNamespace(role="model", model_output=response)])
    client = SimpleNamespace(read_chat=AsyncMock(return_value=history))
    initializer = AsyncMock()
    monkeypatch.setattr(client_wrapper, "get_gemini_client", lambda: client)
    monkeypatch.setattr(client_wrapper, "initialize_client", initializer)
    asyncio.run(media_jobs.recover_media_job(reopened.get(record.operation_id), store=reopened, worker_token="restart"))
    assert len(downloads) == 1
    client.read_chat.assert_not_awaited()
    initializer.assert_not_awaited()
    assert reopened.get(record.operation_id).state == "completed"
    assert [row["local_path"] for row in reopened.get_media_artifacts(record.operation_id)] == [str(output / "result.png")]
    assert [p.name for p in output.iterdir()] == ["result.png"]


def test_core_commit_of_changed_bytes_never_authorizes_cleanup_or_cached_success(tmp_path, image_bytes, monkeypatch):
    from gemini_web_core import client_wrapper
    store, record, output = running_media(tmp_path)
    response = synthetic_image_response(image_bytes, [])
    original_save = store.save_media_artifacts

    def changed_commit(operation_id, artifacts, **kwargs):
        Image.new("RGB", (2, 2), "red").save(artifacts[0].local_path)
        return original_save(operation_id, artifacts, **kwargs)

    monkeypatch.setattr(store, "save_media_artifacts", changed_commit)
    finalize = AsyncMock(return_value=CleanupObservation(state=CleanupState.COMPLETED, upstream_chat_id="c_one"))
    monkeypatch.setattr(client_wrapper, "finalize_remote_chat_cleanup_from_response", finalize)
    asyncio.run(media_jobs._save_response(None, response, record, store=store, token="worker"))
    assert store.get(record.operation_id).cleanup_protected
    finalize.assert_not_awaited()
    assert (output / "result.png").read_bytes() != image_bytes
    assert store.get_media_artifacts(record.operation_id)[0]["sha256"] == hashlib.sha256(
        (output / "result.png").read_bytes()).hexdigest()
    # The core independently committed the changed bytes; the media handoff
    # must reject that conflict even after reopening the original ledger.
    result = asyncio.run(OperationService(OperationStore(store.path), lambda: None, AsyncMock(), finalize)
                         .get_result(record.operation_id))
    assert not result.ok and result.data is None
    finalize.assert_not_awaited()


@pytest.mark.parametrize("alias", ["symlink", "hardlink"])
def test_saved_image_upload_refuses_rebound_source_even_with_matching_bytes(tmp_path, image_bytes, alias):
    from src.services.media_inputs import MediaSourceUnavailable, source_image_upload
    store, path = completed_media(tmp_path, image_bytes)
    artifact_id = store.get_media_artifacts("op_media")[0]["artifact_id"]
    foreign = tmp_path / "foreign.png"
    foreign.write_bytes(image_bytes)
    path.unlink()
    if alias == "symlink":
        path.symlink_to(foreign)
    else:
        os.link(foreign, path)
    with pytest.raises(MediaSourceUnavailable):
        with source_image_upload(store, "op_media", artifact_id):
            pytest.fail("aliased source image was offered for upload")


def test_source_operation_lookup_changes_account_before_row_return(tmp_path, image_bytes, monkeypatch):
    from src.services.media_inputs import MediaSourceUnavailable, resolve_saved_image
    store, _ = completed_media(tmp_path, image_bytes)
    original = store.get_media_artifacts

    def switched(*args, **kwargs):
        rows = original(*args, **kwargs)
        monkeypatch.setenv("GEMINI_PSID", "foreign-synthetic-account")
        return rows

    monkeypatch.setattr(store, "get_media_artifacts", switched)
    with pytest.raises(MediaSourceUnavailable):
        resolve_saved_image(store, "op_media", None)


def test_generated_media_changed_during_decoder_is_not_published(tmp_path, image_bytes, monkeypatch):
    original = media_storage._decode_generated_image

    class SyntheticMedia:
        async def save(self, *, path, filename, verbose):
            target = Path(path) / filename
            target.write_bytes(image_bytes)
            return str(target)

    def shifted(path):
        dimensions = original(path)
        Image.new("RGB", dimensions, "red").save(path)
        return dimensions

    monkeypatch.setattr(media_storage, "_decode_generated_image", shifted)
    output = tmp_path / "outputs"
    result = asyncio.run(save_image(output, SyntheticMedia()))
    assert result.failures and not result.artifacts
    assert not list(output.iterdir())


def test_cached_audio_retains_the_original_content_verified_mime(tmp_path):
    from dataclasses import replace
    output = tmp_path / "outputs"
    output.mkdir()
    path = output / "audio.mp4"
    path.write_bytes(b"\x00\x00\x00\x18ftypisom" + b"\0" * 12)
    store = OperationStore()
    record, _ = store.create_or_get("op_audio", "gemini_generate_media", media_type="music",
                                    output_dir=str(output), filename="audio.mp4")
    assert store.claim_worker(record.operation_id, "worker")
    assert store.checkpoint_media(record.operation_id, worker_token="worker", chat_id="c_one",
                                  response_id="r_one", candidate_id="rc_one")
    media = replace(artifact_from_local_path(ArtifactKind.AUDIO, str(path)), mime_type="audio/mp4")
    assert store.save_media_artifacts(record.operation_id, (media,), worker_token="worker", artifact_state="local")
    result = asyncio.run(OperationService(store, lambda: None, AsyncMock()).get_result(record.operation_id))
    assert result.ok and result.data.artifacts[0].mime_type == "audio/mp4"


def test_media_receipt_conflict_is_not_a_valid_image_edit_source(tmp_path, image_bytes, monkeypatch):
    from gemini_web_core import client_wrapper
    from src.services.media_inputs import MediaSourceUnavailable, resolve_saved_image
    store, record, _ = running_media(tmp_path)
    response = synthetic_image_response(image_bytes, [])
    original_save = store.save_media_artifacts

    def changed_commit(operation_id, artifacts, **kwargs):
        Image.new("RGB", (2, 2), "red").save(artifacts[0].local_path)
        return original_save(operation_id, artifacts, **kwargs)

    monkeypatch.setattr(store, "save_media_artifacts", changed_commit)
    finalize = AsyncMock(return_value=CleanupObservation(state=CleanupState.COMPLETED, upstream_chat_id="c_one"))
    monkeypatch.setattr(client_wrapper, "finalize_remote_chat_cleanup_from_response", finalize)
    asyncio.run(media_jobs._save_response(None, response, record, store=store, token="worker"))
    with pytest.raises(MediaSourceUnavailable):
        resolve_saved_image(store, record.operation_id, None)


def test_media_wait_progress_cannot_return_artifact_removed_during_callback(tmp_path, image_bytes):
    store, path = completed_media(tmp_path, image_bytes)
    store.release_completed_media_cleanup("op_media")
    store.update_cleanup("op_media", "completed")

    async def progress(*args):
        path.unlink()

    result = asyncio.run(OperationService(store, lambda: None, AsyncMock()).get_result(
        "op_media", wait_seconds=1, on_progress=progress))
    assert not result.ok and result.data is None
    assert result.meta.verification_status == "local_artifact_unavailable"


def test_conflicting_shared_remote_identity_does_not_publish_two_different_local_files(tmp_path, image_bytes):
    class SyntheticMedia:
        url = "https://example.invalid/same-resource"

        def __init__(self, color):
            self.color = color

        async def save(self, *, path, filename, verbose):
            target = Path(path) / filename
            Image.new("RGB", (2, 2), self.color).save(target)
            return str(target)

    output = tmp_path / "outputs"
    result = asyncio.run(media_storage._save_generated_media(
        SimpleNamespace(), media_type="image", output_dir=str(output),
        filename="result.png", prompt="", media_items=[SyntheticMedia("blue"), SyntheticMedia("red")],
        requested_model="flash", request_model="flash", effective_backend="Gemini Web image mode",
        observed_backend=None, source_chat_id="c_one",
    ))
    assert result.failures and not result.artifacts
    assert not list(output.iterdir())


@pytest.mark.parametrize("animated", [True, False])
def test_background_video_gif_requires_a_verified_animated_main_stream(tmp_path, monkeypatch, animated):
    from gemini_web_core import client_wrapper
    source = tmp_path / "source.gif"
    first = Image.new("RGB", (2, 2), "red")
    second = Image.new("RGB", (2, 2), "blue")
    first.save(source, save_all=animated, append_images=[second] if animated else [], duration=100, loop=0)
    store = OperationStore()
    output = tmp_path / "outputs"
    output.mkdir()
    record, _ = store.create_or_get("op_video", "gemini_generate_media", media_type="video",
                                    output_dir=str(output), filename="result.mp4")
    assert store.claim_worker(record.operation_id, "worker")
    assert store.checkpoint_media(record.operation_id, worker_token="worker", chat_id="c_one",
                                  response_id="r_one", candidate_id="rc_one")

    class SyntheticVideo:
        url = "https://example.invalid/synthetic-gif"

        async def save(self, *, path, filename, verbose):
            target = Path(path) / filename
            target.write_bytes(source.read_bytes())
            return {"video": str(target)}

    response = SimpleNamespace(metadata=["c_one", "r_one"], rcid="rc_one", images=[], videos=[SyntheticVideo()], media=[])
    finalize = AsyncMock(return_value=CleanupObservation(state=CleanupState.COMPLETED, upstream_chat_id="c_one"))
    monkeypatch.setattr(client_wrapper, "finalize_remote_chat_cleanup_from_response", finalize)
    asyncio.run(media_jobs._save_response(None, response, store.get(record.operation_id), store=store, token="worker"))
    record = store.get(record.operation_id)
    if animated:
        assert record.state == "completed"
        saved, = store.get_media_artifacts(record.operation_id)
        assert saved["mime_type"] == "image/gif"
        assert Path(saved["local_path"]).suffix == ".gif"
        finalize.assert_awaited_once()
    else:
        assert record.state == "partial" and record.cleanup_protected
        assert not store.get_media_artifacts(record.operation_id)
        assert not list(output.iterdir())
        finalize.assert_not_awaited()
