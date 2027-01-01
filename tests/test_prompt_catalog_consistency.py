"""Pure-local adversarial prompt catalog tests; no actual library or browser is read."""

import asyncio
import json
import multiprocessing
import os
from pathlib import Path
import stat
import threading

import pytest

from src.adapters.mcp_sdk import MCPServer
from src import skill_server
from src.tools import prompts as primary


def _entry(name, content="synthetic prompt", **fields):
    return {"name": name, "content": content, **fields}


def _write(path, prompts, **fields):
    path.write_text(json.dumps({"version": "1.0", **fields, "prompts": prompts}, ensure_ascii=False), encoding="utf-8")


def _primary(path):
    return primary.PromptManager(str(path))


def _compact(path):
    return skill_server.PromptManager(path)


def _manager(surface, path):
    return _primary(path) if surface == "primary" else _compact(path)


def _create(manager, surface, name, text="synthetic"):
    return manager.create_prompt(name, text) if surface == "primary" else manager.create(name, text)


def _list(manager, surface):
    return manager.list_prompts() if surface == "primary" else manager.list_all()


async def _primary_tool(action, **kwargs):
    mcp = MCPServer("prompt-synthetic-test")
    primary.register_prompts_tools(mcp)
    return (await mcp.call_tool("gemini_manage_prompts", {"action": action, **kwargs})).content[0].text


def _configure(monkeypatch, path):
    monkeypatch.setattr(skill_server, "CONFIG_DIR", path.parent)
    monkeypatch.setattr(skill_server, "PROMPTS_FILE", path)
    monkeypatch.setattr(skill_server, "_prompt_manager", None)
    monkeypatch.setattr(primary, "_prompt_manager", _primary(path))


@pytest.mark.parametrize("surface", ["primary", "compact"])
def test_independent_managers_do_not_lose_each_others_commits(tmp_path, monkeypatch, surface):
    monkeypatch.setattr(skill_server, "CONFIG_DIR", tmp_path)
    path = tmp_path / "p.json"
    first, second = _manager(surface, path), _manager(surface, path)
    _create(first, surface, "First")
    _create(second, surface, "Second")
    assert {record["name"] for record in _list(first, surface)} == {"First", "Second"}
    assert {record["name"] for record in _list(second, surface)} == {"First", "Second"}
    assert len(json.loads(path.read_text())["prompts"]) == 2


def test_cross_surface_managers_preserve_both_id_styles_and_compact_legacy_metadata(tmp_path, monkeypatch):
    path = tmp_path / "prompts.json"
    _configure(monkeypatch, path)
    first = _primary(path)
    second = _compact(path)
    pid = first.create_prompt("Primary", "one", description="keep")
    cid = second.create("Compact", "two", category="general")
    assert len(pid) == 36 and cid == "compact"
    assert {row["id"] for row in first.list_prompts()} == {pid, cid}
    assert first.get_prompt(cid)["content"] == "two"
    assert second.get_by_name("Primary")["description"] == "keep"
    assert second.create("PRIMARY", "revised", "work") == pid
    assert first.get_prompt(pid)["content"] == "revised"
    assert first.get_prompt(pid)["description"] == "keep"
    assert first.update_prompt(cid, content="edited by id")
    assert second.get_by_name("Compact")["content"] == "edited by id"


def test_primary_tool_reads_legacy_compact_rows_without_inventing_timestamps(tmp_path, monkeypatch):
    path = tmp_path / "prompts.json"
    _write(path, {"legacy": _entry("Legacy", category="notes")})
    _configure(monkeypatch, path)
    listing = asyncio.run(_primary_tool("list"))
    detail = asyncio.run(_primary_tool("get", prompt_id="legacy"))
    assert "Legacy (ID: legacy)" in listing
    assert "**ID**: legacy" in detail
    assert "**创建时间**: 未知" in detail and "**更新时间**: 未知" in detail
    assert "synthetic prompt" in detail


