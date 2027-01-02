"""Owned cleanup: exact ledger receipts and guarded synthetic dispatch."""

import asyncio
import os
import sqlite3
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from gemini_web_core.infrastructure.account_identity import current_account_key, current_account_keys
from gemini_web_core.infrastructure.cleanup_store import CleanupStore
from gemini_web_core.remote_chat_cleanup_manager import RemoteChatCleanupManager
from src.domain import CleanupObservation, CleanupState, DomainErrorCode
from src.services.owned_cleanup import owned_cleanup_result
from tests.test_owned_cleanup import Client

CID = "c_owned_fixture"
FOREIGN = "c_other_private_fixture"
SECRET = "SYNTHETIC_PRIVATE_UPSTREAM_ERROR"


@pytest.fixture
def owned(tmp_path, monkeypatch):
    monkeypatch.setenv("GEMINI_PSID", "synthetic-cleanup-origin")
    return RemoteChatCleanupManager(
        store_path=tmp_path / "cleanup.sqlite",
        account_key_provider=current_account_key,
        cleanup_guard=lambda _cid: False,
    )


def seed(owned, cid=CID, *, retain=False, delay=0):
    account = current_account_key()
    assert owned._store.schedule(account, cid, time.time() + delay if delay else 0, "synthetic",
                                 retain=retain)
    return account


def insert_alias(owned, cid, account, state, *, attempts=0, delete_at=0, source="synthetic"):
    with sqlite3.connect(owned._store.path) as db:
        db.execute("INSERT INTO cleanup(account_key,chat_id,state,delete_at,source,attempts) VALUES(?,?,?,?,?,?)",
                   (account, cid, state, delete_at, source, attempts))


def invoke(owned, action="retry", *, client=None, provider=None, initializer=None, **kwargs):
    initialize = initializer if initializer is not None else AsyncMock()
    provider = provider if provider is not None else lambda: client if client is not None else Client()
    return asyncio.run(owned_cleanup_result(action, manager=owned, initializer=initialize,
                                             client_provider=provider, **kwargs))


@pytest.mark.parametrize("invalid", [
    {"limit": True}, {"limit": 1.5}, {"limit": "50"}, {"offset": False},
    {"offset": "1"}, {"offset": -1}, {"chat_id": "c_bad id"}, {"chat_id": "c_"},
    {"chat_id": " c_fixture"}, {"include_completed": "yes"},
])
def test_invalid_cleanup_arguments_reject_before_account_or_storage(invalid, monkeypatch):
    manager = SimpleNamespace(_account=Mock(side_effect=AssertionError("must not access account")))
    initialize = AsyncMock()
    result = asyncio.run(owned_cleanup_result("list", manager=manager, initializer=initialize, **invalid))
    assert not result.ok and result.error_code == DomainErrorCode.INVALID_ARGUMENT
    manager._account.assert_not_called()
    initialize.assert_not_awaited()


@pytest.mark.parametrize("action", ["retry", "recheck"])
@pytest.mark.parametrize("receipt", ["wrong_id", "pending_ledger", "untyped", "string_state", "bad_diagnostic"])
def test_unrelated_uncommitted_or_malformed_completion_cannot_verify_absence(owned, monkeypatch, action, receipt):
    account = seed(owned)
    client = Client()
    if receipt == "wrong_id":
        observation = CleanupObservation(state=CleanupState.COMPLETED, upstream_chat_id=FOREIGN)
    elif receipt == "untyped":
        observation = SimpleNamespace(state=CleanupState.COMPLETED, upstream_chat_id=CID)
    elif receipt == "string_state":
        observation = CleanupObservation(state="completed", upstream_chat_id=CID)
    elif receipt == "bad_diagnostic":
        observation = CleanupObservation(state=CleanupState.COMPLETED, upstream_chat_id=CID, diagnostic_id=SECRET)
    else:
        observation = CleanupObservation(state=CleanupState.COMPLETED, upstream_chat_id=CID)
    method = "delete_chat_result" if action == "retry" else "recheck_cleanup_result"
    monkeypatch.setattr(owned, method, AsyncMock(return_value=observation))

    result = invoke(owned, action, client=client, chat_id=CID)

    assert result.ok and result.meta.operation_state.value == "partial"
    assert result.data["verified_absent_count"] == 0
    assert result.data["unverified_count"] == 1
    assert result.data["items"][0].upstream_chat_id == CID
    assert result.data["items"][0].state is CleanupState.FAILED
    assert FOREIGN not in str(result.to_dict()) and SECRET not in str(result.to_dict())
    assert owned._store.get(account, CID)["state"] == "pending"


