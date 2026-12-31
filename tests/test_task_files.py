import asyncio
from contextlib import asynccontextmanager
import hashlib
import os
from pathlib import Path
import stat
from types import SimpleNamespace

import pytest

from gemini_web_core.domain.artifacts import ArtifactState
from gemini_web_core.domain.task_files import TaskFile
from gemini_web_core.infrastructure.task_files import parse_task_files
from src.services.task_file_artifacts import save_task_file


def streaming_client(*, chunks, content_type="text/csv", status=200, extra_headers=None):
    async def contents():
        for chunk in chunks:
            yield chunk
    response = SimpleNamespace(status_code=status, headers={"content-type": content_type, **(extra_headers or {})}, aiter_content=contents)
    @asynccontextmanager
    async def stream(*args, **kwargs):
        assert args[0] == "GET" and kwargs["allow_redirects"] is False
        yield response
    return SimpleNamespace(stream=stream)


def body(*, status=2):
    card = ["file-id", None, [None, 3, "synthetic.csv", None, None, "opaque", None,
                              ["preview", "https://contribution.usercontent.google.com/download?x=test", "other"],
                              None, None, None, "text/csv"]]
    candidate = ["rc_one", None, None, None, None, None, None, None, [status], None, None, None,
                 [{"59": [[card]]}]]
    return [[[['c_one', 'r_one'], None, None, [[candidate]]]]]


def test_exact_completed_candidate_file_card():
    parsed = parse_task_files(body(), rid="r_one", rcid="rc_one")
    assert parsed.status == "success"
    assert parsed.value[0].name == "synthetic.csv"
    assert "download?" not in repr(parsed.value[0])


def test_empty_and_unknown_candidate_are_distinct():
    data = body()
    data[0][0][3][0][0][12] = [{}]
    assert parse_task_files(data, rid="r_one", rcid="rc_one").status == "empty"
    assert parse_task_files(body(), rid="other", rcid="rc_one").status == "changed_shape"
    assert parse_task_files(body(status=1), rid="r_one", rcid="rc_one").status == "changed_shape"


def test_changed_file_shape_and_external_endpoint_are_rejected():
    data = body()
    card = data[0][0][3][0][0][12][0]["59"][0][0]
    card[2][7][1] = "https://attacker.invalid/download"
    assert parse_task_files(data, rid="r_one", rcid="rc_one").status == "changed_shape"
    card[2] = []
    assert parse_task_files(data, rid="r_one", rcid="rc_one").status == "changed_shape"


def test_unknown_rich_container_is_not_empty_evidence():
    data = body()
    candidate = data[0][0][3][0][0]
    candidate[12] = candidate[12][0]
    assert parse_task_files(data, rid='r_one', rcid='rc_one').status == 'changed_shape'


def test_save_verifies_bytes_and_is_stable(tmp_path: Path):
    item = parse_task_files(body(), rid="r_one", rcid="rc_one").value[0]
    client = streaming_client(chunks=[b"code,value\n", b"a,1\n"], content_type="text/csv; charset=utf-8")
    async def run():
        a = await save_task_file(client, item, output_dir=tmp_path, chat_id="c_one", rid="r_one", rcid="rc_one")
        b = await save_task_file(client, item, output_dir=tmp_path, chat_id="c_one", rid="r_one", rcid="rc_one")
        return a, b
    first, second = asyncio.run(run())
    assert first.id == second.id and first.state is ArtifactState.LOCAL
    assert Path(first.local_path).read_bytes() == b"code,value\na,1\n"
    assert first.verification.details["sha256"]


def test_download_failure_does_not_create_artifact(tmp_path: Path):
    item = TaskFile("id", "file.csv", "text/csv", "https://contribution.usercontent.google.com/download?x=a")
    client = streaming_client(chunks=[b"login page"], content_type="text/html")
    with pytest.raises(ValueError, match="content type"):
        asyncio.run(save_task_file(client, item, output_dir=tmp_path, chat_id="c_one", rid="r_one", rcid="rc_one"))
    assert not list(tmp_path.iterdir())


def test_stream_exceeding_limit_removes_partial_file(tmp_path: Path, monkeypatch):
    monkeypatch.setattr("src.services.task_file_artifacts.MAX_TASK_FILE_BYTES", 4)
    item = TaskFile("id", "file.csv", "text/csv", "https://contribution.usercontent.google.com/download?x=a")
    with pytest.raises(ValueError, match="exceeds"):
        asyncio.run(save_task_file(streaming_client(chunks=[b"123", b"45"]), item,
                                   output_dir=tmp_path, chat_id="c_one", rid="r_one", rcid="rc_one"))
    assert not list(tmp_path.iterdir())


def test_stream_aborts_on_account_change_and_removes_partial(tmp_path: Path):
    checks = iter([True, True, True, False])
    item = TaskFile('id', 'file.csv', 'text/csv', 'https://contribution.usercontent.google.com/download?x=a')
    with pytest.raises(ValueError, match='account changed'):
        asyncio.run(save_task_file(streaming_client(chunks=[b'first', b'second']), item,
            output_dir=tmp_path, chat_id='c_one', rid='r_one', rcid='rc_one', account_matches=lambda: next(checks)))
    assert not list(tmp_path.iterdir())