def test_primary_lists_actual_storage_id_instead_of_conflicting_embedded_identity(tmp_path, monkeypatch):
    path = tmp_path / "prompts.json"
    _write(path, {"actual": _entry("Draft", id="other", category="notes"),
                  "other": _entry("Keep", id="other", category="notes")})
    _configure(monkeypatch, path)
    manager = primary.get_prompt_manager()
    assert manager.get_prompt("actual")["id"] == "actual"
    assert {row["id"] for row in manager.list_prompts()} == {"actual", "other"}
    assert "Draft (ID: actual)" in asyncio.run(_primary_tool("list"))
    assert manager.delete_prompt("actual")
    assert manager.get_prompt("other")["name"] == "Keep"


def test_compact_read_of_ambiguous_display_name_does_not_return_arbitrary_secret(tmp_path, monkeypatch):
    path = tmp_path / "prompts.json"
    original = {"a": _entry("Draft", "private-synthetic-first", id="a"),
                "b": _entry("DRAFT", "private-synthetic-second", id="b")}
    _write(path, original)
    _configure(monkeypatch, path)
    text = asyncio.run(skill_server.prompts("get", name="Draft"))[0].text
    assert "ambiguous" in text.lower()
    assert "private-synthetic" not in text
    assert json.loads(path.read_text())["prompts"] == original


@pytest.mark.parametrize("surface", ["primary", "compact"])
def test_reload_external_edits_and_never_restore_a_stale_snapshot(tmp_path, monkeypatch, surface):
    monkeypatch.setattr(skill_server, "CONFIG_DIR", tmp_path)
    path = tmp_path / "prompts.json"
    manager = _manager(surface, path)
    first = _create(manager, surface, "Old")
    _write(path, {"external": _entry("External", id="external", category="notes",
                                    created_at="2026-01-01", updated_at="2026-01-01")})
    assert {record["name"] for record in _list(manager, surface)} == {"External"}
    _create(manager, surface, "New")
    saved = json.loads(path.read_text())["prompts"]
    assert first not in saved and "external" in saved
    assert {record["name"] for record in saved.values()} == {"External", "New"}


@pytest.mark.parametrize("surface", ["primary", "compact"])
def test_corruption_after_initial_load_blocks_reads_and_mutations(tmp_path, monkeypatch, surface):
    monkeypatch.setattr(skill_server, "CONFIG_DIR", tmp_path)
    path = tmp_path / "prompts.json"
    manager = _manager(surface, path)
    _create(manager, surface, "Old")
    corrupt = b'{"prompts": '
    path.write_bytes(corrupt)
    with pytest.raises(ValueError):
        _list(manager, surface)
    with pytest.raises(ValueError):
        _create(manager, surface, "New")
    assert path.read_bytes() == corrupt


@pytest.mark.parametrize("surface", ["primary", "compact"])
def test_catalog_mutation_preserves_root_and_record_extensions_and_permissions(tmp_path, monkeypatch, surface):
    monkeypatch.setattr(skill_server, "CONFIG_DIR", tmp_path)
    path = tmp_path / "prompts.json"
    original = _entry("Keep", id="keep", category="notes", description="retain",
                      created_at="2026-01-01", updated_at="2026-01-01",
                      extension={"tags": ["synthetic"]})
    _write(path, {"keep": original}, metadata={"schema_extension": {"enabled": True}})
    path.chmod(0o640)
    manager = _manager(surface, path)
    if surface == "primary":
        assert manager.update_prompt("keep", name="Updated")
    else:
        assert manager.create("KEEP", "updated", "new-category") == "keep"
    saved = json.loads(path.read_text())
    assert saved["metadata"] == {"schema_extension": {"enabled": True}}
    assert saved["prompts"]["keep"]["extension"] == original["extension"]
    assert saved["prompts"]["keep"]["description"] == "retain"
    assert saved["prompts"]["keep"]["created_at"] == "2026-01-01"
    assert saved["prompts"]["keep"]["updated_at"] > "2026-01-01"
    assert path.stat().st_mode & 0o777 == 0o640


