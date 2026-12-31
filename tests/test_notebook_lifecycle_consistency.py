"""Synthetic evidence regressions for native Notebook and NotebookLM lifecycle."""
import asyncio
import json
import os
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from gemini_web_core.infrastructure.rpc_contracts import get_contract
from src.domain import OperationState
from src.domain.notebooklm import NotebookLMNotebook
from src.services import notebook_admin, notebooks
from src.services.notebook_admin import NotebookAdminDependencies, NotebookAdminService
from src.services.notebooklm import NotebookLMService, NotebookLMServiceDependencies


@pytest.fixture(autouse=True)
def synthetic_account(monkeypatch):
    monkeypatch.setenv("GEMINI_PSID", "synthetic-notebook-r14")


def response(key, *bodies, status=200, rejection=None):
    rpc_id = get_contract(key).rpc_id
    return SimpleNamespace(status_code=status, text=json.dumps([
        ["wrb.fr", rpc_id, json.dumps(body), None, None, [rejection] if rejection else None]
        for body in bodies
    ]))


def metadata(identity="project", *, sources=()):
    return {"notebook_id": identity, "title": "Synthetic", "sources": list(sources)}


def source(identity="src", **kw):
    return {"source_id": identity, "title": "Synthetic source", "state": 2, **kw}


def project(identity="project"):
    return {"id": identity, "title": "Synthetic", "project_type": 2, "project_subtype": 1}


def receipt(status="success", value=None):
    return SimpleNamespace(status=status, value=value)


@pytest.mark.parametrize("rows", [
    [{"changed": "shape"}],
    [[None, ["Synthetic"]]],
    [[" ", ["Synthetic"]]],
    [["project", ["One"]], ["project", ["Two"]]],
    [["project/..", ["Synthetic"]]],
])
def test_native_catalog_rejects_invalid_or_duplicate_identities(rows):
    client = SimpleNamespace(_batch_execute=AsyncMock(return_value=response(
        "notebooks.list", [None, None, rows],
    )))
    with pytest.raises(notebooks.NotebookChatReadError):
        asyncio.run(notebooks.fetch_native_notebooks(client))


def test_catalog_does_not_return_data_after_account_switch(monkeypatch):
    async def call(*args, **kwargs):
        monkeypatch.setenv("GEMINI_PSID", "different-synthetic-account")
        return response("notebooks.list", [None, None, [["project", ["Foreign title"]]]])
    client = SimpleNamespace(_batch_execute=AsyncMock(side_effect=call))
    with pytest.raises(PermissionError):
        asyncio.run(notebooks.fetch_native_notebooks(client))
    assert client._batch_execute.await_count == 1


def test_pagination_stops_at_first_account_switch(monkeypatch):
    async def page(*args, **kw):
        if client._batch_execute.await_count == 1:
            monkeypatch.setenv("GEMINI_PSID", "different-synthetic-account")
            return response("notebooks.chats", [None, "next", [["c_one", "First"]]])
        return response("notebooks.chats", [None, None, [["c_two", "Foreign title"]]])
    client = SimpleNamespace(_batch_execute=AsyncMock(side_effect=page))
    with pytest.raises(PermissionError):
        asyncio.run(notebooks.fetch_notebook_chats(client, "project", 100, 0))
    assert client._batch_execute.await_count == 1


def test_pagination_has_a_hard_request_budget(monkeypatch):
    monkeypatch.setattr(notebooks, "MAX_NOTEBOOK_READ_PAGES", 3, raising=False)
    responses = [response("notebooks.chats", [None, f"cursor-{i}", [[f"c_{i}", "Chat"]]]) for i in range(3)]
    responses.append(response("notebooks.chats", [None, None, [["c_last", "Chat"]]]))
    client = SimpleNamespace(_batch_execute=AsyncMock(side_effect=responses))
    with pytest.raises(notebooks.NotebookChatReadError, match="page_budget_exhausted"):
        asyncio.run(notebooks.fetch_notebook_chats(client, "project", 100, 0))
    assert client._batch_execute.await_count == 3


