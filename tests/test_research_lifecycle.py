"""Real-ledger, synthetic Research lifecycle regressions (no live transport)."""

import asyncio
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from gemini_web_core import client_wrapper
from gemini_web_core.infrastructure.operation_store import OperationStore
from src import operation_worker
from src.domain import CleanupObservation, CleanupState, OperationState
from src.services import research
from src.services.operations import OperationService
from src.services.research_result_storage import (
    ResearchResultUnavailable, load_research_result, save_research_result,
)


HANDLE = "op_" + "f" * 32
CID = "c_research_owned"


@pytest.fixture
def ledger(tmp_path, monkeypatch):
    monkeypatch.setenv("GEMINI_PSID", "synthetic-research-lifecycle-account")
    monkeypatch.setenv("GEMINI_OPERATION_DB_PATH", str(tmp_path / "operations.sqlite"))
    monkeypatch.setenv("GEMINI_CLEANUP_DB_PATH", str(tmp_path / "cleanup.sqlite"))
    return OperationStore()


def ready_document(text="Synthetic verified report"):
    return SimpleNamespace(ready=True, content=text, markdown=text, sources=[])


def plan_fixture():
    return SimpleNamespace(cid=CID, metadata=[CID, "r_plan", "rc_plan"],
                           research_id="synthetic_research", title="Synthetic plan",
                           confirm_prompt="Start research")


class PlanClient:
    def __init__(self, *, output=None):
        self.model = SimpleNamespace(model_name="gemini-pro")
        self._model_registry = {"pro": self.model}
        self.chat = SimpleNamespace(cid="", rid="", rcid="", metadata=[])
        self.start_deep_research = AsyncMock(return_value=output or SimpleNamespace(state="running"))
        self.wait_for_deep_research = AsyncMock()
        self.create_deep_research_plan = AsyncMock(side_effect=self.create_plan)

    def _resolve_model_by_name(self, _name):
        return self.model

    def start_chat(self, **kwargs):
        if kwargs.get("cid"):
            return SimpleNamespace(cid=kwargs["cid"], metadata=kwargs["metadata"])
        return self.chat

    async def create_plan(self, *args, **kwargs):
        self.chat.cid = CID
        self.chat.metadata = [CID, "r_plan", "rc_plan"]
        return plan_fixture()


def pending(cid, *, retain_chat=False, **kwargs):
    return CleanupObservation(
        state=CleanupState.RETAINED if retain_chat else CleanupState.PENDING,
        upstream_chat_id=cid,
    )


def service(client, *, init=None, schedule=pending, cleanup=None, provider=None):
    return research.ResearchService(research.ResearchServiceDependencies(
        client_provider=provider or (lambda: client), client_initializer=init or AsyncMock(),
        cleanup_due_remote_chats=AsyncMock(), schedule_chat_cleanup=schedule,
        resolve_model=lambda model: model, finalize_chat_cleanup=cleanup,
    ))


def operation(ledger, *, state="running", phase="start_returned", retained=False, bind_turn=False):
    ledger.create(HANDLE, "gemini_research", requested_model="pro", thinking_level="extended",
                  retain_chat=retained)
    ledger.update(HANDLE, state=state, phase="plan_outcome_unverified" if bind_turn else phase,
                  upstream_chat_id=CID)
    record = ledger.get(HANDLE)
    if bind_turn:
        assert ledger.bind_research_turn(HANDLE, account_key=record.account_key,
                                         chat_id=CID, response_id="r_plan", candidate_id="rc_plan")
        ledger.update(HANDLE, state=state, phase=phase)
    return ledger.get(HANDLE)


def test_fresh_research_uses_replacement_client_after_initialization(ledger):
    old, fresh = PlanClient(), PlanClient()
    selected = [old]
    async def initialize():
        selected[0] = fresh
    result = asyncio.run(service(old, init=initialize, provider=lambda: selected[0]).start(
        research.ResearchRequest(query="synthetic", model="pro", operation_id=HANDLE)))
    assert result.ok and result.data.state is OperationState.RUNNING
    old.create_deep_research_plan.assert_not_awaited()
    old.start_deep_research.assert_not_awaited()
    fresh.create_deep_research_plan.assert_awaited_once()
    fresh.start_deep_research.assert_awaited_once()