@pytest.mark.parametrize("failure", ["exception", "receipt"])
def test_partial_batch_preserves_verified_prefix_stops_on_uncertain_target(owned, monkeypatch, failure):
    targets = ["c_a_fixture", "c_b_fixture", "c_c_fixture"]
    account = current_account_key()
    for cid in targets:
        seed(owned, cid)
    client = Client(present=targets)
    delete = owned.delete_chat_result
    calls = []

    async def dispatch(cid, **kwargs):
        calls.append(cid)
        if cid == targets[1]:
            if failure == "exception":
                raise RuntimeError(SECRET)
            return CleanupObservation(state=CleanupState.FAILED, upstream_chat_id=cid, diagnostic_id=SECRET)
        return await delete(cid, **kwargs)

    monkeypatch.setattr(owned, "delete_chat_result", dispatch)
    result = invoke(owned, client=client)
    assert result.ok and result.meta.operation_state.value == "partial"
    assert result.data["verified_absent_count"] == 1
    assert result.data["target_count"] == 3 and result.data["unprocessed_count"] == 1
    assert result.data["unverified_count"] == 2
    assert calls == targets[:2]
    assert [item.upstream_chat_id for item in result.data["items"]] == targets[:2]
    assert SECRET not in str(result.to_dict())
    assert client.delete_calls == targets[:1]
    assert owned._store.get(account, targets[0])["state"] == "completed"
    assert owned._store.get(account, targets[2])["state"] == "pending"


def test_provider_failure_after_account_switch_returns_only_aggregate(owned, monkeypatch):
    seed(owned)

    def provider():
        monkeypatch.setenv("GEMINI_PSID", "synthetic-other-owner")
        raise RuntimeError(SECRET)

    result = invoke(owned, provider=provider)
    assert result.ok and result.meta.operation_state.value == "partial"
    assert result.meta.verification_status == "account_changed_cleanup_unverified"
    assert result.data["items"] == [] and result.data["unprocessed_count"] == 1
    assert CID not in str(result.to_dict()) and SECRET not in str(result.to_dict())


@pytest.mark.parametrize("action", ["retry", "recheck"])
@pytest.mark.parametrize("jar", ["wrong", "missing", "ambiguous"])
def test_initialized_foreign_or_unusable_cookie_jar_never_dispatches(owned, action, jar):
    seed(owned)
    client = Client(present={CID})
    if jar == "wrong":
        client.cookies = {"__Secure-1PSID": "synthetic-other-owner"}
    elif jar == "missing":
        client.cookies = {}
    else:
        class BrokenJar:
            def get(self, _name):
                raise RuntimeError(SECRET)
        client.cookies = BrokenJar()
    result = invoke(owned, action, client=client, chat_id=CID)
    assert result.meta.operation_state.value == "partial"
    assert result.data["verified_absent_count"] == 0 and result.data["items"] == []
    assert client.read_calls == 0 and not client.delete_calls
    assert SECRET not in str(result.to_dict())