def conv(chat="c_move", target="project"):
    row = [chat, "Synthetic chat"] + [None] * 12
    row[7], row[13] = target, [2]
    return row


def test_chat_page_cannot_prove_membership_of_another_notebook():
    client = SimpleNamespace(_batch_execute=AsyncMock(return_value=response(
        "notebooks.chats", [None, None, [conv(target="other")]],
    )))
    with pytest.raises(notebooks.NotebookChatReadError):
        asyncio.run(notebooks.fetch_notebook_chats(client, "project", 20, 0))


@pytest.mark.parametrize("rpc", [
    response("notebooks.move_chat", [None, conv()], rejection=7),
    response("notebooks.move_chat", [None, conv()], [None, conv()]),
    response("notebooks.move_chat", [None, conv(chat="c_other")]),
    response("notebooks.move_chat", [None, conv(target="other")]),
    response("notebooks.move_chat", [None, "changed-shape"]),
    response("notebooks.move_chat", [None, conv()], status=503),
], ids=["explicit-reject", "duplicate-envelope", "wrong-chat", "wrong-target", "malformed-ack", "http-failure"])
def test_move_never_adopts_membership_after_invalid_mutation_receipt(rpc):
    client = SimpleNamespace(_batch_execute=AsyncMock(return_value=rpc))
    catalog = AsyncMock(return_value=([project()], {}))
    membership = AsyncMock(return_value=([{"id": "c_move"}], {}))
    result = asyncio.run(notebooks.move_chat_to_notebook(
        client, chat_id="c_move", notebook_id="project", fetch_notebooks=catalog, fetch_chats=membership,
    ))
    assert not result["ok"] and not result["accepted"] and not result["verified_in_target_notebook"]
    assert client._batch_execute.await_count == 1 and membership.await_count == 0


def test_move_empty_ack_does_not_claim_the_operation_succeeded():
    client = SimpleNamespace(_batch_execute=AsyncMock(return_value=response("notebooks.move_chat", [])))
    membership = AsyncMock(return_value=([{"id": "c_move"}], {}))
    result = asyncio.run(notebooks.move_chat_to_notebook(
        client, chat_id="c_move", notebook_id="project",
        fetch_notebooks=AsyncMock(return_value=([project()], {})), fetch_chats=membership,
    ))
    assert not result["ok"] and not result["accepted"]
    assert result["verified_in_target_notebook"]
    assert result["verification_status"] == "membership_observed_without_ack"
    assert membership.await_count == 1


@pytest.mark.parametrize("rows", [
    [project(), project()],
    [{**project(), "project_type": 7}],
    [{**project(), "project_type": True}],
    [{**project(), "project_subtype": 2}],
])
def test_move_does_not_dispatch_to_ambiguous_or_non_notebook_identity(rows):
    client = SimpleNamespace(_batch_execute=AsyncMock())
    with pytest.raises(notebooks.NotebookChatReadError):
        asyncio.run(notebooks.move_chat_to_notebook(client, chat_id="c_move", notebook_id="project",
            fetch_notebooks=AsyncMock(return_value=(rows, {}))))
    assert client._batch_execute.await_count == 0


def test_move_readback_rejects_conflicting_membership_even_with_exact_ack():
    client = SimpleNamespace(_batch_execute=AsyncMock(return_value=response("notebooks.move_chat", [None, conv()])))
    result = asyncio.run(notebooks.move_chat_to_notebook(
        client, chat_id="c_move", notebook_id="project",
        fetch_notebooks=AsyncMock(return_value=([project()], {})),
        fetch_chats=AsyncMock(return_value=([{"id": "c_move", "project_id": "other"}], {})),
    ))
    assert result["accepted"] and not result["ok"] and not result["verified_in_target_notebook"]


def admin(request, projects=None, *, owner=lambda: "account", initializer=None, provider=lambda: object()):
    deps = NotebookAdminDependencies(
        provider, initializer or AsyncMock(), request,
        projects or AsyncMock(return_value=([project()], {})), owner,
    )
    return NotebookAdminService(deps)