@pytest.mark.parametrize("surface", ["primary", "compact"])
def test_returned_records_are_detached_snapshots(tmp_path, monkeypatch, surface):
    monkeypatch.setattr(skill_server, "CONFIG_DIR", tmp_path)
    path = tmp_path / "prompts.json"
    manager = _manager(surface, path)
    _create(manager, surface, "Keep")
    rows = _list(manager, surface)
    rows[0]["content"] = "modified without persistence"
    assert _list(manager, surface)[0]["content"] == "synthetic"
    assert json.loads(path.read_text())["prompts"][rows[0]["id"]]["content"] == "synthetic"


@pytest.mark.parametrize("surface", ["primary", "compact"])
@pytest.mark.parametrize("raw", [
    b'{"prompts":{"same":{"name":"A","content":"one"},"same":{"name":"B","content":"two"}}}',
    b'{"prompts":{"key":{"name":"A","content":"one","content":"two"}}}',
    b'{"prompts":{},"prompts":{}}',
    b'{"version":"unsupported-future","prompts":{}}',
    b'{"prompts":{"bad":[]}}',
    b'{"prompts":{"bad":{"name":"A","content":42}}}',
    b'{"prompts":{"bad":{"name":null,"content":"x"}}}',
    b'{"prompts":{"bad":{"name":"A","content":"x","category":false}}}',
    b'{"prompts":{"bad":{"name":"A","content":"x","id":[]}}}',
    b'{"prompts":{"bad":{"name":"A","content":"x","created_at":999}}}',
    b'{"prompts":{},"extension":NaN}',
])
def test_invalid_or_ambiguous_json_catalog_is_not_accepted(tmp_path, monkeypatch, surface, raw):
    monkeypatch.setattr(skill_server, "CONFIG_DIR", tmp_path)
    path = tmp_path / "prompts.json"
    path.write_bytes(raw)
    with pytest.raises(ValueError):
        _manager(surface, path)
    assert path.read_bytes() == raw


@pytest.mark.parametrize("surface", ["primary", "compact"])
def test_explicit_symlink_catalog_preserves_link_and_updates_exact_target(tmp_path, monkeypatch, surface):
    monkeypatch.setattr(skill_server, "CONFIG_DIR", tmp_path)
    target, alias = tmp_path / "target.json", tmp_path / "alias.json"
    _write(target, {})
    alias.symlink_to(target.name)
    manager = _manager(surface, alias)
    pid = _create(manager, surface, "Keep")
    assert alias.is_symlink()
    assert json.loads(target.read_text())["prompts"][pid]["name"] == "Keep"


@pytest.mark.parametrize("surface", ["primary", "compact"])
def test_symlink_retarget_after_open_does_not_mutate_either_catalog(tmp_path, monkeypatch, surface):
    monkeypatch.setattr(skill_server, "CONFIG_DIR", tmp_path)
    a, b, alias = tmp_path / "a.json", tmp_path / "b.json", tmp_path / "alias.json"
    _write(a, {"a": _entry("A")})
    _write(b, {"b": _entry("B")})
    alias.symlink_to(a.name)
    manager = _manager(surface, alias)
    before = a.read_bytes(), b.read_bytes()
    alias.unlink()
    alias.symlink_to(b.name)
    with pytest.raises((ValueError, OSError)):
        _create(manager, surface, "New")
    assert alias.is_symlink() and alias.resolve() == b
    assert (a.read_bytes(), b.read_bytes()) == before


@pytest.mark.parametrize("surface", ["primary", "compact"])
def test_hardlinked_catalog_is_not_diverged_by_replacement(tmp_path, monkeypatch, surface):
    monkeypatch.setattr(skill_server, "CONFIG_DIR", tmp_path)
    a, b = tmp_path / "a.json", tmp_path / "b.json"
    _write(a, {"a": _entry("A")})
    os.link(a, b)
    before = a.read_bytes()
    manager = _manager(surface, a)
    with pytest.raises((ValueError, OSError)):
        _create(manager, surface, "New")
    assert a.stat().st_ino == b.stat().st_ino and a.read_bytes() == before == b.read_bytes()