def test_client_jar_change_after_delete_refuses_foreign_readback(owned):
    account = seed(owned)

    class SwitchingClient(Client):
        def __init__(self):
            super().__init__(present={CID})
            self.cookies = {"__Secure-1PSID": "synthetic-cleanup-origin"}
        async def delete_chat(self, cid):
            await super().delete_chat(cid)
            self.cookies["__Secure-1PSID"] = "synthetic-other-owner"

    client = SwitchingClient()
    result = invoke(owned, client=client)
    assert result.data["verified_absent_count"] == 0
    assert result.meta.operation_state.value == "partial"
    assert client.delete_calls == [CID] and client.read_calls == 0
    assert owned._store.get(account, CID)["state"] == "pending"


def test_recheck_core_entry_account_drift_never_reads_other_ledger_remotely(owned, monkeypatch):
    original = seed(owned)
    with monkeypatch.context() as other:
        other.setenv("GEMINI_PSID", "synthetic-other-owner")
        foreign = seed(owned, CID)
    recheck = owned.recheck_cleanup_result
    client = Client(present={CID})

    async def switched(cid, **kwargs):
        monkeypatch.setenv("GEMINI_PSID", "synthetic-other-owner")
        return await recheck(cid, **kwargs)

    monkeypatch.setattr(owned, "recheck_cleanup_result", switched)
    result = invoke(owned, "recheck", chat_id=CID, client=client)
    assert result.data["items"] == [] and result.data["verified_absent_count"] == 0
    assert client.read_calls == 0 and client.delete_calls == []
    assert owned._store.get(foreign, CID)["state"] == "pending"
    assert owned._store.get(original, CID)["state"] == "pending"


@pytest.mark.parametrize("blocked", ["future", "lease", "protected"])
def test_retry_of_deferred_rows_never_initializes_or_expedites(owned, monkeypatch, blocked):
    account = seed(owned, delay=3600 if blocked == "future" else 0)
    if blocked == "lease":
        assert owned._store.claim(account, CID)
    if blocked == "protected":
        monkeypatch.setattr(owned, "_cleanup_guard", lambda _cid: True)
    before = owned._store.get(account, CID)
    initialize = AsyncMock()
    provider = Mock(return_value=Client(present={CID}))
    result = invoke(owned, provider=provider, initializer=initialize)
    assert result.ok and result.data["verified_absent_count"] == 0
    assert result.data["items"][0].state is CleanupState.PENDING
    initialize.assert_not_awaited()
    provider.assert_not_called()
    after = owned._store.get(account, CID)
    assert after["attempts"] == before["attempts"]
    assert after["delete_at"] >= before["delete_at"]


@pytest.mark.parametrize("blocked", ["future", "retained", "lease"])
def test_retry_revalidates_durable_row_after_initializer(owned, monkeypatch, blocked):
    account = seed(owned)
    if blocked == "retained":
        async def initialize():
            owned.schedule_cleanup_result(CID, retain_chat=True, dispatch=False)
    elif blocked == "lease":
        async def initialize():
            assert owned._store.claim(account, CID)
    else:
        async def initialize():
            owned.schedule_cleanup_result(CID, delete_after_seconds=3600, reschedule_pending=True, dispatch=False)
    delete = AsyncMock(return_value=CleanupObservation(state=CleanupState.COMPLETED, upstream_chat_id=CID))
    monkeypatch.setattr(owned, "delete_chat_result", delete)
    result = invoke(owned, initializer=initialize)
    assert result.meta.operation_state.value == "partial" and result.data["verified_absent_count"] == 0
    delete.assert_not_awaited()


@pytest.mark.parametrize("action", ["list", "retry", "recheck"])
def test_alias_collision_is_visible_and_never_a_cleanup_receipt(owned, action):
    canonical, legacy = current_account_keys()
    seed(owned)
    insert_alias(owned, CID, legacy, "completed")
    initialize = AsyncMock()
    client = Client()
    parameters = {"chat_id": CID} if action == "recheck" else {}
    result = invoke(owned, action, initializer=initialize, client=client, **parameters)
    assert result.meta.operation_state.value == "partial"
    if action == "list":
        assert result.data["total_count"] == 1
        assert result.data["items"][0]["verification"] == "ledger_conflict"
    else:
        assert result.data["target_count"] == 1 and result.data["verified_absent_count"] == 0
        assert result.data["items"][0].state is CleanupState.FAILED
    initialize.assert_not_awaited()
    assert not client.delete_calls and not client.read_calls
    assert canonical not in str(result.to_dict()) and legacy not in str(result.to_dict())


