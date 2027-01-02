"""Synthetic Task account reads: exact catalog, client, turn and public tool evidence."""

import asyncio
from dataclasses import replace
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from gemini_web_core.domain.task_progress import TaskProgress
from gemini_web_core.domain.web_tasks import WebTask, WebTaskPage
from gemini_web_core.infrastructure.account_identity import current_account_key
from gemini_web_core.infrastructure.rpc_contracts import execute_contract, get_contract
from src.services.task_progress import TaskProgressService
from src.tools import web_tasks
from tests.test_task_progress import candidate
from tests.test_web_tasks_service import FakeTransport, _service, _task

CID = "c_task_fixture"
RID = "r_fixture"
RCID = "rc_fixture"
SECRET = "SYNTHETIC_PRIVATE_TASK_PAYLOAD"
ORIGIN = "synthetic-task-catalog-a"
OTHER = "synthetic-task-catalog-b"


@pytest.fixture(autouse=True)
def synthetic_account(monkeypatch):
    monkeypatch.setenv("GEMINI_PSID", ORIGIN)
    monkeypatch.setenv("GEMINI_TASK_WEB_APPROVALS", "false")
    monkeypatch.setenv("GEMINI_TASK_AUTO_APPROVE", "false")


def read(transport, action, **kwargs):
    svc = _service(transport)
    return asyncio.run(svc.list_tasks(**kwargs) if action == "list" else svc.get_task(CID, **kwargs))


@pytest.mark.parametrize("failure", ["duplicate", "oversized", "bad_cursor", "oversized_cursor",
                                      "no_progress", "repeated_cursor", "negative_omitted",
                                      "boolean_omitted", "oversized_omitted", "bad_items", "untyped_page"])
def test_malformed_or_nonadvancing_task_page_has_no_authoritative_items(failure):
    row = _task(chat_id=CID, description=SECRET)
    page = WebTaskPage((row,), None)
    limit = 2
    token = None
    if failure == "duplicate":
        page = WebTaskPage((row, row), None)
    elif failure == "oversized":
        page = WebTaskPage((row, _task(chat_id="c_two"), _task(chat_id="c_three")), None)
    elif failure == "bad_cursor":
        page = replace(page, next_page_token=["invalid-cursor"])
    elif failure == "oversized_cursor":
        page = replace(page, next_page_token="x" * 4097)
    elif failure == "no_progress":
        page = WebTaskPage((), "next")
    elif failure == "repeated_cursor":
        token = "same-token"
        page = replace(page, next_page_token=token)
    elif failure == "negative_omitted":
        page = replace(page, unaddressable_count=-1)
    elif failure == "boolean_omitted":
        page = replace(page, unaddressable_count=True)
    elif failure == "oversized_omitted":
        page = replace(page, unaddressable_count=2)
    elif failure == "bad_items":
        page = replace(page, items=[row])
    else:
        page = SimpleNamespace(items=(row,), next_page_token=None, unaddressable_count=0)
    transport = FakeTransport(page=page)
    result = read(transport, "list", limit=limit, page_token=token)
    assert not result.ok and result.data is None and result.error_code == "VERIFICATION_FAILED"
    assert SECRET not in str(result.to_dict())
    assert len(transport.list_calls) == 1


@pytest.mark.parametrize("action", ["list", "get"])
@pytest.mark.parametrize("field,value", [("description", {"private": SECRET}),
    ("upstream_status", SECRET), ("upstream_status", float("nan")), ("is_pinned", SECRET),
    ("is_pinned", 1), ("created_at", float("inf")), ("updated_at", {"raw": SECRET}),
    ("created_at", SECRET)])
def test_untrusted_task_dto_values_cannot_appear_as_verified_metadata(action, field, value):
    task = replace(_task(chat_id=CID, description=SECRET), **{field: value})
    transport = FakeTransport(page=WebTaskPage((task,), None), get_values=[task])
    result = read(transport, action)
    assert not result.ok and result.data is None and result.error_code == "VERIFICATION_FAILED"
    assert SECRET not in str(result.to_dict())