@pytest.mark.parametrize("surface", ["primary", "compact"])
@pytest.mark.parametrize("initial", [True, False])
def test_external_catalog_edit_during_serialization_is_not_overwritten(tmp_path, monkeypatch, surface, initial):
    monkeypatch.setattr(skill_server, "CONFIG_DIR", tmp_path)
    path = tmp_path / "prompts.json"
    if initial:
        _write(path, {"old": _entry("Old")})
    manager = _manager(surface, path)
    real_dump = json.dump
    external = {"version": "1.0", "prompts": {"external": _entry("External")}}

    def racing_dump(payload, stream, **kwargs):
        real_dump(payload, stream, **kwargs)
        path.write_text(json.dumps(external), encoding="utf-8")

    monkeypatch.setattr(json, "dump", racing_dump)
    with pytest.raises((ValueError, OSError)):
        _create(manager, surface, "New")
    assert json.loads(path.read_text()) == external


@pytest.mark.parametrize("surface", ["primary", "compact"])
def test_lock_sidecar_symlink_cannot_redirect_or_bypass_transaction(tmp_path, monkeypatch, surface):
    monkeypatch.setattr(skill_server, "CONFIG_DIR", tmp_path)
    path = tmp_path / "prompts.json"
    _write(path, {})
    external = tmp_path / "foreign.txt"
    external.write_text("untouched")
    lock = tmp_path / ".prompts.json.lock"
    lock.symlink_to(external.name)
    before = path.read_bytes()
    manager = _manager(surface, path)
    with pytest.raises((ValueError, OSError)):
        _create(manager, surface, "New")
    assert external.read_text() == "untouched" and lock.is_symlink() and path.read_bytes() == before


@pytest.mark.parametrize("surface", ["primary", "compact"])
def test_postpublication_directory_sync_failure_reports_uncertain_commit_not_success(tmp_path, monkeypatch, surface):
    monkeypatch.setattr(skill_server, "CONFIG_DIR", tmp_path)
    path = tmp_path / "prompts.json"
    manager = _manager(surface, path)
    real_fsync = os.fsync

    def fail_directory_sync(fd):
        if stat.S_ISDIR(os.fstat(fd).st_mode):
            raise OSError("synthetic directory sync failure")
        return real_fsync(fd)

    monkeypatch.setattr(os, "fsync", fail_directory_sync)
    with pytest.raises((ValueError, OSError), match="(?i)(unverified|uncertain|verify|确认)"):
        _create(manager, surface, "Possibly committed")
    # A late durability failure must not lie that the visible replacement was rolled back.
    assert [row["name"] for row in _list(manager, surface)] == ["Possibly committed"]


def test_default_catalog_seed_never_overwrites_a_concurrently_created_library(tmp_path, monkeypatch):
    path = tmp_path / "prompts.json"
    _configure(monkeypatch, path)
    winner = {"prompts": {"winner": _entry("Winner")}}

    class Resource:
        def is_file(self):
            return True

        def read_text(self, **_kwargs):
            path.write_text(json.dumps(winner), encoding="utf-8")
            return json.dumps({"prompts": {"seed": _entry("Seed")}})

    monkeypatch.setattr(skill_server, "DEFAULT_PROMPTS_FILE", Resource())
    skill_server._init_default_prompts()
    assert json.loads(path.read_text()) == winner


def test_invalid_seed_is_never_published(tmp_path, monkeypatch):
    path = tmp_path / "prompts.json"
    _configure(monkeypatch, path)

    class Resource:
        def is_file(self):
            return True

        def read_text(self, **_kwargs):
            return '{"prompts":'

    monkeypatch.setattr(skill_server, "DEFAULT_PROMPTS_FILE", Resource())
    with pytest.raises(ValueError):
        skill_server._init_default_prompts()
    assert not path.exists()