def test_initialization_account_switch_keeps_original_operation_protected(ledger, monkeypatch):
    client = PlanClient()
    async def initialize():
        monkeypatch.setenv("GEMINI_PSID", "foreign-synthetic-account")
    result = asyncio.run(service(client, init=initialize).start(
        research.ResearchRequest(query="synthetic", model="pro", operation_id=HANDLE)))
    assert not result.ok and result.data is None
    assert result.meta.verification_status == "account_mismatch_or_unbound"
    record = ledger.get(HANDLE)
    assert record.phase == "created" and record.cleanup_protected
    client.create_deep_research_plan.assert_not_awaited()


@pytest.mark.parametrize("scope_change", ["account", "lease"])
def test_research_resume_never_confirms_after_observer_loses_scope(ledger, monkeypatch, scope_change):
    record = operation(ledger, phase="plan_outcome_unverified", state="partial", bind_turn=True)
    assert ledger.claim_worker(HANDLE, "original")
    client = PlanClient()
    async def read(*args, **kwargs):
        if scope_change == "account":
            monkeypatch.setenv("GEMINI_PSID", "foreign-synthetic-account")
        else:
            ledger.retire_worker(HANDLE, "original")
            assert ledger.claim_worker(HANDLE, "replacement")
        return plan_fixture()
    monkeypatch.setattr(research, "read_existing_research_plan", read)
    result = asyncio.run(service(client).start(research.ResearchRequest(
        query="ignored", model="pro", operation_id=HANDLE), worker_token="original"))
    client.start_deep_research.assert_not_awaited()
    assert not result.ok and result.data is None
    assert ledger.get(record.operation_id).phase == "plan_outcome_unverified"
    assert ledger.get(record.operation_id).cleanup_protected


@pytest.mark.parametrize("proof", ["wrong_chat", "failed"])
def test_resume_cannot_confirm_without_reregistering_its_exact_cleanup(ledger, monkeypatch, proof):
    operation(ledger, phase="plan_outcome_unverified", state="partial")
    client = PlanClient()
    monkeypatch.setattr(research, "read_existing_research_plan", AsyncMock(return_value=plan_fixture()))
    def schedule(cid, **kwargs):
        return CleanupObservation(
            state=CleanupState.PENDING if proof == "wrong_chat" else CleanupState.FAILED,
            upstream_chat_id="c_foreign" if proof == "wrong_chat" else cid)
    asyncio.run(service(client, schedule=schedule).start(
        research.ResearchRequest(query="ignored", model="pro", operation_id=HANDLE)))
    client.start_deep_research.assert_not_awaited()
    assert ledger.get(HANDLE).phase == "plan_outcome_unverified"
    assert ledger.get(HANDLE).cleanup_protected


def test_resume_saves_immediately_ready_document_and_exact_plan_identity(ledger, monkeypatch):
    record = operation(ledger, phase="plan_outcome_unverified", state="partial")
    client = PlanClient(output=SimpleNamespace(state="completed", metadata=[CID, "r_report"],
                                                deep_research_document=ready_document()))
    monkeypatch.setattr(research, "read_existing_research_plan", AsyncMock(return_value=plan_fixture()))
    schedule_calls = []
    def schedule(cid, **kwargs):
        schedule_calls.append((cid, kwargs))
        return pending(cid, **kwargs)
    finalize = AsyncMock(return_value=CleanupObservation(state=CleanupState.COMPLETED, upstream_chat_id=CID))
    result = asyncio.run(service(client, schedule=schedule, cleanup=finalize).start(
        research.ResearchRequest(query="new query ignored", model="flash", operation_id=HANDLE, retain_chat=True)))
    assert result.ok and result.data.state is OperationState.COMPLETED and result.data.report_available
    saved = ledger.get(HANDLE)
    assert saved.phase == "research_report_saved" and saved.cleanup_state == "completed"
    assert (saved.upstream_response_id, saved.upstream_candidate_id) == ("r_plan", "rc_plan")
    assert saved.retain_chat is False and saved.requested_model == "pro"
    assert len(ledger.get_media_artifacts(HANDLE)) == 1
    assert schedule_calls[0][0] == CID
    assert schedule_calls[0][1]["_owner_account"] == record.account_key
    finalize.assert_awaited_once()
    assert finalize.await_args.kwargs["expected_account"] == record.account_key
    client.create_deep_research_plan.assert_not_awaited()