def test_malformed_ledger_row_is_not_published_or_dispatched(owned):
    account = seed(owned)
    with sqlite3.connect(owned._store.path) as db:
        db.execute("UPDATE cleanup SET state=?,attempts=? WHERE account_key=? AND chat_id=?",
                   (SECRET, -1, account, CID))
    initialize = AsyncMock()
    result = invoke(owned, "list", initializer=initialize)
    assert result.ok and result.meta.operation_state.value == "partial"
    assert result.data["items"][0]["verification"] == "ledger_unverified"
    assert SECRET not in str(result.to_dict())
    result = invoke(owned, initializer=initialize)
    assert result.meta.operation_state.value == "partial" and result.data["verified_absent_count"] == 0
    initialize.assert_not_awaited()


def test_completed_receipt_cannot_claim_a_replaced_cleanup_database(owned, tmp_path):
    account = seed(owned)
    replacement = CleanupStore(tmp_path / "other.sqlite")
    assert replacement.schedule(account, CID, 0, "synthetic", retain=False)
    client = Client(present={CID})

    async def initialize():
        os.replace(replacement.path, owned._store.path)

    result = invoke(owned, client=client, initializer=initialize)
    assert result.meta.operation_state.value == "partial"
    assert result.data["verified_absent_count"] == 0
    assert not client.delete_calls and not client.read_calls


def test_hardlinked_ledger_is_not_a_cleanup_authority(owned, tmp_path):
    seed(owned)
    os.link(owned._store.path, tmp_path / "unrelated.sqlite")
    initialize = AsyncMock()
    result = invoke(owned, initializer=initialize, client=Client(present={CID}))
    assert not result.ok or result.data["verified_absent_count"] == 0
    initialize.assert_not_awaited()


@pytest.mark.parametrize("action", ["retry", "recheck"])
@pytest.mark.parametrize("scheduled", [False, True])
def test_exact_task_dispatch_and_fresh_schedule_guard_remain_core_owned(owned, action, scheduled):
    import json
    from gemini_web_core.infrastructure.rpc_contracts import get_contract
    from gemini_web_core.infrastructure.task_schedule_store import TaskScheduleGuardStore
    from tests.test_task_owned_cleanup import Client as TaskClient, CID as task_id

    account = current_account_key()
    assert owned._store.schedule(account, task_id, 0, "gemini_run_task", retain=False)
    if action == "recheck":
        assert owned._store.record_verified_absence(account, task_id)

    class ScheduledTaskClient(TaskClient):
        async def _batch_execute(self, requests, **options):
            result = await super()._batch_execute(requests, **options)
            if scheduled and requests[0].rpcid == get_contract("tasks.get").rpc_id and self.goal is not None:
                envelope = json.loads(result.text)
                body = json.loads(envelope[0][2])
                schedule = [None] * 25
                schedule[0], schedule[1], schedule[3] = "synthetic-schedule", "Synthetic schedule", [[9, 0]]
                schedule[6], schedule[7], schedule[9], schedule[11], schedule[24] = "UTC", "Synthetic plan", 1, task_id, 0
                body[1] = [schedule]
                envelope[0][2] = json.dumps(body)
                result.text = json.dumps(envelope)
            return result

    client = ScheduledTaskClient(goal=task_id)
    client.cookies = {"__Secure-1PSID": "synthetic-cleanup-origin"}
    result = invoke(owned, action, chat_id=task_id, client=client)
    if scheduled:
        assert result.meta.operation_state.value == "partial" and result.data["verified_absent_count"] == 0
        assert result.data["items"][0].state is CleanupState.PENDING
        assert not client.mutations and client.goal == task_id
        assert TaskScheduleGuardStore().protects(task_id)
        assert owned._store.get(account, task_id)["state"] == "pending"
    else:
        assert result.ok and result.data["verified_absent_count"] == 1
        assert result.data["items"][0].verification == ("core_recheck" if action == "recheck" else "core_completion")
        assert client.mutations == ["goal"] and client.goal is None
        assert owned._store.get(account, task_id)["state"] == "completed"


