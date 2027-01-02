"""Exact local prompt data/selection/presentation contracts, no remote services."""
from __future__ import annotations

import asyncio
from copy import deepcopy
import hashlib
import json
import math
from pathlib import Path

import pytest

from src import skill_server
from src.adapters.mcp_sdk import MCPServer
from src.services import prompt_catalog as catalog
from src.tools import prompts as primary


def _write(path: Path, records: dict, **fields):
    path.write_text(json.dumps({"version": "1.0", "prompts": records, **fields}, ensure_ascii=True), encoding="utf-8")


def _entry(name, content="synthetic text", **fields):
    return {"name": name, "content": content, **fields}


def _managers(path):
    return primary.PromptManager(str(path)), skill_server.PromptManager(path)


def _setup(monkeypatch, path):
    a, b = _managers(path)
    monkeypatch.setattr(primary, "_prompt_manager", a)
    monkeypatch.setattr(skill_server, "_prompt_manager", b)
    return a, b


async def _call_primary(action, **kwargs):
    server = MCPServer("synthetic-prompt-projection")
    primary.register_prompts_tools(server)
    return (await server.call_tool("gemini_manage_prompts", {"action": action, **kwargs})).content


@pytest.mark.parametrize("raw", [
    b'{"prompts":{},"extension":1e999}',
    b'{"prompts":{},"extension":-1e999}',
    b'{"prompts":{},"extension":1e-999}',
    b'{"prompts":{},"extension":9007199254740993.0}',
    b'{"prompts":{},"extension":0.12345678901234567890123456789}',
    br'{"prompts":{"a":{"name":"\ud800","content":"text"}}}',
    br'{"prompts":{"a":{"name":"A","content":"\udfff"}}}',
    br'{"prompts":{},"extension":{"\ud801":"value"}}',
    br'{"prompts":{},"extension":["\udfff"]}',
    b'{"prompts":{},"extension":' + b'[' * 300 + b'0' + b']' * 300 + b'}',
])
@pytest.mark.parametrize("compact", [False, True])
def test_nonroundtrippable_json_is_rejected_before_any_write(tmp_path, raw, compact):
    path = tmp_path / "prompts.json"
    path.write_bytes(raw)
    with pytest.raises(catalog.PromptCatalogError):
        (skill_server.PromptManager(path) if compact else primary.PromptManager(str(path)))
    assert path.read_bytes() == raw
    assert list(tmp_path.iterdir()) == [path]


def test_normal_json_extensions_and_unicode_roundtrip_without_mutating_semantics(tmp_path):
    path = tmp_path / "prompts.json"
    raw = br'{"version":"1.0","prompts":{"a":{"name":"A","content":"\ud83d\ude00","extension":{"x":true,"y":1.0,"z":-0.0,"decimal":0.1}}},"ext":[1,1.2e-20,"\ud83c\udf27"]}'
    path.write_bytes(raw)
    a, b = _managers(path)
    assert a.get_prompt("a")["content"] == "😀"
    assert b.create("New", "synthetic") == "new"
    saved = json.loads(path.read_bytes())
    assert type(saved["prompts"]["a"]["extension"]["x"]) is bool
    assert type(saved["prompts"]["a"]["extension"]["y"]) is float
    assert math.copysign(1.0, saved["prompts"]["a"]["extension"]["z"]) == -1.0
    assert saved["ext"] == [1, 1.2e-20, "🌧"]


@pytest.mark.parametrize("original,changed", [(True, 1), (False, 0), (1, 1.0), (0.0, -0.0), (-0.0, 0.0)])
def test_staged_numeric_types_and_signed_zero_cannot_silently_change_extension(tmp_path, monkeypatch, original, changed):
    path = tmp_path / "prompts.json"
    _write(path, {"keep": _entry("Keep", extension={"nested": [original]})})
    before = path.read_bytes()
    mgr = primary.PromptManager(str(path))
    real_dump = json.dump

    def corrupt(document, stream, **kwargs):
        copy = deepcopy(document)
        copy["prompts"]["keep"]["extension"]["nested"][0] = changed
        real_dump(copy, stream, **kwargs)

    monkeypatch.setattr(json, "dump", corrupt)
    with pytest.raises((ValueError, OSError)):
        mgr.create_prompt("New", "synthetic")
    assert path.read_bytes() == before