def test_new_research_rejects_cleanup_proof_for_other_chat(ledger):
    client = PlanClient()
    def schedule(cid, **kwargs):
        return CleanupObservation(state=CleanupState.PENDING, upstream_chat_id="c_other")
    asyncio.run(service(client, schedule=schedule).start(research.ResearchRequest(
        query="synthetic", model="pro", operation_id=HANDLE)))
    client.start_deep_research.assert_not_awaited()
    assert ledger.get(HANDLE).cleanup_protected


def test_research_failure_cleanup_account_switch_does_not_return_old_identity(ledger, monkeypatch):
    client = PlanClient()
    async def reject(*args, **kwargs):
        client.chat.cid = CID
        client.chat.metadata = [CID, "r_plan", "rc_plan"]
        raise research._ResearchPlanRejectedError(cid=CID)
    client.create_deep_research_plan.side_effect = reject
    async def cleanup(*args, **kwargs):
        monkeypatch.setenv("GEMINI_PSID", "foreign-synthetic-account")
        return CleanupObservation(state=CleanupState.COMPLETED, upstream_chat_id=CID)
    result = asyncio.run(service(client, cleanup=cleanup).start(
        research.ResearchRequest(query="synthetic", model="pro", operation_id=HANDLE)))
    assert not result.ok and result.data is None
    assert result.meta.verification_status == "account_mismatch_or_unbound"
    assert ledger.get(HANDLE).cleanup_state != "completed"


@pytest.mark.parametrize("wrong", ["cid", "metadata"])
def test_research_readback_does_not_save_explicit_foreign_response(ledger, wrong):
    operation(ledger, bind_turn=True)
    response = SimpleNamespace(deep_research_document=ready_document())
    if wrong == "cid":
        response.cid = "c_other"
    else:
        response.metadata = ["c_other", "r_report"]
    client = SimpleNamespace(fetch_latest_chat_response=AsyncMock(return_value=response))
    finalize = AsyncMock()
    result = asyncio.run(OperationService(ledger, lambda: client, AsyncMock(), finalize).get_result(HANDLE))
    assert result.data is not None and not result.data.report_available and not result.data.artifacts
    assert not ledger.get_media_artifacts(HANDLE) and ledger.get(HANDLE).cleanup_protected
    finalize.assert_not_awaited()


@pytest.mark.parametrize("state", ["failed", "cancelled", "unavailable"])
@pytest.mark.parametrize("include_report", [False, True])
def test_terminal_research_state_never_reauthenticates_or_resurrects(ledger, state, include_report):
    operation(ledger, state=state)
    initialize = AsyncMock()
    client = SimpleNamespace(fetch_latest_chat_response=AsyncMock(
        return_value=SimpleNamespace(deep_research_document=ready_document())))
    reader = OperationService(ledger, lambda: client, initialize)
    result = asyncio.run((reader.get_result if include_report else reader.get_status)(HANDLE))
    assert not result.ok and result.data.state.value == state
    initialize.assert_not_awaited()
    client.fetch_latest_chat_response.assert_not_awaited()
    assert ledger.get(HANDLE).state == state


def test_repeated_saved_report_read_does_not_reset_applied_cleanup_deadline(ledger):
    record = operation(ledger)
    save_research_result(ledger, record, ready_document())
    ledger.release_cleanup(HANDLE)
    ledger.update_cleanup(HANDLE, "pending")
    initialize, finalize = AsyncMock(), AsyncMock()
    reader = OperationService(ledger, lambda: None, initialize, finalize)
    first = asyncio.run(reader.get_result(HANDLE))
    second = asyncio.run(reader.get_result(HANDLE))
    assert first.ok and second.ok and first.data.report == second.data.report
    assert first.data.cleanup.state == second.data.cleanup.state == CleanupState.PENDING
    initialize.assert_not_awaited()
    finalize.assert_not_awaited()