def test_late_transport_callable_from_previous_target_cannot_dispatch_under_next_target(owned, monkeypatch):
    first, second = "c_a_fixture", "c_b_fixture"
    account = seed(owned, first)
    seed(owned, second)
    client = Client(present={first, second})
    dispatch = owned.delete_chat_result
    late = None

    async def wrapped(cid, **kwargs):
        nonlocal late
        if cid == first:
            late = kwargs["client"].delete_chat
        else:
            assert late is not None
            with pytest.raises(PermissionError):
                await late(first)
        return await dispatch(cid, **kwargs)

    monkeypatch.setattr(owned, "delete_chat_result", wrapped)
    result = invoke(owned, client=client)
    assert result.data["verified_absent_count"] == 2
    assert client.delete_calls == [first, second]
    assert owned._store.get(account, first)["state"] == "completed"
    assert owned._store.get(account, second)["state"] == "completed"


@pytest.mark.parametrize("kind", ["delete", "read", "task"])
def test_mismatched_transport_request_never_reaches_the_actual_client(owned, monkeypatch, kind):
    from gemini_web_core.infrastructure.rpc_contracts import execute_contract
    account = seed(owned)
    client = Client(present={CID, FOREIGN})

    async def mismatched(_cid, *, client, **kwargs):
        if kind == "delete":
            await client.delete_chat(FOREIGN)
        else:
            key = "history.exact" if kind == "read" else "tasks.delete"
            arguments = {"chat_id": FOREIGN}
            if kind == "read":
                arguments["limit"] = 1
            await execute_contract(client, key, **arguments)
        return CleanupObservation(state=CleanupState.COMPLETED, upstream_chat_id=CID)

    monkeypatch.setattr(owned, "delete_chat_result", mismatched)
    result = invoke(owned, client=client)
    assert result.data["verified_absent_count"] == 0 and result.meta.operation_state.value == "partial"
    assert client.delete_calls == [] and client.read_calls == 0
    assert client.present == {CID, FOREIGN}
    assert owned._store.get(account, CID)["state"] == "pending"
    assert FOREIGN not in str(result.to_dict())


def test_cancelled_cleanup_closes_its_transport_and_releases_original_claim(owned):
    account = seed(owned, CID)
    seed(owned, "c_suffix_fixture")

    class BlockingClient(Client):
        async def delete_chat(self, cid):
            self.delete_calls.append(cid)
            entered.set()
            await asyncio.Future()

    client = BlockingClient(present={CID})
    entered = asyncio.Event()

    async def run():
        task = asyncio.create_task(owned_cleanup_result(
            "retry", manager=owned, initializer=AsyncMock(), client_provider=lambda: client))
        await entered.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(run())
    row = owned._store.get(account, CID)
    assert row["state"] == "pending" and row["lease_token"] is None
    assert client.delete_calls == [CID] and client.read_calls == 0
    assert owned._store.get(account, "c_suffix_fixture")["attempts"] == 0


def test_database_replacement_during_dispatch_cannot_verify_an_unrelated_row(owned, tmp_path):
    account = seed(owned)
    replacement = CleanupStore(tmp_path / "replacement.sqlite")
    assert replacement.schedule(account, CID, 0, "synthetic", retain=False)
    assert replacement.record_verified_absence(account, CID)

    class DisappearingClient(Client):
        async def delete_chat(self, cid):
            await super().delete_chat(cid)
            os.replace(replacement.path, owned._store.path)

    client = DisappearingClient(present={CID})
    result = invoke(owned, client=client)
    assert result.meta.operation_state.value == "partial" and result.data["verified_absent_count"] == 0
    assert result.data["attempted_count"] == 1 and result.data["items"][0].state is CleanupState.FAILED
    assert client.delete_calls == [CID] and client.read_calls == 0