@pytest.mark.parametrize("action", ["list", "get"])
@pytest.mark.parametrize("jar", ["foreign", "missing_psid", "broken", "closed"])
def test_initialized_client_scope_is_verified_before_metadata_dispatch(action, jar):
    transport = FakeTransport(account=current_account_key(), page=WebTaskPage((_task(chat_id=CID),), None),
                              get_values=[_task(chat_id=CID)])
    client = SimpleNamespace(cookies={"__Secure-1PSID": ORIGIN}, _running=True)
    if jar == "foreign":
        client.cookies = {"__Secure-1PSID": OTHER}
    elif jar == "missing_psid":
        client.cookies = {}
    elif jar == "broken":
        client.cookies = SimpleNamespace(get=Mock(side_effect=RuntimeError(SECRET)))
    else:
        client._running = False
    transport.client = client
    result = read(transport, action)
    assert not result.ok and result.data is None
    assert not transport.list_calls and not transport.get_calls
    assert ORIGIN not in str(result.to_dict()) and OTHER not in str(result.to_dict()) and SECRET not in str(result.to_dict())


@pytest.mark.parametrize("action", ["list", "get"])
@pytest.mark.parametrize("raises", [False, True])
def test_initial_auth_binding_is_captured_before_client_provider(action, raises):
    transport = FakeTransport(account=None, page=WebTaskPage((_task(chat_id=CID, description=SECRET),), None),
                              get_values=[_task(chat_id=CID, description=SECRET)])

    async def initialize():
        transport.account = "original-account"

    def provider():
        transport.account = "different-account"
        if raises:
            raise RuntimeError(SECRET)
        return transport.client

    transport.client_initializer = initialize
    transport.client_provider = provider
    result = read(transport, action)
    assert not result.ok and result.data is None and result.error_code == "AUTH_REQUIRED"
    assert result.meta.verification_status == "account_mismatch"
    assert not transport.list_calls and not transport.get_calls
    assert SECRET not in str(result.to_dict())


@pytest.mark.parametrize("action", ["list", "get"])
def test_task_projection_fences_original_account_after_read(action):
    transport = FakeTransport()

    class SwitchingTask(WebTask):
        def __getattribute__(self, name):
            if name == "description":
                transport.account = "different-account"
            return super().__getattribute__(name)

    task = SwitchingTask(CID, SECRET, 3, False, None, None)
    transport._page = WebTaskPage((task,), None)
    transport._get_values = [task]
    result = read(transport, action)
    assert not result.ok and result.error_code == "AUTH_REQUIRED" and result.data is None
    assert SECRET not in str(result.to_dict())


@pytest.mark.parametrize("chat", ["c_bad id", "other-id", "c_", "c_" + "x" * 257])
def test_exact_task_identity_is_checked_before_initialization(chat):
    initialize = AsyncMock()
    latest = AsyncMock(return_value={"chat_id": chat, "response_id": RID, "candidate": candidate(), "latest_verified": True})
    svc = TaskProgressService(initialize, AsyncMock(), latest, lambda: "account")
    result = asyncio.run(svc.read_latest_task(chat))
    assert not result.ok and result.error_code == "INVALID_ARGUMENT"
    initialize.assert_not_awaited()
    latest.assert_not_awaited()


@pytest.mark.parametrize("rid,rcid", [("other-id", RCID), (RID, "other-id"), ("r_bad id", RCID), (RID, "rc_")])
def test_exact_turn_ids_are_canonical_before_any_observation(rid, rcid):
    initialize = AsyncMock()
    raw = candidate()
    raw[0] = rcid
    exact = AsyncMock(return_value={"chat_id": CID, "response_id": rid, "candidate": raw})
    svc = TaskProgressService(initialize, exact, AsyncMock(), lambda: "account")
    result = asyncio.run(svc.read_exact_turn(CID, rid, rcid))
    assert not result.ok and result.error_code == "INVALID_ARGUMENT"
    initialize.assert_not_awaited()
    exact.assert_not_awaited()


@pytest.mark.parametrize("rid,rcid", [("wrong-rid", RCID), (RID, "wrong-candidate"), ("r_", RCID), (RID, "rc_bad id")])
def test_latest_task_transport_must_identify_a_canonical_turn(rid, rcid):
    raw = candidate()
    raw[0] = rcid
    latest = AsyncMock(return_value={"chat_id": CID, "response_id": rid, "candidate": raw, "latest_verified": True})
    svc = TaskProgressService(AsyncMock(), AsyncMock(), latest, lambda: "account")
    result = asyncio.run(svc.read_latest_task(CID))
    assert not result.ok and result.data is None and result.error_code == "VERIFICATION_FAILED"