def test_research_cleanup_foreign_observation_never_changes_local_state(ledger):
    record = operation(ledger)
    save_research_result(ledger, record, ready_document())
    finalize = AsyncMock(return_value=CleanupObservation(state=CleanupState.COMPLETED, upstream_chat_id="c_other"))
    result = asyncio.run(OperationService(ledger, lambda: None, AsyncMock(), finalize).get_result(HANDLE))
    assert result.ok and result.data.report_available
    assert ledger.get(HANDLE).cleanup_state != "completed"
    assert result.data.cleanup is None or result.data.cleanup.upstream_chat_id == CID
    assert any(w.code == "cleanup_unverified" for w in result.warnings)


def test_research_file_change_at_guard_release_never_invokes_finalizer(ledger, monkeypatch):
    record = operation(ledger)
    artifact = save_research_result(ledger, record, ready_document())
    original = ledger.release_cleanup
    def release(*args, **kwargs):
        value = original(*args, **kwargs)
        Path(artifact.local_path).unlink()
        return value
    monkeypatch.setattr(ledger, "release_cleanup", release)
    finalize = AsyncMock()
    result = asyncio.run(OperationService(ledger, lambda: None, AsyncMock(), finalize).get_result(HANDLE))
    assert result.data is not None and not result.data.report_available
    finalize.assert_not_awaited()


def test_research_wait_callback_cannot_return_removed_report(ledger):
    record = operation(ledger, retained=True)
    artifact = save_research_result(ledger, record, ready_document())
    ledger.release_cleanup(HANDLE)
    ledger.update_cleanup(HANDLE, "retained")
    async def progress(*args):
        Path(artifact.local_path).unlink()
    result = asyncio.run(OperationService(ledger, lambda: None, AsyncMock()).get_result(
        HANDLE, wait_seconds=1, on_progress=progress))
    assert result.data is not None and not result.data.report_available and not result.data.artifacts


def test_cached_research_report_rejects_identical_foreign_hardlink(ledger, tmp_path):
    import os
    record = operation(ledger)
    artifact = save_research_result(ledger, record, ready_document())
    path = Path(artifact.local_path)
    foreign = tmp_path / "foreign.md"
    foreign.write_bytes(path.read_bytes())
    path.unlink()
    os.link(foreign, path)
    with pytest.raises(ResearchResultUnavailable):
        load_research_result(ledger, record, include_text=True)
    assert foreign.read_text() == ready_document().content


def test_research_interruption_after_file_publish_recovers_local_commit_without_remote(ledger, monkeypatch):
    record = operation(ledger, retained=True, bind_turn=True)
    original = ledger.save_research_result_artifact
    def crash(*args, **kwargs):
        raise KeyboardInterrupt("simulated exit before core commit")
    monkeypatch.setattr(ledger, "save_research_result_artifact", crash)
    with pytest.raises(KeyboardInterrupt):
        save_research_result(ledger, record, ready_document())
    assert not ledger.get_media_artifacts(HANDLE)
    monkeypatch.setattr(ledger, "save_research_result_artifact", original)
    reopened = OperationStore(ledger.path)
    init = AsyncMock(side_effect=AssertionError("Recovered local report must not authenticate"))
    def provider():
        raise AssertionError("Recovered local report must not query upstream")
    result = asyncio.run(OperationService(reopened, provider, init).get_result(HANDLE))
    assert result.ok and result.data.report_available and result.data.report == ready_document().content
    assert len(reopened.get_media_artifacts(HANDLE)) == 1
    init.assert_not_awaited()


@pytest.mark.parametrize("include_report", [False, True])
def test_provider_account_switch_never_dispatches_research_read(ledger, monkeypatch, include_report):
    operation(ledger)
    client = SimpleNamespace(fetch_latest_chat_response=AsyncMock(), _batch_execute=AsyncMock())
    def provider():
        monkeypatch.setenv("GEMINI_PSID", "foreign-synthetic-account")
        return client
    reader = OperationService(ledger, provider, AsyncMock())
    result = asyncio.run((reader.get_result if include_report else reader.get_status)(HANDLE))
    assert not result.ok and result.data is None
    client.fetch_latest_chat_response.assert_not_awaited()
    client._batch_execute.assert_not_awaited()


def test_research_derivative_provider_switch_stops_fetch(ledger, monkeypatch):
    from src.services.research_reports import resolve_research_report
    def provider():
        monkeypatch.setenv("GEMINI_PSID", "foreign-synthetic-account")
        return object()
    fetch = AsyncMock()
    source, result = asyncio.run(resolve_research_report(chat_id=CID, operation_id=None,
        client_provider=provider, client_initializer=AsyncMock(), fetch_report=fetch))
    assert source is None and not result.ok
    fetch.assert_not_awaited()