@pytest.mark.parametrize("rows", [
    [source(), source()],
    [source(" ")],
    [{**source(), "state": True}],
    [{**source(), "title": None}],
    [{**source(), "mime": []}],
])
def test_malformed_source_rows_cannot_prove_project_read_or_delete(rows):
    for action in ("get", "delete_source"):
        request = AsyncMock(return_value=receipt(value=metadata(sources=rows)))
        result = asyncio.run(admin(request).run(action, notebook_id="project",
            **({"source_id": "src"} if action == "delete_source" else {})))
        assert not result.ok and request.await_count == 1


def test_failed_catalog_read_after_delete_never_proves_absence():
    projects = AsyncMock(side_effect=[([project()], {}), ([project("other"), project("other")], {})])
    request = AsyncMock(side_effect=[receipt(value=metadata()), receipt("empty")])
    result = asyncio.run(admin(request, projects).run("delete", notebook_id="project"))
    assert not result.ok and result.data.changed is None
    assert projects.await_count == request.await_count == 2


def test_delete_source_rejection_cannot_be_overridden_by_absence():
    request = AsyncMock(side_effect=[receipt(value=metadata(sources=[source()])), receipt("rejected"), receipt(value=metadata())])
    result = asyncio.run(admin(request).run("delete_source", notebook_id="project", source_id="src"))
    assert not result.ok and result.error_code == "UPSTREAM_REJECTED"
    assert request.await_count == 2


def test_create_cannot_adopt_an_already_existing_notebook():
    request = AsyncMock(side_effect=[receipt(value="project"), receipt(value=metadata())])
    result = asyncio.run(admin(request).run("create", title="Synthetic"))
    assert not result.ok and result.data.notebook_id is None and result.data.changed is None


def test_text_source_title_diff_alone_is_not_exact_receipt_evidence():
    request = AsyncMock(side_effect=[
        receipt(value=metadata()), receipt("empty"),
        receipt(value=metadata(sources=[source()])),
    ])
    result = asyncio.run(admin(request).run("add_source", notebook_id="project", title="Synthetic source", text="nonce"))
    assert result.ok and result.meta.operation_state is OperationState.ACCEPTED
    assert result.data.source_id == "src" and result.data.changed is None and not result.data.verified


@pytest.mark.parametrize("state", [1, 3, 42])
def test_exact_text_receipt_has_real_ingestion_state(state):
    raw_receipt = [["project", [None] * 14 + [[None, None, None, "src"]]]]
    request = AsyncMock(side_effect=[
        receipt(value=metadata()), receipt(value=raw_receipt),
        receipt(value=metadata(sources=[{**source(), "state": state}])),
    ])
    result = asyncio.run(admin(request).run("add_source", notebook_id="project", title="Synthetic source", text="nonce"))
    assert result.data.source_id == "src" and result.data.source_state == state
    assert result.data.changed is True and not result.data.content_verified
    assert result.ok is (state == 1)
    if state == 1:
        assert result.meta.operation_state is OperationState.ACCEPTED


def test_text_source_explicit_rejection_cannot_be_overridden_by_title_diff():
    request = AsyncMock(side_effect=[receipt(value=metadata()), receipt("rejected"), receipt(value=metadata(sources=[source()]))])
    result = asyncio.run(admin(request).run("add_source", notebook_id="project", title="Synthetic source", text="nonce"))
    assert not result.ok and result.error_code == "UPSTREAM_REJECTED" and request.await_count == 2


def test_source_kind_mismatch_does_not_verify_url_registration():
    request = AsyncMock(side_effect=[
        receipt(value=metadata()), receipt(value="src"),
        receipt(value=metadata(sources=[source(source_upload_reference="/contrib_service/ttl_1d/other")])),
    ])
    result = asyncio.run(admin(request).run("add_source", notebook_id="project", title="Synthetic source", url="https://example.invalid")
    )
    assert not result.ok and result.meta.verification_status == "source_metadata_mismatch"


def test_admin_offset_budget_precedes_authentication():
    initialize, request = AsyncMock(), AsyncMock()
    service = admin(request, initializer=initialize)
    result = asyncio.run(service.run("list_sources", notebook_id="project", offset=10001))
    assert not result.ok and result.error_code == "INVALID_ARGUMENT"
    assert initialize.await_count == request.await_count == 0