def test_same_bytes_in_a_symlink_are_not_a_saved_task_file(tmp_path: Path):
    item = TaskFile("id", "file.csv", "text/csv", "https://contribution.usercontent.google.com/download?x=a")
    identity = hashlib.sha256(b"c_one\0r_one\0rc_one\0id").hexdigest()[:24]
    foreign = tmp_path / "foreign.csv"
    foreign.write_bytes(b"same bytes")
    target = tmp_path / f"task-file-{identity}.csv"
    target.symlink_to(foreign)
    with pytest.raises(ValueError, match="readback"):
        asyncio.run(save_task_file(streaming_client(chunks=[b"same bytes"]), item,
            output_dir=tmp_path, chat_id="c_one", rid="r_one", rcid="rc_one"))
    assert foreign.read_bytes() == b"same bytes" and target.is_symlink()
    assert not list(tmp_path.glob(".task-file-*"))


def test_task_file_syncs_contents_and_directory_before_return(tmp_path: Path, monkeypatch):
    item = TaskFile("id", "file.csv", "text/csv", "https://contribution.usercontent.google.com/download?x=a")
    fsync = os.fsync
    synced = []

    def track_sync(fd):
        synced.append("file" if stat.S_ISREG(os.fstat(fd).st_mode) else "directory")
        fsync(fd)

    monkeypatch.setattr(os, "fsync", track_sync)
    result = asyncio.run(save_task_file(streaming_client(chunks=[b"durable bytes"]), item,
        output_dir=tmp_path, chat_id="c_one", rid="r_one", rcid="rc_one"))
    assert synced[0] == "file" and "directory" in synced
    assert Path(result.local_path).read_bytes() == b"durable bytes"


def test_task_file_cannot_be_published_through_a_directory_alias(tmp_path: Path):
    item = TaskFile("id", "file.csv", "text/csv", "https://contribution.usercontent.google.com/download?x=a")
    foreign = tmp_path / "foreign"
    foreign.mkdir()
    alias = tmp_path / "alias"
    alias.symlink_to(foreign, target_is_directory=True)
    with pytest.raises(ValueError, match="alias"):
        asyncio.run(save_task_file(streaming_client(chunks=[b"new bytes"]), item,
            output_dir=alias, chat_id="c_one", rid="r_one", rcid="rc_one"))
    assert not list(foreign.iterdir())


@pytest.mark.parametrize("declared", ["100", "3", "-1", "invalid"])
def test_task_download_cannot_publish_truncated_or_invalid_content_length(tmp_path, declared):
    item = TaskFile("id", "file.csv", "text/csv", "https://contribution.usercontent.google.com/download?x=a")
    client = streaming_client(chunks=[b"short"], extra_headers={"content-length": declared})
    with pytest.raises(ValueError, match="length"):
        asyncio.run(save_task_file(client, item, output_dir=tmp_path, chat_id="c_one", rid="r_one", rcid="rc_one"))
    assert not list(tmp_path.iterdir())


def test_task_download_does_not_confuse_encoded_length_with_decoded_bytes(tmp_path):
    item = TaskFile("id", "file.csv", "text/csv", "https://contribution.usercontent.google.com/download?x=a")
    client = streaming_client(chunks=[b"decoded"], extra_headers={"content-length": "30", "content-encoding": "gzip"})
    result = asyncio.run(save_task_file(client, item, output_dir=tmp_path, chat_id="c_one", rid="r_one", rcid="rc_one"))
    assert Path(result.local_path).read_bytes() == b"decoded"


def test_task_file_rejects_same_bytes_in_a_foreign_hardlink(tmp_path):
    item = TaskFile("id", "file.csv", "text/csv", "https://contribution.usercontent.google.com/download?x=a")
    identity = hashlib.sha256(b"c_one\0r_one\0rc_one\0id").hexdigest()[:24]
    foreign = tmp_path / "foreign.csv"
    foreign.write_bytes(b"same bytes")
    target = tmp_path / f"task-file-{identity}.csv"
    os.link(foreign, target)
    with pytest.raises(ValueError, match="readback"):
        asyncio.run(save_task_file(streaming_client(chunks=[b"same bytes"]), item,
            output_dir=tmp_path, chat_id="c_one", rid="r_one", rcid="rc_one"))
    assert foreign.read_bytes() == b"same bytes" and target.stat().st_nlink == 2


def test_task_attachment_account_switch_after_directory_sync_returns_no_locator(tmp_path, monkeypatch):
    from src.services import task_file_artifacts
    item = TaskFile("id", "file.csv", "text/csv", "https://contribution.usercontent.google.com/download?x=a")
    state = {"same": True}
    original = task_file_artifacts.sync_task_directory
    def switch(path):
        original(path)
        state["same"] = False
    monkeypatch.setattr(task_file_artifacts, "sync_task_directory", switch)
    with pytest.raises(ValueError, match="account changed"):
        asyncio.run(save_task_file(streaming_client(chunks=[b"verified"]), item,
            output_dir=tmp_path, chat_id="c_one", rid="r_one", rcid="rc_one",
            account_matches=lambda: state["same"]))