def test_exact_category_filter_and_counts_use_current_snapshot(tmp_path, monkeypatch):
    path = tmp_path / "prompts.json"
    _write(path, {"without": _entry("No category"), "empty": _entry("Empty category", category=""),
                  "work": _entry("Work", category="notes")})
    a, _ = _setup(monkeypatch, path)
    assert {row["id"] for row in a.list_prompts(None)} == {"without", "empty", "work"}
    assert {row["id"] for row in a.list_prompts("")} == {"without", "empty"}
    assert a.category_counts() == {"": 2, "notes": 1}
    content = asyncio.run(_call_primary("list", category=""))[0]
    assert "Work" not in content.text and "No category" in content.text
    assert content.meta["prompt_catalog"]["category"] == ""
    assert {row["id"] for row in content.meta["prompt_catalog"]["items"]} == {"without", "empty"}


def test_created_order_respects_offsets_and_unknown_timestamps(tmp_path, monkeypatch):
    path = tmp_path / "prompts.json"
    _write(path, {
        "late": _entry("Late UTC", created_at="2026-01-01T00:30:00Z"),
        "early": _entry("Earlier offset", created_at="2026-01-01T01:00:00+02:00"),
        "legacy": _entry("Legacy", created_at="2026-01-01T00:15:00"),
        "unknown": _entry("Unknown", created_at="not a timestamp"),
        "missing": _entry("Missing"),
    })
    a, _ = _setup(monkeypatch, path)
    assert [row["id"] for row in a.list_prompts()] == ["late", "legacy", "early", "missing", "unknown"]
    assert a.get_prompt("early")["created_at"] == "2026-01-01T01:00:00+02:00"


def test_exact_id_and_category_counts_do_not_materialize_unrelated_records(tmp_path, monkeypatch):
    path = tmp_path / "prompts.json"
    _write(path, {"a": _entry("A", category="one"), "b": _entry("B", "x" * 10000, category="two")})
    mgr = primary.PromptManager(str(path))
    original = catalog._view
    calls = []

    def count(key, row):
        calls.append(key)
        return original(key, row)

    monkeypatch.setattr(catalog, "_view", count)
    assert mgr.get_prompt("a")["name"] == "A" and calls == ["a"]
    calls.clear()
    assert mgr.category_counts() == {"one": 1, "two": 1} and calls == []
    assert [r["id"] for r in mgr.list_prompts("one")] == ["a"] and calls == ["a"]


@pytest.mark.parametrize("compact", [False, True])
@pytest.mark.parametrize("name,body", [("   ", "text"), ("\n\t", "text"), ("Name", " \r\n\t")])
def test_blank_creates_are_rejected_before_sidecar_or_catalog(tmp_path, compact, name, body):
    path = tmp_path / "prompts.json"
    a, b = _managers(path)
    with pytest.raises(catalog.PromptCatalogError):
        b.create(name, body) if compact else a.create_prompt(name, body)
    assert not path.exists() and not list(tmp_path.iterdir())


def test_primary_noop_update_does_not_rewrite_timestamp_or_file(tmp_path):
    path = tmp_path / "prompts.json"
    a, _ = _managers(path)
    key = a.create_prompt("Name", "body", category="notes")
    before, inode, timestamp = path.read_bytes(), path.stat().st_ino, a.get_prompt(key)["updated_at"]
    assert a.update_prompt(key, content="body")
    assert a.update_prompt(key)
    assert path.read_bytes() == before and path.stat().st_ino == inode
    assert a.get_prompt(key)["updated_at"] == timestamp
    assert a.update_prompt(key, name="", content="", category="", description="")
    assert a.get_prompt(key)["name"] == "" and a.get_prompt(key)["content"] == ""


def test_compact_upsert_omitted_category_preserves_existing_and_reports_actual_outcome(tmp_path, monkeypatch):
    path = tmp_path / "prompts.json"
    a, b = _setup(monkeypatch, path)
    created = asyncio.run(skill_server.prompts(action="create", name="Name", content="old", category="notes"))[0]
    assert created.text == "Created: Name"
    assert created.meta["prompt_catalog"]["outcome"] == "created"
    key = b.get_by_name("Name")["id"]
    updated = asyncio.run(skill_server.prompts(action="create", name="Name", content="new"))[0]
    assert updated.text == "Updated: Name"
    assert updated.meta["prompt_catalog"]["outcome"] == "updated"
    assert a.get_prompt(key)["category"] == "notes" and a.get_prompt(key)["content"] == "new"
    before, inode = path.read_bytes(), path.stat().st_ino
    unchanged = asyncio.run(skill_server.prompts(action="create", name="Name", content="new"))[0]
    assert unchanged.text == "Unchanged: Name"
    assert unchanged.meta["prompt_catalog"]["outcome"] == "unchanged"
    assert path.read_bytes() == before and path.stat().st_ino == inode