def test_retained_research_worker_still_saves_report_before_retiring(ledger, monkeypatch):
    operation(ledger, retained=True)
    ledger.update_cleanup(HANDLE, "retained")
    assert ledger.claim_worker(HANDLE, "observer")
    client = SimpleNamespace(fetch_latest_chat_response=AsyncMock(
        return_value=SimpleNamespace(metadata=[CID, "r_report"], deep_research_document=ready_document())))
    monkeypatch.setattr(client_wrapper, "init_startup_infrastructure", lambda: None)
    monkeypatch.setattr(client_wrapper, "_drain_due_cleanup", AsyncMock())
    monkeypatch.setattr(client_wrapper, "_client_manager", SimpleNamespace(reset_async=AsyncMock()))
    monkeypatch.setattr(client_wrapper, "initialize_client", AsyncMock())
    monkeypatch.setattr(client_wrapper, "get_gemini_client", lambda: client)
    monkeypatch.setattr(client_wrapper, "finalize_remote_chat_cleanup", AsyncMock())
    asyncio.run(operation_worker.run_worker({"kind": "research_observe", "operation_id": HANDLE,
        "worker_token": "observer"}, store=ledger, observation_seconds=1, poll_seconds=0.001))
    saved = ledger.get(HANDLE)
    assert saved.state == "completed" and saved.phase == "research_report_saved"
    assert saved.cleanup_state == "retained" and saved.worker_token is None
    assert len(ledger.get_media_artifacts(HANDLE)) == 1


@pytest.mark.parametrize("interrupt", ["before_link", "after_link"])
def test_research_publication_receipt_recovers_interrupted_link(ledger, monkeypatch, interrupt):
    """The two-name publication window must not require another upstream read."""
    import os
    record = operation(ledger, retained=True, bind_turn=True)
    link = os.link

    def crash(source, destination, *args, **kwargs):
        if Path(destination).name == "research-report.md":
            if interrupt == "after_link":
                link(source, destination, *args, **kwargs)
            raise KeyboardInterrupt("simulated publication crash")
        return link(source, destination, *args, **kwargs)

    monkeypatch.setattr(os, "link", crash)
    with pytest.raises(KeyboardInterrupt):
        save_research_result(ledger, record, ready_document())
    monkeypatch.setattr(os, "link", link)
    assert not ledger.get_media_artifacts(HANDLE)
    assert ledger.get(HANDLE).cleanup_protected
    reopened = OperationStore(ledger.path)
    initialize = AsyncMock(side_effect=AssertionError("No authentication for local recovery"))
    result = asyncio.run(OperationService(reopened, lambda: None, initialize).get_result(HANDLE))
    assert result.ok and result.data.report_available
    assert result.data.report == ready_document().content
    assert Path(result.data.artifacts[0].local_path).stat().st_nlink == 1
    assert list(Path(result.data.artifacts[0].local_path).parent.iterdir()) == [Path(result.data.artifacts[0].local_path)]
    initialize.assert_not_awaited()


def test_research_concurrent_result_reads_finalize_only_once(ledger):
    record = operation(ledger)
    save_research_result(ledger, record, ready_document())
    entered, resume = asyncio.Event(), asyncio.Event()
    calls = []

    async def cleanup(cid, **kwargs):
        calls.append(cid)
        if len(calls) == 1:
            entered.set()
            await resume.wait()
        return CleanupObservation(state=CleanupState.PENDING, upstream_chat_id=cid)

    async def run():
        readers = [OperationService(OperationStore(ledger.path), lambda: None, AsyncMock(), cleanup)
                   for _ in range(2)]
        first = asyncio.create_task(readers[0].get_result(HANDLE))
        await entered.wait()
        second = await readers[1].get_result(HANDLE)
        resume.set()
        original = await first
        assert original.ok and second.ok and original.data.report == second.data.report

    asyncio.run(run())
    assert calls == [CID]
    assert ledger.get(HANDLE).cleanup_state == "pending"