def test_file_snapshot_refuses_path_replacement_during_open(monkeypatch, tmp_path):
    original = tmp_path / "source.txt"
    replacement = tmp_path / "replacement.txt"
    original.write_text("original text")
    replacement.write_text("foreign content")
    real_open = os.open

    def switch(path, flags, *args, **kwargs):
        if isinstance(path, (str, os.PathLike)) and os.fspath(path) == str(original):
            replacement.replace(original)
        return real_open(path, flags, *args, **kwargs)

    monkeypatch.setattr(notebook_admin.os, "open", switch)
    with pytest.raises(ValueError):
        notebook_admin._read_source_file(str(original))


def test_file_snapshot_refuses_path_replacement_after_read(monkeypatch, tmp_path):
    original = tmp_path / "source.txt"
    replacement = tmp_path / "replacement.txt"
    original.write_text("original text")
    replacement.write_text("foreign content")
    real_fstat = os.fstat
    reads = 0

    def switch(fd):
        nonlocal reads
        result = real_fstat(fd)
        reads += 1
        if reads == 2:
            replacement.replace(original)
        return result

    monkeypatch.setattr(notebook_admin.os, "fstat", switch)
    with pytest.raises(ValueError):
        notebook_admin._read_source_file(str(original))


@pytest.mark.parametrize("method", ["list", "resolve"])
def test_notebooklm_first_authentication_does_not_adopt_account_changed_by_provider(method):
    owner = [None]
    async def initialize():
        owner[0] = "a"
    def provider():
        owner[0] = "b"
        return object()
    fetch = AsyncMock(return_value=(NotebookLMNotebook("notebook", "Foreign title"),))
    service = NotebookLMService(NotebookLMServiceDependencies(initialize, provider, fetch, lambda: owner[0]))
    result = asyncio.run(service.list_notebooks() if method == "list" else service.resolve_notebooks(["notebook"]))
    assert not result.ok and result.error_code == "AUTH_REQUIRED" and result.data is None
    assert fetch.await_count == 0


@pytest.mark.parametrize("method", ["list", "resolve"])
def test_notebooklm_fetch_exception_after_switch_is_auth_failure(method):
    owner = ["a"]
    async def fetch(_client):
        owner[0] = "b"
        raise TimeoutError("Foreign private error")
    service = NotebookLMService(NotebookLMServiceDependencies(AsyncMock(), lambda: object(), fetch, lambda: owner[0]))
    result = asyncio.run(service.list_notebooks() if method == "list" else service.resolve_notebooks(["notebook"]))
    assert not result.ok and result.error_code == "AUTH_REQUIRED" and result.data is None
    assert "Foreign private error" not in str(result.to_dict())


@pytest.mark.parametrize("identity", [" notebook", "notebook ", "notebook\nother"])
def test_notebooklm_noncanonical_identity_rejected_before_auth(identity):
    initialize, fetch = AsyncMock(), AsyncMock()
    service = NotebookLMService(NotebookLMServiceDependencies(initialize, lambda: object(), fetch, lambda: "account"))
    result = asyncio.run(service.resolve_notebooks([identity]))
    assert not result.ok and result.error_code == "INVALID_ARGUMENT"
    assert initialize.await_count == fetch.await_count == 0


def call_manage(name, **kwargs):
    from src.adapters.mcp_sdk import MCPServer
    from src.tools import manage
    server = MCPServer("notebook-fixture")
    manage.register_manage_tools(server, layers=["all"])

    async def call():
        return (await server.call_tool(name, kwargs)).content
    return asyncio.run(call())