@pytest.mark.parametrize("surface", ["primary", "compact"])
def test_tool_errors_never_echo_prompt_content_or_raw_paths(tmp_path, monkeypatch, caplog, surface):
    path = tmp_path / "prompts.json"
    _configure(monkeypatch, path)
    secret = "synthetic-private-prompt-body-or-path"

    def explode(*_args, **_kwargs):
        raise RuntimeError(secret)

    if surface == "primary":
        monkeypatch.setattr(primary, "get_prompt_manager", explode)
        text = asyncio.run(_primary_tool("list"))
    else:
        monkeypatch.setattr(skill_server, "get_prompts", explode)
        text = asyncio.run(skill_server.prompts("list"))[0].text
    assert "失败" in text or "Error:" in text
    assert secret not in text and secret not in caplog.text


def test_prompt_detail_fence_does_not_break_when_content_contains_backticks(tmp_path, monkeypatch):
    path = tmp_path / "prompts.json"
    _configure(monkeypatch, path)
    prompt_id = primary.get_prompt_manager().create_prompt("Markdown", "first\n```\nlast")
    text = asyncio.run(_primary_tool("get", prompt_id=prompt_id))
    assert "````\nfirst\n```\nlast\n````" in text


def _process_create(path, surface, ready, start, result):
    # The child receives only a synthetic path and never invokes an upstream tool.
    manager = _manager(surface, Path(path))
    ready.put(surface)
    if not start.wait(8):
        result.put("start timeout")
        return
    try:
        for i in range(12):
            _create(manager, surface, f"{surface}-{i}")
        result.put("ok")
    except Exception as error:
        result.put(type(error).__name__)


def test_concurrent_distinct_processes_do_not_lose_cross_surface_commits(tmp_path, monkeypatch):
    monkeypatch.setattr(skill_server, "CONFIG_DIR", tmp_path)
    path = tmp_path / "prompts.json"
    ctx = multiprocessing.get_context("fork")
    ready, result, start = ctx.Queue(), ctx.Queue(), ctx.Event()
    children = [ctx.Process(target=_process_create, args=(str(path), surface, ready, start, result))
                for surface in ("primary", "compact")]
    try:
        for child in children:
            child.start()
        assert {ready.get(timeout=6), ready.get(timeout=6)} == {"primary", "compact"}
        start.set()
        assert [result.get(timeout=10), result.get(timeout=10)] == ["ok", "ok"]
        for child in children:
            child.join(timeout=3)
            assert child.exitcode == 0
        saved = json.loads(path.read_text())["prompts"]
        assert {entry["name"] for entry in saved.values()} == {
            f"{surface}-{i}" for surface in ("primary", "compact") for i in range(12)
        }
    finally:
        for child in children:
            if child.is_alive():
                child.terminate()
            child.join(timeout=3)


@pytest.mark.parametrize("surface", ["primary", "compact"])
def test_missing_parent_delete_does_not_create_a_catalog_or_directory(tmp_path, monkeypatch, surface):
    monkeypatch.setattr(skill_server, "CONFIG_DIR", tmp_path)
    path = tmp_path / "not-created" / "prompts.json"
    manager = _manager(surface, path)
    assert (manager.delete_prompt("absent") if surface == "primary" else manager.delete("absent")) is False
    if surface == "primary":
        assert manager.update_prompt("absent", content="unused") is False
    assert not path.parent.exists()


def test_primary_uuid_collision_preserves_both_entries(tmp_path, monkeypatch):
    import uuid
    path = tmp_path / "prompts.json"
    first_id = uuid.UUID("00000000-0000-4000-8000-000000000001")
    second_id = uuid.UUID("00000000-0000-4000-8000-000000000002")
    existing = _entry("Keep", id=str(first_id), created_at="2026-01-01")
    _write(path, {str(first_id): existing})
    generated = iter((first_id, second_id))
    monkeypatch.setattr(uuid, "uuid4", lambda: next(generated))
    manager = _primary(path)
    assert manager.create_prompt("New", "new synthetic") == str(second_id)
    assert manager.get_prompt(str(first_id)) == existing
    assert len(manager.list_prompts()) == 2