@pytest.mark.parametrize("compact", [False, True])
def test_explicit_empty_category_is_not_replaced_with_default(tmp_path, monkeypatch, compact):
    path = tmp_path / "prompts.json"
    a, b = _setup(monkeypatch, path)
    if compact:
        reply = asyncio.run(skill_server.prompts(action="create", name="Name", content="synthetic", category=""))[0]
        row = b.get_by_name("Name")
    else:
        reply = asyncio.run(_call_primary("create", name="Name", content="synthetic", category=""))[0]
        row, = a.list_prompts()
    assert row["category"] == ""
    assert a.category_counts() == {"": 1}
    assert reply.meta["prompt_catalog"]["category"] == ""


@pytest.mark.parametrize("name,alias", [("Straße", "STRASSE"), ("résumé", "re\u0301sume\u0301"), ("οσ", "ος")])
@pytest.mark.parametrize("action", ["get", "create", "delete"])
def test_unicode_equivalent_nonlegacy_alias_cannot_select_or_create_a_different_prompt(tmp_path, monkeypatch, name, alias, action):
    path = tmp_path / "prompts.json"
    _write(path, {"actual": _entry(name, "private synthetic existing", id="actual")})
    a, b = _setup(monkeypatch, path)
    original = path.read_bytes()
    reply = asyncio.run(skill_server.prompts(action=action, name=alias, content="new"))[0]
    assert reply.text.startswith("Error:") and "equivalent" in reply.text.lower()
    assert "private synthetic existing" not in reply.text
    assert a.get_prompt("actual")["content"] == "private synthetic existing"
    assert path.read_bytes() == original
    assert b.get_by_name(name)["id"] == "actual"


@pytest.mark.parametrize("action", ["get", "create", "delete"])
def test_unicode_equivalent_existing_names_are_ambiguous_even_with_one_legacy_match(tmp_path, monkeypatch, action):
    path = tmp_path / "prompts.json"
    _write(path, {"one": _entry("Straße", "first"), "two": _entry("STRASSE", "second")})
    a, _ = _setup(monkeypatch, path)
    original = path.read_bytes()
    reply = asyncio.run(skill_server.prompts(action=action, name="Straße", content="changed"))[0]
    assert "ambiguous" in reply.text.lower() and path.read_bytes() == original
    assert a.get_prompt("one")["content"] == "first" and a.get_prompt("two")["content"] == "second"


@pytest.mark.parametrize("compact", [False, True])
def test_list_metadata_identifies_exact_names_and_ids_without_body_or_fake_rows(tmp_path, monkeypatch, compact):
    path = tmp_path / "prompts.json"
    name = "Name\n2. fake entry"
    key = "odd\nID"
    _write(path, {key: _entry(name, "synthetic body must not appear on a list", category="notes\r\nmore",
                              description="desc\n4. fake description")})
    _setup(monkeypatch, path)
    reply = (asyncio.run(skill_server.prompts(action="list")) if compact else asyncio.run(_call_primary("list")))[0]
    assert "\n2. fake entry" not in reply.text and "\n4. fake description" not in reply.text
    assert "\\n2. fake entry" in reply.text
    assert "synthetic body must not appear" not in reply.text
    meta = reply.meta["prompt_catalog"]
    assert meta["count"] == 1 and meta["items"][0]["id"] == key and meta["items"][0]["name"] == name
    assert "content" not in meta["items"][0]


@pytest.mark.parametrize("compact", [False, True])
def test_detail_keeps_exact_body_and_literal_metadata_with_digest(tmp_path, monkeypatch, compact):
    path = tmp_path / "prompts.json"
    name = "Name\n# fake heading"
    body = "First\r\n" + "`" * 120 + "\nlast"
    _write(path, {"odd": _entry(name, body, category="cat\nwrong")})
    _setup(monkeypatch, path)
    blocks = asyncio.run(skill_server.prompts(action="get", name=name)) if compact else asyncio.run(_call_primary("get", prompt_id="odd"))
    assert "\n# fake heading" not in blocks[0].text
    assert body in "\n".join(block.text for block in blocks)
    meta = blocks[0].meta["prompt_catalog"]
    assert meta["prompt_id"] == "odd" and meta["name"] == name
    assert meta["content_sha256"] == hashlib.sha256(body.encode()).hexdigest()
    assert meta["content_size_bytes"] == len(body.encode())
    assert len(blocks[0].text) < len(body) + 400


def test_pathological_fence_runs_use_separate_exact_body_instead_of_unbounded_wrapping(tmp_path, monkeypatch):
    path = tmp_path / "prompts.json"
    body = "`" * 1024 + "\n" + "~" * 1024 + "\nlast"
    _write(path, {"odd": _entry("Name", body)})
    _setup(monkeypatch, path)
    blocks = asyncio.run(_call_primary("get", prompt_id="odd"))
    assert len(blocks) == 2 and blocks[1].text == body and len(blocks[0].text) < 500
    assert blocks[0].meta["prompt_catalog"]["content_delivery"] == "separate_text"