@pytest.mark.parametrize("mode", ["wrong_identity", "account_changed", "malformed_activity"])
def test_progress_final_projection_cannot_substitute_or_publish_stale_evidence(monkeypatch, mode):
    from src.services import task_progress
    state = ["account-a"]
    latest = AsyncMock(return_value={"chat_id": CID, "response_id": RID, "candidate": candidate(), "latest_verified": True})
    parse = task_progress.parse_task_progress

    def projected(raw, **kwargs):
        result = parse(raw, **kwargs)
        if mode == "wrong_identity":
            return TaskProgress("c_other", RID, RCID, (), "exact_candidate_observed")
        if mode == "malformed_activity":
            return replace(result, activities=(SimpleNamespace(label=SECRET),))
        state[0] = "account-b"
        return result

    monkeypatch.setattr(task_progress, "parse_task_progress", projected)
    svc = TaskProgressService(AsyncMock(), AsyncMock(), latest, lambda: state[0])
    result = asyncio.run(svc.read_latest_task(CID))
    assert not result.ok and result.data is None
    assert SECRET not in str(result.to_dict())


class WireClient:
    """Synthetic RPC byte content consumed by the real core registry/parser."""

    def __init__(self, *, cookie=ORIGIN, on_request=None, list_token=None):
        self.cookies = {"__Secure-1PSID": cookie}
        self._running = True
        self.calls = []
        self.on_request = on_request
        self.list_token = list_token

    async def _batch_execute(self, requests, **kwargs):
        request, = requests
        rpc_id = request.rpcid
        self.calls.append(rpc_id)
        if self.on_request:
            self.on_request(len(self.calls), self)
        goal = [None] * 20
        goal[1], goal[2], goal[13], goal[19] = SECRET, 3, CID, 0
        if rpc_id == get_contract("tasks.get").rpc_id:
            assert json.loads(request.payload) == [CID]
            body = [goal, []]
        elif rpc_id == get_contract("tasks.list").rpc_id:
            body = [[goal], self.list_token]
        else:
            raw = candidate()
            turn = [[CID, RID], None, None, [[raw]]]
            if rpc_id == get_contract("tasks.progress_latest").rpc_id:
                body = [[turn]]
            else:
                assert rpc_id == get_contract("tasks.progress_turn").rpc_id
                assert json.loads(request.payload) == [CID, RID]
                body = [turn]
        return SimpleNamespace(status_code=200, text=json.dumps([["wrb.fr", rpc_id, json.dumps(body)]]))


@pytest.mark.parametrize("action", ["list", "get", "progress"])
@pytest.mark.parametrize("phase", ["foreign_at_start", "jar_changes_after_dispatch", "provider_switch"])
def test_real_core_task_read_transport_rejects_unverified_sdk_account(monkeypatch, action, phase):
    def drift(count, client):
        if phase == "jar_changes_after_dispatch" and count == 1:
            client.cookies["__Secure-1PSID"] = OTHER

    client = WireClient(cookie=OTHER if phase == "foreign_at_start" else ORIGIN, on_request=drift)
    monkeypatch.setattr(web_tasks, "initialize_client", AsyncMock())

    def provider():
        if phase == "provider_switch":
            monkeypatch.setenv("GEMINI_PSID", OTHER)
        return client

    monkeypatch.setattr(web_tasks, "get_gemini_client", provider)
    result = asyncio.run(web_tasks._read_task(action, None if action == "list" else CID, 20, None, 800, None, None))
    assert not result.ok and result.data is None
    assert len(client.calls) == (1 if phase == "jar_changes_after_dispatch" else 0)
    assert SECRET not in str(result.to_dict()) and ORIGIN not in str(result.to_dict())