@pytest.mark.parametrize("surface", ["primary", "compact"])
def test_replace_that_commits_then_reports_error_is_uncertain_and_readable(tmp_path, monkeypatch, surface):
    monkeypatch.setattr(skill_server, "CONFIG_DIR", tmp_path)
    path = tmp_path / "prompts.json"
    manager = _manager(surface, path)
    _create(manager, surface, "First")
    real_replace = os.replace

    def commit_then_fail(*args, **kwargs):
        real_replace(*args, **kwargs)
        raise OSError("synthetic lost acknowledgement")

    monkeypatch.setattr(os, "replace", commit_then_fail)
    with pytest.raises((ValueError, OSError), match="(?i)unverified"):
        _create(manager, surface, "Possibly committed")
    assert {item["name"] for item in _list(manager, surface)} == {"First", "Possibly committed"}


@pytest.mark.parametrize("surface", ["primary", "compact"])
def test_lock_inode_replacement_during_mutation_refuses_publication(tmp_path, monkeypatch, surface):
    monkeypatch.setattr(skill_server, "CONFIG_DIR", tmp_path)
    path = tmp_path / "prompts.json"
    _write(path, {})
    original = path.read_bytes()
    manager = _manager(surface, path)
    real_dump = json.dump
    lock = tmp_path / ".prompts.json.lock"

    def replace_lock(data, stream, **kwargs):
        real_dump(data, stream, **kwargs)
        lock.rename(tmp_path / "old-lock")
        lock.write_bytes(b"foreign")

    monkeypatch.setattr(json, "dump", replace_lock)
    with pytest.raises((ValueError, OSError)):
        _create(manager, surface, "New")
    assert path.read_bytes() == original
    assert lock.read_bytes() == b"foreign"


def test_seed_losing_atomic_initial_publication_preserves_winner(tmp_path, monkeypatch):
    path = tmp_path / "prompts.json"
    _configure(monkeypatch, path)
    winner = {"prompts": {"winner": _entry("Winner")}}
    seed = tmp_path / "seed.json"
    _write(seed, {"seed": _entry("Seed")})
    monkeypatch.setattr(skill_server, "DEFAULT_PROMPTS_FILE", seed)
    real_link = os.link

    def create_winner(*args, **kwargs):
        path.write_text(json.dumps(winner))
        return real_link(*args, **kwargs)

    monkeypatch.setattr(os, "link", create_winner)
    skill_server._init_default_prompts()
    assert json.loads(path.read_text()) == winner


@pytest.mark.parametrize("surface", ["primary", "compact"])
def test_persistent_lock_is_bounded_and_does_not_mutate_when_another_writer_holds_it(tmp_path, monkeypatch, surface):
    import fcntl
    from src.services import prompt_catalog

    monkeypatch.setattr(prompt_catalog, "LOCK_WAIT_SECONDS", 0.05)
    monkeypatch.setattr(skill_server, "CONFIG_DIR", tmp_path)
    path = tmp_path / "prompts.json"
    _write(path, {})
    before = path.read_bytes()
    manager = _manager(surface, path)
    lock = tmp_path / ".prompts.json.lock"
    with lock.open("wb") as stream:
        fcntl.flock(stream.fileno(), fcntl.LOCK_EX)
        try:
            with pytest.raises(OSError, match="busy"):
                _create(manager, surface, "Blocked")
        finally:
            fcntl.flock(stream.fileno(), fcntl.LOCK_UN)
    assert before == path.read_bytes() and lock.read_bytes() == b""
    assert _create(manager, surface, "After release")


@pytest.mark.parametrize("surface", ["primary", "compact"])
def test_read_only_empty_library_does_not_create_lock_or_prompt_file(tmp_path, monkeypatch, surface):
    monkeypatch.setattr(skill_server, "CONFIG_DIR", tmp_path)
    path = tmp_path / "prompts.json"
    manager = _manager(surface, path)
    assert _list(manager, surface) == []
    assert list(tmp_path.iterdir()) == []