def _foreground_server(monkeypatch, *, provider, initializer=None):
    from src.adapters.mcp_sdk import MCPServer
    from src.tools import research as tools
    monkeypatch.setattr(tools, "new_operation_id", lambda: HANDLE)
    monkeypatch.setattr(tools, "get_gemini_client", provider)
    monkeypatch.setattr(tools, "initialize_client", initializer or AsyncMock())
    monkeypatch.setattr(tools, "cleanup_due_remote_chats", AsyncMock())
    monkeypatch.setattr(tools, "schedule_remote_chat_cleanup", pending)
    monkeypatch.setattr(tools, "finalize_remote_chat_cleanup", AsyncMock(
        return_value=CleanupObservation(state=CleanupState.COMPLETED, upstream_chat_id=CID)))
    server = MCPServer("research-lifecycle-test")
    tools.register_research_tools(server)
    return server, tools


def test_foreground_research_acquires_replacement_after_auth(ledger, monkeypatch):
    old, fresh = PlanClient(), PlanClient()
    selected = [old]

    async def initialize():
        selected[0] = fresh

    server, _ = _foreground_server(monkeypatch, provider=lambda: selected[0], initializer=initialize)
    result = asyncio.run(server.call_tool("gemini_deep_research", {
        "query": "synthetic", "model": "pro", "background": False, "wait_for_completion": False,
    }))
    assert HANDLE in str(result) and ledger.get(HANDLE).state == "running"
    old.create_deep_research_plan.assert_not_awaited()
    fresh.create_deep_research_plan.assert_awaited_once()
    fresh.start_deep_research.assert_awaited_once()


def test_foreground_research_commits_started_state_before_cancellable_wait(ledger, monkeypatch):
    client = PlanClient()
    entered = asyncio.Event()

    async def wait(*args, **kwargs):
        entered.set()
        await asyncio.Event().wait()

    client.wait_for_deep_research.side_effect = wait
    server, _ = _foreground_server(monkeypatch, provider=lambda: client)

    async def run():
        task = asyncio.create_task(server.call_tool("gemini_deep_research", {
            "query": "synthetic", "background": False, "wait_for_completion": True,
        }))
        await asyncio.wait_for(entered.wait(), timeout=2)
        original = ledger.get(HANDLE)
        assert original.phase == "start_returned" and original.state == "running"
        assert original.worker_token and original.cleanup_protected
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(run())
    assert ledger.get(HANDLE).worker_token is None
    assert ledger.get(HANDLE).upstream_chat_id == CID
    assert ledger.get(HANDLE).cleanup_protected


def test_foreground_fallback_switch_preserves_original_guard_without_leak(ledger, monkeypatch):
    from gemini_web_core.infrastructure.account_identity import current_account_key
    original_account = current_account_key()

    async def generate(*args, **kwargs):
        monkeypatch.setenv("GEMINI_PSID", "foreign-synthetic-account")
        return SimpleNamespace(metadata=[CID, "r_late"], text="PRIVATE_FALLBACK_SENTINEL")

    client = SimpleNamespace(generate_content=AsyncMock(side_effect=generate))
    server, tools = _foreground_server(monkeypatch, provider=lambda: client)
    schedule = AsyncMock()
    monkeypatch.setattr(tools, "schedule_remote_chat_cleanup", schedule)
    result = asyncio.run(server.call_tool("gemini_deep_research", {
        "query": "synthetic", "background": False, "wait_for_completion": False,
    }))
    assert "PRIVATE_FALLBACK_SENTINEL" not in str(result) and CID not in str(result)
    assert ledger.get(HANDLE).account_key == original_account
    assert ledger.get(HANDLE).upstream_chat_id == CID and ledger.get(HANDLE).cleanup_protected
    schedule.assert_not_called()


def test_native_browser_cookie_from_another_account_cannot_dispatch(ledger, monkeypatch):
    from gemini_web_core import client_manager
    from src.infrastructure import native_research_browser
    monkeypatch.setenv("GEMINI_WEB_RESEARCH_TRANSPORT", "native")
    monkeypatch.setattr(client_manager, "get_extra_cookies",
                        lambda: {"__Secure-1PSID": "foreign-synthetic-cookie"})
    browser = AsyncMock()
    monkeypatch.setattr(native_research_browser, "run_native_research_browser", browser)
    result = asyncio.run(service(PlanClient()).start(research.ResearchRequest(
        query="synthetic", model="pro", operation_id=HANDLE)))
    browser.assert_not_awaited()
    assert not result.ok
    assert ledger.get(HANDLE).upstream_chat_id is None