def test_legacy_move_gets_client_only_after_initialization(monkeypatch):
    from src.tools import manage
    old = SimpleNamespace(_batch_execute=AsyncMock(return_value=response("notebooks.move_chat", [None, conv()])))
    fresh = SimpleNamespace(_batch_execute=AsyncMock(return_value=response("notebooks.move_chat", [None, conv()])))
    active = [old]

    async def initialize():
        active[0] = fresh

    monkeypatch.setattr(manage, "initialize_client", initialize)
    monkeypatch.setattr(manage, "get_gemini_client", lambda: active[0])
    monkeypatch.setattr(manage, "_fetch_native_notebooks", AsyncMock(return_value=([project()], {})))
    monkeypatch.setattr(manage, "_fetch_notebook_chats", AsyncMock(return_value=([{"id": "c_move"}], {})))
    payload = json.loads(call_manage("gemini_move_chat_to_notebook", chat_id="c_move", notebook_id="project", response_format="json")[0].text)
    assert payload["ok"]
    assert old._batch_execute.await_count == 0 and fresh._batch_execute.await_count == 1


def test_legacy_notebook_facade_initializes_once(monkeypatch):
    from src.tools import manage
    initialize = AsyncMock()
    client = SimpleNamespace(_batch_execute=AsyncMock(return_value=response(
        "notebooks.list", [None, None, [["project", ["Synthetic"]]]],
    )))
    monkeypatch.setattr(manage, "initialize_client", initialize)
    monkeypatch.setattr(manage, "get_gemini_client", lambda: client)
    payload = json.loads(call_manage("gemini_notebooks", source="gemini", response_format="json")[0].text)
    assert payload["ok"] and payload["count"] == 1
    assert initialize.await_count == client._batch_execute.await_count == 1


@pytest.mark.parametrize("name", ["gemini_list_notebooks", "gemini_list_notebook_chats"])
def test_legacy_notebook_read_scrubs_transport_errors(monkeypatch, caplog, name):
    from src.tools import manage
    monkeypatch.setattr(manage, "initialize_client", AsyncMock())
    monkeypatch.setattr(manage, "get_gemini_client", lambda: SimpleNamespace(_batch_execute=AsyncMock()))
    monkeypatch.setattr(manage, "_fetch_native_notebooks", AsyncMock(side_effect=RuntimeError("Private upstream error")))
    kwargs = {"notebook_id": "project"} if name.endswith("_chats") else {}
    result = call_manage(name, **kwargs)
    assert "Private upstream error" not in result[0].text
    assert "Private upstream error" not in caplog.text


def test_lean_move_checks_owner_after_provider_before_expected_title_read(monkeypatch):
    from src.tools import chat_management
    monkeypatch.setattr(chat_management, "initialize_client", AsyncMock())

    def provider():
        monkeypatch.setenv("GEMINI_PSID", "different-synthetic-account")
        return SimpleNamespace(_batch_execute=AsyncMock())

    read = AsyncMock(return_value=None)
    monkeypatch.setattr(chat_management, "get_gemini_client", provider)
    monkeypatch.setattr(chat_management, "_read_metadata", read)
    result = asyncio.run(chat_management._move_to_notebook("c_move", "project", None, "old title"))
    assert not result.ok and result.error_code == "AUTH_REQUIRED" and read.await_count == 0


def test_compact_account_notebooks_gets_fresh_client_and_scrubs_switch(monkeypatch):
    from src import skill_server
    old, fresh = object(), object()
    active = [old]
    seen = []

    async def initialize():
        active[0] = fresh

    async def fetch(client):
        seen.append(client)
        monkeypatch.setenv("GEMINI_PSID", "different-synthetic-account")
        return ([{"id": "project", "title": "Foreign title"}], {})

    monkeypatch.setattr(skill_server, "initialize_client", initialize)
    monkeypatch.setattr(skill_server, "get_gemini_client", lambda: active[0])
    monkeypatch.setattr(skill_server, "_fetch_native_notebooks", fetch)
    result = asyncio.run(skill_server.account(action="notebooks"))
    assert seen == [fresh]
    assert "Foreign title" not in result[0].text
    assert "account" in result[0].text.lower()


def test_create_verifies_new_identity_in_fresh_catalog_and_project_readback():
    request = AsyncMock(side_effect=[receipt(value="new"), receipt(value=metadata("new"))])
    projects = AsyncMock(side_effect=[([project()], {}), ([project(), project("new")], {})])
    result = asyncio.run(admin(request, projects).run("create", title="Synthetic"))
    assert result.ok and result.data.notebook_id == "new" and result.data.verified and result.data.changed
    assert request.await_count == projects.await_count == 2