def test_concurrent_threads_edit_same_canonical_library_through_aliases(tmp_path, monkeypatch):
    monkeypatch.setattr(skill_server, "CONFIG_DIR", tmp_path)
    path, alias = tmp_path / "prompts.json", tmp_path / "alias.json"
    _write(path, {})
    alias.symlink_to(path.name)
    barrier = threading.Barrier(6)
    failures = []

    def writer(index):
        try:
            surface = "primary" if index % 2 else "compact"
            manager = _manager(surface, path if index % 2 else alias)
            barrier.wait(timeout=3)
            for number in range(5):
                _create(manager, surface, f"thread-{index}-{number}")
        except Exception as error:
            failures.append(type(error).__name__)

    threads = [threading.Thread(target=writer, args=(i,)) for i in range(6)]
    for item in threads:
        item.start()
    for item in threads:
        item.join(timeout=10)
    assert not failures and not any(item.is_alive() for item in threads)
    assert len(_primary(path).list_prompts()) == 30
    assert alias.is_symlink()
    assert not (tmp_path / ".alias.json.lock").exists()


def test_catalog_size_cap_blocks_oversize_output_without_replacing_original(tmp_path, monkeypatch):
    from src.services import prompt_catalog
    path = tmp_path / "prompts.json"
    _write(path, {})
    manager = _primary(path)
    original = path.read_bytes()
    monkeypatch.setattr(prompt_catalog, "MAX_CATALOG_BYTES", 128)
    with pytest.raises(ValueError, match="size limit"):
        manager.create_prompt("Large", "x" * 4096)
    assert path.read_bytes() == original
    assert not list(tmp_path.glob(".prompts.json.*.tmp"))


def test_staging_fd_closed_even_when_initial_descriptor_verification_fails(tmp_path, monkeypatch):
    path = tmp_path / "prompts.json"
    _write(path, {})
    original = path.read_bytes()
    manager = _primary(path)
    opened = []
    real_open, real_fstat = os.open, os.fstat

    def tracked_open(name, *args, **kwargs):
        fd = real_open(name, *args, **kwargs)
        if str(name).endswith(".tmp"):
            opened.append(fd)
        return fd

    def failed_stage_fstat(fd):
        if fd in opened:
            raise OSError("synthetic initial descriptor failure")
        return real_fstat(fd)

    with monkeypatch.context() as patch:
        patch.setattr(os, "open", tracked_open)
        patch.setattr(os, "fstat", failed_stage_fstat)
        with pytest.raises(OSError):
            manager.create_prompt("New", "synthetic")
    assert len(opened) == 1
    with pytest.raises(OSError):
        real_fstat(opened[0])
    assert path.read_bytes() == original


def test_default_seed_does_not_follow_dangling_catalog_symlink(tmp_path, monkeypatch):
    alias, outside = tmp_path / "prompts.json", tmp_path / "unrequested.json"
    alias.symlink_to(outside.name)
    _configure(monkeypatch, alias)
    default = tmp_path / "seed.json"
    _write(default, {"seed": _entry("Seed")})
    monkeypatch.setattr(skill_server, "DEFAULT_PROMPTS_FILE", default)
    with pytest.raises(OSError):
        skill_server._init_default_prompts()
    assert alias.is_symlink() and not outside.exists()


def test_relative_manager_path_is_bound_at_creation_not_future_working_directory(tmp_path, monkeypatch):
    first, second = tmp_path / "first", tmp_path / "second"
    first.mkdir()
    second.mkdir()
    monkeypatch.chdir(first)
    manager = primary.PromptManager("prompts.json")
    monkeypatch.chdir(second)
    pid = manager.create_prompt("Keep", "synthetic")
    assert json.loads((first / "prompts.json").read_text())["prompts"][pid]["name"] == "Keep"
    assert not (second / "prompts.json").exists()