@pytest.mark.parametrize("action", ["list", "get", "progress", "exact"])
def test_real_core_task_registry_projection_remains_read_only(monkeypatch, action):
    client = WireClient()
    monkeypatch.setattr(web_tasks, "initialize_client", AsyncMock())
    monkeypatch.setattr(web_tasks, "get_gemini_client", lambda: client)
    result = asyncio.run(web_tasks._read_task(
        "progress" if action == "exact" else action, None if action == "list" else CID, 20, None, 800,
        RID if action == "exact" else None, RCID if action == "exact" else None,
    ))
    assert result.ok
    if action in ("get", "list"):
        assert SECRET in str(result.to_dict())
        assert client.calls == [get_contract("tasks." + action).rpc_id]
    else:
        assert result.data.chat_id == CID and result.data.candidate_id == RCID
        assert result.data.activities[0].label == "Opening page"
        assert SECRET not in str(result.to_dict()) and "PRIVATE OUTPUT" not in str(result.to_dict())
        assert client.calls == [get_contract("tasks.get").rpc_id, get_contract(
            "tasks.progress_turn" if action == "exact" else "tasks.progress_latest").rpc_id]


@pytest.mark.parametrize("full", [False, True])
@pytest.mark.parametrize("arguments", [
    {"action": "list", "chat_id": CID},
    {"action": "list", "limit": True},
    {"action": "list", "limit": "1"},
    {"action": "get", "chat_id": CID, "max_chars": True},
    {"action": "progress", "chat_id": CID, "response_id": "", "candidate_id": ""},
    {"action": "get", "chat_id": CID, "response_id": RID, "candidate_id": RCID},
    {"action": "progress", "chat_id": CID, "page_token": "ignored-token"},
    {"action": "list", "chatId": CID},
    {"action": "list", "schedule_id": "explicit-schedule"},
    {"action": "list", "offset": 1},
])
def test_task_wire_ambiguity_is_rejected_without_initialization(monkeypatch, full, arguments):
    from mcp import Client as MCPClient
    from src.adapters.mcp_sdk import MCPServer
    from src.onboarding import domain_result_from_call

    initialize = AsyncMock()
    client = WireClient()
    monkeypatch.setattr(web_tasks, "initialize_client", initialize)
    monkeypatch.setattr(web_tasks, "get_gemini_client", lambda: client)
    server = MCPServer("synthetic-task-catalog")
    (web_tasks.register_web_task_tools if full else web_tasks.register_web_task_reads)(server)

    async def run():
        async with MCPClient(server, mode="auto", cache=None) as connection:
            return await connection.call_tool("gemini_tasks", arguments)

    result = asyncio.run(run())
    if not result.is_error:
        assert not domain_result_from_call(result)["ok"]
    initialize.assert_not_awaited()
    assert client.calls == []


def test_cancelled_progress_dependency_cannot_dispatch_a_late_followup_read(monkeypatch):
    client = WireClient()
    monkeypatch.setattr(web_tasks, "initialize_client", AsyncMock())
    monkeypatch.setattr(web_tasks, "get_gemini_client", lambda: client)
    late_finished = asyncio.Event()

    async def late(transport, cid, *_args):
        try:
            await asyncio.Future()
        except asyncio.CancelledError:
            # A faulty dependency survives cancellation. No further actual
            # transport should be issued after the original call expires.
            await asyncio.sleep(0)
            try:
                await execute_contract(transport, "tasks.get", chat_id=cid)
            except Exception:
                pass
            finally:
                late_finished.set()
        return {"chat_id": cid, "response_id": RID, "candidate": candidate(), "latest_verified": True}

    monkeypatch.setattr(web_tasks, "fetch_task_progress_turn", late)
    service = web_tasks._progress_service()
    service.timeout_seconds = 0.01

    async def run():
        result = await service.read_latest_task(CID)
        await asyncio.wait_for(late_finished.wait(), timeout=0.5)
        return result

    result = asyncio.run(run())
    assert not result.ok and result.error_code == "TIMED_OUT"
    assert client.calls == []


def test_first_initialization_may_bind_a_single_verified_task_account():
    transport = FakeTransport(account=None, page=WebTaskPage((_task(chat_id=CID),), None))

    async def initialize():
        transport.account = "newly-bound-owner"

    transport.client_initializer = initialize
    result = read(transport, "list")
    assert result.ok and result.data.items[0].chat_id == CID
    assert transport.provider_calls == 1 and len(transport.list_calls) == 1