def test_exact_legacy_alias_remains_retryable_and_pagination_stable(owned):
    canonical, legacy = current_account_keys()
    seed(owned, "c_b_fixture")
    insert_alias(owned, CID, legacy, "pending")
    seed(owned, "c_z_fixture", retain=True)
    insert_alias(owned, "c_unrelated_account", "foreign-account", "pending")
    result = invoke(owned, "list", limit=1, offset=1)
    assert result.ok and result.data["total_count"] == 3
    assert result.data["items"][0]["chat_id"] == CID and result.data["has_more"]
    client = Client(present={CID})
    result = invoke(owned, client=client, chat_id=CID)
    assert result.data["verified_absent_count"] == 1
    assert client.delete_calls == [CID]
    with sqlite3.connect(owned._store.path) as db:
        assert db.execute("SELECT account_key,state FROM cleanup WHERE chat_id=?", (CID,)).fetchall() == [
            (legacy, "completed")]
    assert canonical not in str(result.to_dict()) and legacy not in str(result.to_dict())


@pytest.mark.parametrize("action", ["list", "retry", "recheck"])
def test_cleanup_public_account_full_sdk_and_cli_project_same_exact_evidence(owned, monkeypatch, action):
    from mcp import Client as MCPClient
    from gemini_web_core import client_wrapper
    from src.adapters.cli_results import project_cli_result
    from src.onboarding import domain_result_from_call
    from src.surfaces.account import build_server

    account = seed(owned)
    client = Client(present={CID})
    client.cookies = {"__Secure-1PSID": "synthetic-cleanup-origin"}
    initialize = AsyncMock()
    monkeypatch.setattr(client_wrapper, "_cleanup_manager", owned)
    monkeypatch.setattr(client_wrapper, "initialize_client", initialize)
    monkeypatch.setattr(client_wrapper, "get_gemini_client", lambda: client)
    # Actual registered account-full/CLI tools, explicitly synthetic
    # transport and maintenance. Never exercise production startup.
    monkeypatch.setattr(client_wrapper, "_drain_due_cleanup", AsyncMock())
    monkeypatch.setattr(client_wrapper, "_maintenance_hooks", [])
    monkeypatch.setattr(client_wrapper, "_shutdown_hooks", [])

    async def run():
        async with MCPClient(build_server(full=True, cli=True), cache=None, mode="auto") as connection:
            tools = {tool.name: tool for tool in (await connection.list_tools()).tools}
            tool = tools["gemini_cleanup"]
            assert tool.annotations.destructive_hint is True and tool.annotations.read_only_hint is False
            assert set(tool.input_schema["properties"]) == {"action", "chat_id", "limit", "offset", "include_completed"}
            return await connection.call_tool("gemini_cleanup", {"action": action, "chat_id": CID})

    call = asyncio.run(run())
    domain = domain_result_from_call(call)
    projected = project_cli_result(call)
    assert not call.is_error and domain["ok"] and projected.ok
    assert domain["data"] == projected.data and domain["meta"] == projected.meta
    if action == "list":
        assert domain["data"]["items"][0]["verification"] == "ledger_only"
        initialize.assert_not_awaited()
    else:
        assert domain["data"]["verified_absent_count"] == 1 and domain["data"]["items"][0]["upstream_chat_id"] == CID
        assert client.delete_calls == [CID]
        initialize.assert_awaited_once()
        assert owned._store.get(account, CID)["state"] == "completed"
    assert account not in str(domain) and "synthetic-cleanup-origin" not in str(domain)