def test_noop_observation_cannot_report_old_catalog_after_external_edit(tmp_path):
    path = tmp_path / "prompts.json"
    _write(path, {"a": _entry("Old")})
    storage = catalog.PromptCatalog(path)

    def change(_records):
        _write(path, {"new": _entry("External")})
        return "unchanged", False

    with pytest.raises(catalog.PromptConflict, match="no-op"):
        storage.mutate(change)
    assert json.loads(path.read_bytes())["prompts"] == {"new": _entry("External")}


def test_compact_list_marks_equivalent_names_and_exact_ids_without_disclosing_bodies(tmp_path, monkeypatch):
    path = tmp_path / "prompts.json"
    _write(path, {"one": _entry("Straße", "private body one"), "two": _entry("STRASSE", "private body two")})
    _setup(monkeypatch, path)
    block = asyncio.run(skill_server.prompts(action="list"))[0]
    assert block.text.count("ambiguous name") == 2
    assert "ID: one" in block.text and "ID: two" in block.text
    assert "private body" not in block.text
    rows = block.meta["prompt_catalog"]["items"]
    assert {row["id"] for row in rows} == {"one", "two"}
    assert all(row["ambiguous_name"] and "content" not in row for row in rows)


def test_primary_update_and_delete_report_exact_committed_or_unchanged_receipt(tmp_path, monkeypatch):
    path = tmp_path / "prompts.json"
    a, _ = _setup(monkeypatch, path)
    key = a.create_prompt("Original", "body", category="notes")
    before = path.read_bytes()
    unchanged = asyncio.run(_call_primary("update", prompt_id=key, content="body"))[0]
    assert "无需更改" in unchanged.text
    assert unchanged.meta["prompt_catalog"]["outcome"] == "unchanged" and path.read_bytes() == before
    updated = asyncio.run(_call_primary("update", prompt_id=key, name="New", category=""))[0]
    assert updated.meta["prompt_catalog"]["outcome"] == "updated"
    assert updated.meta["prompt_catalog"]["prompt_id"] == key and updated.meta["prompt_catalog"]["category"] == ""
    deleted = asyncio.run(_call_primary("delete", prompt_id=key))[0]
    assert deleted.meta["prompt_catalog"]["outcome"] == "deleted"
    assert deleted.meta["prompt_catalog"]["name"] == "New" and not a.list_prompts()


def test_compact_delete_reports_actual_matched_catalog_key_and_display_name(tmp_path, monkeypatch):
    path = tmp_path / "prompts.json"
    _write(path, {"import-id": _entry("Draft", id="foreign", category="notes"),
                  "foreign": _entry("Keep", id="foreign")})
    a, _ = _setup(monkeypatch, path)
    deleted = asyncio.run(skill_server.prompts(action="delete", name="DRAFT"))[0]
    assert deleted.text == "Deleted: Draft"
    assert deleted.meta["prompt_catalog"]["prompt_id"] == "import-id"
    assert deleted.meta["prompt_catalog"]["name"] == "Draft"
    assert deleted.meta["prompt_catalog"]["outcome"] == "deleted"
    assert a.get_prompt("import-id") is None and a.get_prompt("foreign")["name"] == "Keep"


def test_compact_legacy_missing_category_remains_missing_when_unspecified(tmp_path, monkeypatch):
    path = tmp_path / "prompts.json"
    _write(path, {"a": _entry("Name", "old", id="a")})
    a, _ = _setup(monkeypatch, path)
    saved = asyncio.run(skill_server.prompts(action="create", name="Name", content="new"))[0]
    assert saved.meta["prompt_catalog"]["category"] is None
    assert "category" not in a.get_prompt("a") and a.category_counts() == {"": 1}


def test_prompt_view_nested_extension_is_only_a_detached_snapshot(tmp_path):
    path = tmp_path / "prompts.json"
    _write(path, {"a": _entry("Name", extension={"nested": [1, {"text": "keep"}]})})
    a, b = _managers(path)
    read = a.get_prompt("a")
    read["extension"]["nested"][1]["text"] = "not saved"
    assert b.get_by_name("Name")["extension"]["nested"][1]["text"] == "keep"


@pytest.mark.parametrize("compact", [False, True])
def test_blank_tool_create_never_writes_a_catalog(tmp_path, monkeypatch, compact):
    path = tmp_path / "prompts.json"
    _setup(monkeypatch, path)
    blocks = asyncio.run(skill_server.prompts(action="create", name=" ", content="body")) if compact else asyncio.run(
        _call_primary("create", name=" ", content="body"))
    assert "nonblank" in blocks[0].text.lower()
    assert not list(tmp_path.iterdir())