def test_unaddressable_native_task_page_can_continue_without_claiming_full_coverage(monkeypatch):
    client = WireClient()

    async def wire(requests, **kwargs):
        request, = requests
        client.calls.append(request.rpcid)
        goal = [None] * 14
        goal[1], goal[2], goal[13] = "Unaddressable synthetic goal", 1, "opaque-goal-id"
        return SimpleNamespace(status_code=200, text=json.dumps([
            ["wrb.fr", request.rpcid, json.dumps([[goal], "next-page"])]
        ]))

    client._batch_execute = wire
    monkeypatch.setattr(web_tasks, "initialize_client", AsyncMock())
    monkeypatch.setattr(web_tasks, "get_gemini_client", lambda: client)
    result = asyncio.run(web_tasks._read_task("list", None, 1, None, 800, None, None))
    assert result.ok and result.meta.operation_state.value == "partial"
    assert result.data.items == () and result.data.next_page_token == "next-page" and result.data.unaddressable_count == 1
    assert client.calls == [get_contract("tasks.list").rpc_id]


@pytest.mark.parametrize("kind", ["foreign_goal", "mutation", "foreign_progress"])
def test_registered_read_transport_cannot_issue_unrelated_or_mutating_core_request(monkeypatch, kind):
    client = WireClient()
    monkeypatch.setattr(web_tasks, "initialize_client", AsyncMock())
    monkeypatch.setattr(web_tasks, "get_gemini_client", lambda: client)

    async def mismatched(transport, cid):
        if kind == "foreign_goal":
            await execute_contract(transport, "tasks.get", chat_id="c_other")
        elif kind == "mutation":
            await execute_contract(transport, "tasks.delete", chat_id=CID, retry_count=0)
        else:
            await execute_contract(transport, "tasks.progress_turn", chat_id=CID, rid="r_other")
        return {"chat_id": CID, "description": SECRET, "upstream_status": 3,
                "is_pinned": False, "created_at": None, "updated_at": None}

    monkeypatch.setattr(web_tasks, "fetch_task_metadata", mismatched)
    result = asyncio.run(web_tasks._read_task("get", CID, 20, None, 800, None, None))
    assert not result.ok and result.data is None
    assert client.calls == [] and SECRET not in str(result.to_dict())


def test_actual_core_metadata_parser_never_receives_over_budget_http_observation(monkeypatch):
    client = WireClient()

    async def oversized(requests, **kwargs):
        request, = requests
        client.calls.append(request.rpcid)
        goal = [None] * 14
        goal[1], goal[2], goal[13] = "x" * (8 * 1024 * 1024 + 1), 3, CID
        return SimpleNamespace(status_code=200, text=json.dumps([
            ["wrb.fr", request.rpcid, json.dumps([goal])]
        ]))

    client._batch_execute = oversized
    monkeypatch.setattr(web_tasks, "initialize_client", AsyncMock())
    monkeypatch.setattr(web_tasks, "get_gemini_client", lambda: client)
    result = asyncio.run(web_tasks._read_task("get", CID, 20, None, 800, None, None))
    assert not result.ok and result.data is None and result.error_code == "VERIFICATION_FAILED"
    assert len(client.calls) == 1


@pytest.mark.parametrize("action", ["list", "get", "progress_latest", "progress_exact"])
@pytest.mark.parametrize("full", [False, True])
def test_actual_registered_account_and_cli_project_exact_task_evidence(monkeypatch, action, full):
    from mcp import Client as MCPClient
    from gemini_web_core import client_wrapper
    from src.adapters.cli_results import project_cli_result
    from src.onboarding import domain_result_from_call
    from src.surfaces.account import build_server

    client = WireClient()
    initialize = AsyncMock()
    provider = Mock(return_value=client)
    monkeypatch.setattr(web_tasks, "initialize_client", initialize)
    monkeypatch.setattr(web_tasks, "get_gemini_client", provider)
    # Use the actual registered catalogs and types, explicitly isolate
    # credential/maintenance hooks rather than exercise production startup.
    monkeypatch.setattr(client_wrapper, "_drain_due_cleanup", AsyncMock())
    monkeypatch.setattr(client_wrapper, "_maintenance_hooks", [])
    monkeypatch.setattr(client_wrapper, "_shutdown_hooks", [])
    async def run():
        async with MCPClient(build_server(full=full, cli=full), mode="auto", cache=None) as connection:
            tools = {tool.name: tool for tool in (await connection.list_tools()).tools}
            assert tools["gemini_tasks"].annotations.read_only_hint is (not full)
            arguments = {"action": action if action in ("list", "get") else "progress"}
            if action != "list":
                arguments["chat_id"] = CID
            if action == "progress_exact":
                arguments.update(response_id=RID, candidate_id=RCID)
            return await connection.call_tool("gemini_tasks", arguments)

    result = asyncio.run(run())
    domain = domain_result_from_call(result)
    cli = project_cli_result(result)
    assert not result.is_error and domain["ok"] and cli.ok
    assert domain["data"] == cli.data and domain["meta"] == cli.meta
    initialize.assert_awaited_once()
    provider.assert_called_once()
    assert current_account_key() not in str(domain) and ORIGIN not in str(domain)
    if action.startswith("progress"):
        assert domain["data"]["chat_id"] == CID and domain["data"]["candidate_id"] == RCID
        assert "PRIVATE OUTPUT" not in str(domain) and "SECRET URL" not in str(domain)
    elif action == "list":
        assert domain["data"]["items"][0]["chat_id"] == CID
    else:
        assert domain["data"]["chat_id"] == CID