@pytest.mark.parametrize("invalid", [{"limit": True}, {"limit": "1"}, {"offset": False}, {"include_completed": "yes"}])
def test_cleanup_wire_rejects_sdk_coerced_arguments_before_account_lookup(owned, monkeypatch, invalid):
    from mcp import Client as MCPClient
    from gemini_web_core import client_wrapper
    from src.adapters.mcp_sdk import MCPServer
    from src.onboarding import domain_result_from_call
    from src.tools.owned_cleanup import register_owned_cleanup_tools

    lookup = Mock(return_value=current_account_key())
    monkeypatch.setattr(owned, "_account", lookup)
    monkeypatch.setattr(client_wrapper, "_cleanup_manager", owned)
    server = MCPServer("synthetic-cleanup-registration")
    register_owned_cleanup_tools(server)

    async def run():
        async with MCPClient(server, cache=None, mode="auto") as connection:
            return await connection.call_tool("gemini_cleanup", invalid)

    call = asyncio.run(run())
    if not call.is_error:
        assert not domain_result_from_call(call)["ok"]
    lookup.assert_not_called()


@pytest.mark.parametrize("row_kind", ["corrupt_completed", "two_completed"])
def test_retry_does_not_describe_an_unverified_terminal_ledger_as_empty(owned, row_kind):
    canonical, legacy = current_account_keys()
    seed(owned)
    assert owned._store.record_verified_absence(canonical, CID)
    if row_kind == "two_completed":
        insert_alias(owned, CID, legacy, "completed")
    else:
        with sqlite3.connect(owned._store.path) as db:
            db.execute("UPDATE cleanup SET lease_token=?, lease_until=? WHERE account_key=? AND chat_id=?",
                       ("invalid-terminal-lease", 9999999999, canonical, CID))
    initialize = AsyncMock()
    result = invoke(owned, initializer=initialize)
    assert result.meta.operation_state.value == "partial"
    assert result.data["target_count"] == 1 and result.data["verified_absent_count"] == 0
    assert result.data["items"][0].state is CleanupState.FAILED
    initialize.assert_not_awaited()


def test_last_guard_read_cannot_reuse_displaced_lease_authority(owned, monkeypatch):
    account = seed(owned)
    claimed_reads = []

    def guard(cid):
        assert cid == CID
        row = owned._store.get(account, cid)
        if row["lease_token"]:
            claimed_reads.append(row["lease_token"])
            if len(claimed_reads) == 2:
                with sqlite3.connect(owned._store.path) as db:
                    db.execute("UPDATE cleanup SET lease_token=? WHERE account_key=? AND chat_id=?",
                               ("different-live-lease", account, cid))
        return False

    monkeypatch.setattr(owned, "_cleanup_guard", guard)
    client = Client(present={CID})
    result = invoke(owned, client=client)
    assert result.data["verified_absent_count"] == 0 and result.meta.operation_state.value == "partial"
    assert len(claimed_reads) == 2
    assert client.delete_calls == [] and client.read_calls == 0
    row = owned._store.get(account, CID)
    assert row["state"] == "pending" and row["lease_token"] == "different-live-lease"


@pytest.mark.parametrize("action", ["retry", "recheck"])
def test_completed_other_worker_ledger_is_not_claimed_as_this_invocation_readback(owned, monkeypatch, action):
    account = seed(owned)

    async def completed(cid, **kwargs):
        assert owned._store.record_verified_absence(account, cid)
        return CleanupObservation(state=CleanupState.COMPLETED, upstream_chat_id=cid)

    name = "delete_chat_result" if action == "retry" else "recheck_cleanup_result"
    monkeypatch.setattr(owned, name, completed)
    client = Client()
    result = invoke(owned, action, chat_id=CID, client=client)
    assert result.data["verified_absent_count"] == 1
    assert result.data["core_receipt_count"] == 0
    assert result.data["items"][0].verification == "ledger_only"
    assert client.delete_calls == [] and client.read_calls == 0