@pytest.mark.parametrize("during_claim", ["account", "identity", "terminal"])
def test_research_durable_confirmation_claim_rechecks_original_scope(ledger, monkeypatch, during_claim):
    client = PlanClient()
    monkeypatch.setattr(research, "OperationStore", lambda: ledger)
    original_claim = ledger.claim_research_confirmation

    def claim(handle, *, expected_phase):
        claimed = original_claim(handle, expected_phase=expected_phase)
        assert claimed
        if during_claim == "account":
            monkeypatch.setenv("GEMINI_PSID", "foreign-synthetic-account")
        elif during_claim == "terminal":
            ledger.update(handle, state="cancelled", phase="confirmation_requested")
        else:
            with ledger._connect() as db:
                db.execute("UPDATE operations SET upstream_response_id=? WHERE operation_id=?",
                           ("r_other", handle))
        return claimed

    monkeypatch.setattr(ledger, "claim_research_confirmation", claim)
    asyncio.run(service(client).start(research.ResearchRequest(
        query="synthetic", model="pro", operation_id=HANDLE)))
    client.start_deep_research.assert_not_awaited()
    current = ledger.get(HANDLE)
    assert current.cleanup_protected
    if during_claim == "terminal":
        assert current.state == "cancelled"
    else:
        assert current.phase == "confirmation_requested"


def test_background_research_revalidates_scope_after_poll_delay(ledger, monkeypatch):
    operation(ledger, phase="plan_outcome_unverified", state="partial")
    assert ledger.claim_worker(HANDLE, "observer")
    monkeypatch.setattr(client_wrapper, "init_startup_infrastructure", lambda: None)
    monkeypatch.setattr(client_wrapper, "_drain_due_cleanup", AsyncMock())
    monkeypatch.setattr(client_wrapper, "_client_manager", SimpleNamespace(reset_async=AsyncMock()))
    start = AsyncMock()
    monkeypatch.setattr(operation_worker, "_research", start)

    async def run():
        asyncio.get_running_loop().call_later(0.01, monkeypatch.setenv,
                                              "GEMINI_PSID", "foreign-synthetic-account")
        await operation_worker.run_worker({"kind": "research_resume", "operation_id": HANDLE,
            "worker_token": "observer"}, store=ledger, observation_seconds=0.15, poll_seconds=0.05)

    asyncio.run(run())
    assert start.await_count == 1
    assert ledger.get(HANDLE).phase == "plan_outcome_unverified" and ledger.get(HANDLE).cleanup_protected


def test_research_checkpoint_never_replaces_different_saved_plan_id(ledger):
    operation(ledger, phase="plan_outcome_unverified", state="partial")
    ledger.update(HANDLE, state="partial", phase="plan_outcome_unverified",
                  upstream_operation_id="original-plan-id")
    scheduled = []
    with pytest.raises(research.ResearchCleanupPreconditionError):
        research.research_cleanup_checkpoint(
            ledger, HANDLE, plan_fixture(), SimpleNamespace(cid=CID),
            retain_chat=False, delete_after_seconds=None, source="gemini_research",
            schedule_chat_cleanup=lambda *args, **kwargs: scheduled.append(args),
        )
    assert ledger.get(HANDLE).upstream_operation_id == "original-plan-id"
    assert ledger.get(HANDLE).cleanup_protected and not scheduled


def test_research_checkpoint_uses_exact_plan_identity_when_chat_omits_turn(ledger):
    client = PlanClient()

    async def plan(*args, **kwargs):
        client.chat.cid = CID
        return plan_fixture()

    client.create_deep_research_plan.side_effect = plan
    result = asyncio.run(service(client).start(research.ResearchRequest(
        query="synthetic", model="pro", operation_id=HANDLE)))
    assert result.ok and result.data.state == OperationState.RUNNING
    row = ledger.get(HANDLE)
    assert (row.upstream_response_id, row.upstream_candidate_id) == ("r_plan", "rc_plan")
    assert row.upstream_operation_id == "synthetic_research"