@pytest.mark.parametrize("action", ["list", "get"])
@pytest.mark.parametrize("phase", ["initialization", "read"])
def test_task_metadata_deadline_prevents_late_provider_or_followup_transport(monkeypatch, action, phase):
    from src.services.web_tasks import WebTaskService

    client = WireClient()
    provider = Mock(return_value=client)
    late_finished = asyncio.Event()

    async def late_initialization():
        try:
            await asyncio.Future()
        except asyncio.CancelledError:
            await asyncio.sleep(0)
            late_finished.set()

    async def late_read(transport, *_args):
        try:
            await asyncio.Future()
        except asyncio.CancelledError:
            await asyncio.sleep(0)
            try:
                await execute_contract(transport, "tasks.get", chat_id=CID)
            except Exception:
                pass
            finally:
                late_finished.set()
        return None

    monkeypatch.setattr(web_tasks, "initialize_client", late_initialization if phase == "initialization" else AsyncMock())
    monkeypatch.setattr(web_tasks, "get_gemini_client", provider)
    if action == "get":
        monkeypatch.setattr(web_tasks, "fetch_task_metadata", late_read)
    else:
        monkeypatch.setattr(web_tasks, "fetch_task_metadata_page", late_read)

    deps = replace(web_tasks._service()._dependencies, initialization_timeout=0.01, read_timeout=0.01)
    service = WebTaskService(deps)

    async def run():
        result = await (service.list_tasks() if action == "list" else service.get_task(CID))
        await asyncio.wait_for(late_finished.wait(), timeout=0.5)
        return result

    result = asyncio.run(run())
    assert not result.ok and result.error_code == "TIMED_OUT" and result.data is None
    assert client.calls == []
    assert provider.call_count == (0 if phase == "initialization" else 1)


def test_task_specific_closed_wire_keeps_full_rename_title_and_unrelated_compatibility(monkeypatch):
    from mcp import Client as MCPClient
    from gemini_web_core.domain.web_tasks import WebTaskMetadataUpdateData
    from src.adapters.mcp_sdk import MCPServer, TextContent
    from src.domain import DomainResult
    from src.onboarding import domain_result_from_call

    update = AsyncMock(return_value=DomainResult.success(WebTaskMetadataUpdateData("rename", CID, verified=True)))
    monkeypatch.setattr(web_tasks, "_service", lambda: SimpleNamespace(update_task=update))
    server = MCPServer("synthetic-task-and-legacy")
    web_tasks.register_web_task_tools(server)

    @server.tool()
    async def legacy(prompt: str) -> list[TextContent]:
        return [TextContent(type="text", text=prompt)]

    async def run():
        async with MCPClient(server, mode="auto", cache=None) as connection:
            tools = {tool.name: tool for tool in (await connection.list_tools()).tools}
            assert tools["gemini_tasks"].input_schema["additionalProperties"] is False
            assert "title" in tools["gemini_tasks"].input_schema["properties"]
            assert tools["legacy"].input_schema.get("additionalProperties") is not False
            renamed = await connection.call_tool("gemini_tasks", {"action": "rename", "chat_id": CID, "title": "New name"})
            ordinary = await connection.call_tool("legacy", {"prompt": "legacy", "unused": "compat"})
            return renamed, ordinary

    renamed, ordinary = asyncio.run(run())
    assert domain_result_from_call(renamed)["ok"]
    update.assert_awaited_once_with("rename", CID, "New name")
    assert not ordinary.is_error