def test_distinct_default_locations_stay_independent(tmp_path, monkeypatch):
    primary_dir, compact_dir = tmp_path / "primary", tmp_path / "compact"
    primary_dir.mkdir()
    monkeypatch.chdir(primary_dir)
    monkeypatch.setattr(skill_server, "CONFIG_DIR", compact_dir)
    monkeypatch.setattr(skill_server, "PROMPTS_FILE", compact_dir / "prompts.json")
    monkeypatch.setattr(skill_server, "_prompt_manager", None)
    monkeypatch.setattr(primary, "_prompt_manager", None)
    primary.get_prompt_manager().create_prompt("Primary only", "synthetic")
    skill_server.get_prompts().create("Compact only", "synthetic")
    assert [row["name"] for row in primary.get_prompt_manager().list_prompts()] == ["Primary only"]
    assert [row["name"] for row in skill_server.get_prompts().list_all()] == ["Compact only"]


def test_nonregular_catalog_is_rejected_without_blocking(tmp_path):
    path = tmp_path / "prompts.json"
    os.mkfifo(path)
    with pytest.raises(ValueError):
        _primary(path)


def test_substituted_staging_name_does_not_overwrite_catalog_or_delete_foreign_stage(tmp_path, monkeypatch):
    path = tmp_path / "prompts.json"
    _write(path, {})
    previous = path.read_bytes()
    manager = _primary(path)
    real_dump = json.dump
    substitute = []

    def replace_stage(data, stream, **kwargs):
        real_dump(data, stream, **kwargs)
        staging = next(tmp_path.glob(".prompts.json.*.tmp"))
        foreign = tmp_path / "foreign"
        foreign.write_bytes(b"unrelated synthetic data")
        os.replace(foreign, staging)
        substitute.append(staging)

    monkeypatch.setattr(json, "dump", replace_stage)
    with pytest.raises((ValueError, OSError)):
        manager.create_prompt("New", "synthetic")
    assert path.read_bytes() == previous
    assert substitute[0].read_bytes() == b"unrelated synthetic data"


def test_nonempty_existing_lock_sidecar_is_not_repurposed_or_truncated(tmp_path):
    path = tmp_path / "prompts.json"
    _write(path, {})
    lock = tmp_path / ".prompts.json.lock"
    lock.write_text("unrelated synthetic data")
    original = path.read_bytes()
    with pytest.raises(OSError):
        _primary(path).create_prompt("New", "synthetic")
    assert path.read_bytes() == original and lock.read_text() == "unrelated synthetic data"


def test_primary_and_full_compact_prompt_tool_wire_contract_remains_local(tmp_path):
    import subprocess
    import sys

    # Listing registrations does not run a server lifespan or contact any
    # account. The separate interpreter keeps optional profile globals isolated.
    environment = dict(os.environ, GEMINI_TOOLS="prompts", GEMINI_SKILL_MODE="full",
                       GEMINI_CONFIG_DIR=str(tmp_path / "config"),
                       GEMINI_BROWSER_AUTO_LOAD="false", GEMINI_AUTO_REFRESH="false")
    program = """
import socket
def forbidden(*args, **kwargs):
    raise AssertionError("Actual networking is forbidden")
socket.getaddrinfo = forbidden
socket.socket.connect = forbidden
socket.socket.connect_ex = forbidden
import asyncio
from src import server, skill_server
async def run():
    primary = {t.name: t for t in await server.mcp.list_tools()}["gemini_manage_prompts"]
    compact = {t.name: t for t in await skill_server.mcp.list_tools()}["prompts"]
    for tool in (primary, compact):
        assert tool.annotations.destructive_hint is True
        assert tool.annotations.open_world_hint is False
    assert primary.input_schema["properties"]["action"]["enum"] == [
        "list", "list_categories", "get", "create", "update", "delete"
    ]
    assert compact.input_schema["properties"]["action"]["enum"] == ["list", "get", "create", "delete"]
asyncio.run(run())
"""
    completed = subprocess.run([sys.executable, "-c", program], env=environment,
                               capture_output=True, text=True, timeout=20)
    assert completed.returncode == 0, completed.stderr