@pytest.mark.parametrize("after_rows", [[], [{**project("new"), "project_subtype": 7}]])
def test_create_receipt_and_title_do_not_prove_a_new_native_notebook(after_rows):
    request = AsyncMock(side_effect=[receipt(value="new"), receipt(value=metadata("new"))])
    projects = AsyncMock(side_effect=[([project()], {}), (after_rows, {})])
    result = asyncio.run(admin(request, projects).run("create", title="Synthetic"))
    assert not result.ok and result.data.notebook_id == "new" and result.data.changed is None
    assert request.await_count == projects.await_count == 2


def test_exact_text_receipt_completed_requires_same_source_not_same_title():
    raw_receipt = [["project", [None] * 14 + [[None, None, None, "src"]]]]
    request = AsyncMock(side_effect=[
        receipt(value=metadata()), receipt(value=raw_receipt),
        receipt(value=metadata(sources=[source("concurrent"), source()])),
    ])
    result = asyncio.run(admin(request).run("add_source", notebook_id="project", title="Synthetic source", text="nonce"))
    assert result.ok and result.meta.operation_state is OperationState.COMPLETED
    assert result.data.source_id == "src" and result.data.verified and not result.data.content_verified


def test_text_receipt_for_other_project_is_not_attributed_by_title():
    raw_receipt = [["other", [None] * 14 + [[None, None, None, "src"]]]]
    request = AsyncMock(side_effect=[
        receipt(value=metadata()), receipt(value=raw_receipt),
        receipt(value=metadata(sources=[source()])),
    ])
    result = asyncio.run(admin(request).run("add_source", notebook_id="project", title="Synthetic source", text="nonce"))
    assert not result.ok and result.data.source_id is None and result.data.changed is None
    assert request.await_count == 2


def test_file_source_account_is_bound_before_local_snapshot(monkeypatch, tmp_path):
    owner = ["a"]
    path = tmp_path / "source.txt"
    path.write_text("synthetic")
    initialize, request = AsyncMock(), AsyncMock()

    def read(_path):
        owner[0] = "b"
        return b"synthetic"

    monkeypatch.setattr(notebook_admin, "_read_source_file", read)
    result = asyncio.run(admin(request, owner=lambda: owner[0], initializer=initialize).run(
        "add_source", notebook_id="project", title="Synthetic source", file_path=str(path)))
    assert not result.ok and result.error_code == "AUTH_REQUIRED" and result.data is None
    assert initialize.await_count == request.await_count == 0


def test_native_page_exposes_partial_count_as_lower_bound():
    client = SimpleNamespace(_batch_execute=AsyncMock(return_value=response(
        "notebooks.chats", [None, "next", [[f"c_{i}", "Chat"] for i in range(10)]],
    )))
    items, page = asyncio.run(notebooks.fetch_notebook_chats(client, "project", 2, 0))
    assert len(items) == 2 and page["has_more"]
    assert page["total_count"] == 10 and page["total_count_is_exact"] is False


def test_native_read_refuses_oversized_page_instead_of_treating_it_as_bounded():
    client = SimpleNamespace(_batch_execute=AsyncMock(return_value=response(
        "notebooks.chats", [None, None, [[f"c_{i}", "Chat"] for i in range(11)]],
    )))
    with pytest.raises(notebooks.NotebookChatReadError, match="oversized_page"):
        asyncio.run(notebooks.fetch_notebook_chats(client, "project", 2, 0))


@pytest.mark.parametrize("method", ["list", "resolve"])
def test_notebooklm_fetched_noncanonical_identity_is_not_verified(method):
    fetch = AsyncMock(return_value=(NotebookLMNotebook("notebook ", "Synthetic"),))
    service = NotebookLMService(NotebookLMServiceDependencies(AsyncMock(), lambda: object(), fetch, lambda: "account"))
    result = asyncio.run(service.list_notebooks() if method == "list" else service.resolve_notebooks(["notebook"]))
    assert not result.ok and result.error_code == "UPSTREAM_CHANGED"
