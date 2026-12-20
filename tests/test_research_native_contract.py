"""Offline contract against the installed Gemini research helper implementation."""

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from gemini_webapi import GeminiClient
from gemini_webapi.exceptions import GeminiError
from gemini_webapi.types import Candidate, DeepResearchPlan, ModelOutput
from gemini_webapi.utils import extract_deep_research_plan

from src.domain import CleanupObservation, CleanupState
from src.services.research import ResearchRequest, ResearchService, ResearchServiceDependencies


@pytest.fixture(autouse=True)
def _synthetic_account(monkeypatch):
    monkeypatch.setenv("GEMINI_PSID", "synthetic-offline-test-account")


class _NativeContractClient(GeminiClient):
    """Use the real SDK chat/plan/start methods with a deterministic transport."""

    def __init__(self):
        super().__init__()
        self.calls = []

    async def generate_content(self, prompt, **kwargs):
        self.calls.append((prompt, kwargs))
        chat = kwargs["chat"]
        chat.cid = "c_native_contract"
        plan = DeepResearchPlan(title="Plan", confirm_prompt="Begin research") if len(self.calls) == 1 else None
        response = ModelOutput(
            metadata=["c_native_contract", "r_native", "rc_native"],
            candidates=[Candidate(rcid="rc_native", text="Research reply", deep_research_plan=plan)],
        )
        chat.last_output = response
        return response


@pytest.mark.parametrize("blocked_phase", ["initialize", "read_plan"])
def test_existing_plan_readback_transport_failure_never_confirms(monkeypatch, tmp_path, blocked_phase):
    import src.services.research as research
    from gemini_web_core.infrastructure.operation_store import OperationStore

    handle = "op_" + "a" * 32
    store = OperationStore(tmp_path / "operations.sqlite")
    store.create(handle, "gemini_research", requested_model="pro", thinking_level="extended")
    store.update(handle, state="partial", phase="plan_outcome_unverified", upstream_chat_id="c_fixture")
    monkeypatch.setattr(research, "OperationStore", lambda: store)
    client = SimpleNamespace(start_deep_research=AsyncMock(), create_deep_research_plan=AsyncMock())
    async def blocked(*_args, **_kwargs):
        raise asyncio.TimeoutError

    initializer = AsyncMock(side_effect=blocked if blocked_phase == "initialize" else None)
    read = AsyncMock(side_effect=blocked)
    monkeypatch.setattr(research, "read_existing_research_plan", read)
    service = ResearchService(ResearchServiceDependencies(
        client_provider=lambda: client, client_initializer=initializer, cleanup_due_remote_chats=AsyncMock(),
        schedule_chat_cleanup=lambda *args, **kwargs: None, resolve_model=lambda model: model,
    ))
    result = asyncio.run(service.start(ResearchRequest(query="ignored", operation_id=handle)))
    assert result.data.operation_id == handle
    assert store.get(handle).phase == "plan_outcome_unverified"
    assert store.get(handle).cleanup_protected
    client.start_deep_research.assert_not_awaited()
    client.create_deep_research_plan.assert_not_awaited()
    assert read.await_count == (blocked_phase == "read_plan")


@pytest.mark.parametrize("protected", [False, True])
def test_expired_plan_only_recovers_when_protected(monkeypatch, tmp_path, protected):
    import src.services.research as research
    from gemini_web_core.infrastructure.operation_store import OperationStore, RETENTION_SECONDS

    handle = "op_" + "b" * 32
    store = OperationStore(tmp_path / "operations.sqlite", clock=lambda: 100.0)
    store.create(handle, "gemini_research", requested_model="pro", thinking_level="extended")
    store.update(handle, state="partial", phase="plan_outcome_unverified", upstream_chat_id="c_fixture")
    if not protected:
        store.release_cleanup(handle)
    store.clock = lambda: 100.0 + RETENTION_SECONDS + 1
    monkeypatch.setattr(research, "OperationStore", lambda: store)
    service = ResearchService(ResearchServiceDependencies(
        client_provider=lambda: None, client_initializer=AsyncMock(), cleanup_due_remote_chats=AsyncMock(),
        schedule_chat_cleanup=lambda *args, **kwargs: None, resolve_model=lambda model: model,
    ))
    resume = AsyncMock(return_value=research.research_unknown_result(
        "gemini_research", handle, None, SimpleNamespace(cid="c_fixture"),
    ))
    monkeypatch.setattr(service, "_resume_existing_plan", resume)
    result = asyncio.run(service.start(ResearchRequest(query="ignored", operation_id=handle)))
    assert resume.await_count == protected
    if not protected:
        assert result.meta.verification_status == "operation_expired"


@pytest.mark.parametrize("identity", ["matching", "missing", "different", "claimed"])
def test_research_rejection_only_finalizes_exact_unclaimed_turn(monkeypatch, tmp_path, identity):
    import src.services.research as research
    from gemini_web_core.infrastructure.operation_store import OperationStore

    handle = "op_" + "c" * 32
    store = OperationStore(tmp_path / "operations.sqlite")
    store.create(handle, "gemini_research", requested_model="pro", thinking_level="extended")
    record = store.get(handle)
    store.update(handle, state="partial", phase="plan_outcome_unverified", upstream_chat_id="c_fixture")
    if identity != "missing":
        assert store.bind_research_turn(handle, account_key=record.account_key, chat_id="c_fixture",
                                        response_id="r_other" if identity == "different" else "r_fixture",
                                        candidate_id="rc_fixture")
    if identity == "claimed":
        assert store.claim_research_confirmation(handle, expected_phase="plan_outcome_unverified")
    monkeypatch.setattr(research, "OperationStore", lambda: store)
    monkeypatch.setattr(research, "read_existing_research_plan", AsyncMock(return_value=research._ResearchPlanRejection(
        ("c_fixture", "r_fixture", "rc_fixture"),
    )))
    finalize = AsyncMock(return_value=CleanupObservation(state=CleanupState.COMPLETED, upstream_chat_id="c_fixture"))
    client = SimpleNamespace(start_deep_research=AsyncMock(), create_deep_research_plan=AsyncMock())
    service = ResearchService(ResearchServiceDependencies(
        client_provider=lambda: client, client_initializer=AsyncMock(), cleanup_due_remote_chats=AsyncMock(),
        schedule_chat_cleanup=lambda *args, **kwargs: None, resolve_model=lambda model: model,
        finalize_chat_cleanup=finalize,
    ))
    result = asyncio.run(service.start(ResearchRequest(query="ignored", operation_id=handle)))
    saved = store.get(handle)
    assert (saved.phase == "plan_rejected") == (identity == "matching")
    assert saved.cleanup_protected == (identity != "matching")
    assert finalize.await_count == (identity == "matching")
    if identity == "matching":
        assert result.error.code.value == "UPSTREAM_REJECTED"
    client.start_deep_research.assert_not_awaited()
    client.create_deep_research_plan.assert_not_awaited()


def test_research_rejection_and_confirmation_claim_are_mutually_exclusive(tmp_path):
    from gemini_web_core.infrastructure.operation_store import OperationStore

    first = OperationStore(tmp_path / "operations.sqlite")
    second = OperationStore(first.path)
    for index, reject_first in enumerate((True, False)):
        handle = "op_" + str(index) * 32
        first.create(handle, "gemini_research", requested_model="pro", thinking_level="extended")
        first.update(handle, state="partial", phase="plan_outcome_unverified", upstream_chat_id="c_fixture")
        account = first.get(handle).account_key
        assert first.bind_research_turn(handle, account_key=account, chat_id="c_fixture",
                                        response_id="r_fixture", candidate_id="rc_fixture")
        def reject():
            return first.reject_research_turn(handle, account_key=account, chat_id="c_fixture",
                                              response_id="r_fixture", candidate_id="rc_fixture")
        def claim():
            return second.claim_research_confirmation(handle, expected_phase="plan_outcome_unverified")
        if reject_first:
            assert reject() and not claim()
        else:
            assert claim() and not reject()


def test_installed_native_research_helpers_create_plan_then_confirm_once(monkeypatch, tmp_path):
    monkeypatch.setenv("GEMINI_OPERATION_DB_PATH", str(tmp_path / "operations.sqlite"))
    client = _NativeContractClient()
    scheduled = []

    def schedule(cid, *, retain_chat, delete_after_seconds, source):
        scheduled.append((cid, retain_chat, delete_after_seconds, source))
        return CleanupObservation(state=CleanupState.PENDING, upstream_chat_id=cid)

    service = ResearchService(ResearchServiceDependencies(
        client_provider=lambda: client, client_initializer=AsyncMock(), cleanup_due_remote_chats=AsyncMock(),
        schedule_chat_cleanup=schedule, resolve_model=lambda model: model,
    ))
    result = asyncio.run(service.start(ResearchRequest(query="Compare two missions")))

    assert result.ok and result.data.upstream_chat_id == "c_native_contract"
    assert len(client.calls) == 2
    assert client.calls[0][0].startswith("Compare two missions")
    assert client.calls[1][0] == "Begin research"
    assert all(kwargs["deep_research"] is True for _, kwargs in client.calls)
    assert client.calls[0][1]["chat"] is client.calls[1][1]["chat"]
    assert scheduled == [("c_native_contract", False, 1800, "gemini_research")]


def test_plan_failure_reports_only_allowlisted_reason_and_phase(monkeypatch, tmp_path, caplog):
    monkeypatch.setenv("GEMINI_OPERATION_DB_PATH", str(tmp_path / "operations.sqlite"))
    client = _NativeContractClient()
    client.create_deep_research_plan = AsyncMock(
        side_effect=GeminiError("Gemini did not return a deep research plan. Preview: 'PRIVATE OUTPUT'"),
    )
    service = ResearchService(ResearchServiceDependencies(
        client_provider=lambda: client, client_initializer=AsyncMock(), cleanup_due_remote_chats=AsyncMock(),
        schedule_chat_cleanup=lambda *args, **kwargs: None, resolve_model=lambda model: model,
    ))
    result = asyncio.run(service.start(ResearchRequest(query="test")))
    assert not result.ok
    assert result.meta.details["exception_type"] == "GeminiError"
    assert result.meta.details["failure_phase"] == "plan"
    assert result.meta.details["failure_reason"] == "plan_missing"
    assert "PRIVATE OUTPUT" not in str(result.to_dict())
    assert "PRIVATE OUTPUT" not in caplog.text


def test_installed_read_chat_drops_structured_plan_from_a_synthetic_candidate(monkeypatch):
    """Characterize SDK recovery; this synthetic observation is not a live compatibility claim."""
    import gemini_webapi.components.chat_mixin as chat_mixin

    candidate = [None] * 13
    candidate[0] = "rc_synthetic"
    candidate[8] = [2]
    candidate[12] = [{"56": ["Synthetic plan", [[None, "Step", "Details"]], None, ["Start"]]}]
    assert extract_deep_research_plan(candidate) is not None
    turn = [[None, "r_synthetic"], None, None, [[candidate]]]
    part = [None, None, json.dumps([[turn]])]
    monkeypatch.setattr(chat_mixin, "extract_json_from_response", lambda _: [part])
    client = GeminiClient()
    monkeypatch.setattr(client, "_check_account_status", lambda **kwargs: True)
    monkeypatch.setattr(client, "_batch_execute", AsyncMock(return_value=SimpleNamespace(text="synthetic")))
    monkeypatch.setattr(client, "_parse_candidate", lambda *args: ("Plan text", None, [], [], [], [], []))

    history = asyncio.run(client.read_chat("c_synthetic"))
    assert history and history.turns
    assert history.turns[0].model_output.deep_research_plan is None


def test_installed_sdk_ready_document_without_plan_is_preserved_and_never_confirmed(tmp_path, monkeypatch):
    from gemini_webapi.types import DeepResearchDocument
    from src.domain import OperationState
    from gemini_web_core.infrastructure.operation_store import OperationStore
    from src.services.operations import OperationService

    for has_text in (False, True):
        class ReadyClient(_NativeContractClient):
            async def generate_content(self, prompt, **kwargs):
                self.calls.append((prompt, kwargs))
                chat = kwargs["chat"]
                chat.cid = "c_ready"
                output = ModelOutput(
                    metadata=["c_ready", "r_ready", "rc_ready"],
                    candidates=[Candidate(rcid="rc_ready", text="Finished" if has_text else "",
                                          deep_research_document=DeepResearchDocument(content="Actual report"))],
                )
                chat.last_output = output
                self.output = output
                return output

        client = ReadyClient()
        # Empty text causes the actual SDK helper to attempt its ordinary
        # read-back; simulate a failed read-back without another generation.
        client.fetch_latest_chat_response = AsyncMock(side_effect=[None, None, client] if not has_text else [None])
        path = tmp_path / f"ready-{has_text}.sqlite"
        monkeypatch.setenv("GEMINI_OPERATION_DB_PATH", str(path))
        store = OperationStore(path)
        cleanup = AsyncMock(return_value=CleanupObservation(state=CleanupState.COMPLETED, upstream_chat_id="c_ready"))
        service = ResearchService(ResearchServiceDependencies(
            client_provider=lambda: client, client_initializer=AsyncMock(), cleanup_due_remote_chats=AsyncMock(),
            schedule_chat_cleanup=lambda cid, **kwargs: CleanupObservation(state=CleanupState.PENDING, upstream_chat_id=cid),
            resolve_model=lambda model: model, finalize_chat_cleanup=cleanup,
        ))
        result = asyncio.run(service.start(ResearchRequest(query="Synthetic", operation_id="op_" + "a" * 32)))
        assert result.ok and result.data.state is OperationState.COMPLETED and result.data.report_available
        assert len(client.calls) == 1
        assert not store.is_cleanup_protected("c_ready")
        assert store.get_media_artifacts(result.data.operation_id)
        cleanup.assert_awaited_once()
        client.fetch_latest_chat_response = AsyncMock(return_value=client.output)
        read = asyncio.run(OperationService(store, lambda: client, AsyncMock(), cleanup).get_result(result.data.operation_id))
        assert read.ok and read.data.report == "Actual report"
        assert not store.is_cleanup_protected("c_ready")
        cleanup.assert_awaited_once()
        client.fetch_latest_chat_response.assert_not_awaited()


def test_installed_sdk_plan_missing_does_not_promote_ordinary_or_empty_document(tmp_path, monkeypatch):
    from gemini_webapi.types import DeepResearchDocument
    import src.services.research as research
    from gemini_web_core.infrastructure.operation_store import OperationStore

    read_plan = AsyncMock(return_value=None)
    monkeypatch.setattr(research, "read_existing_research_plan", read_plan)
    for with_document in (False, True):
        class NotReadyClient(_NativeContractClient):
            async def generate_content(self, prompt, **kwargs):
                self.calls.append((prompt, kwargs))
                chat = kwargs["chat"]
                chat.cid = "c_not_ready"
                output = ModelOutput(metadata=["c_not_ready", "r", "rc"], candidates=[Candidate(
                    rcid="rc", text="ordinary reply", deep_research_document=(
                        DeepResearchDocument(content="") if with_document else None),
                )])
                chat.last_output = output
                return output

        path = tmp_path / f"negative-{with_document}.sqlite"
        monkeypatch.setenv("GEMINI_OPERATION_DB_PATH", str(path))
        client = NotReadyClient()
        cleanup = AsyncMock(return_value=CleanupObservation(state=CleanupState.COMPLETED, upstream_chat_id="c_not_ready"))
        service = ResearchService(ResearchServiceDependencies(
            client_provider=lambda: client, client_initializer=AsyncMock(), cleanup_due_remote_chats=AsyncMock(),
            schedule_chat_cleanup=lambda cid, **kwargs: CleanupObservation(state=CleanupState.PENDING, upstream_chat_id=cid),
            resolve_model=lambda model: model, finalize_chat_cleanup=cleanup,
        ))
        result = asyncio.run(service.start(ResearchRequest(query="Synthetic")))
        assert result.ok and result.data.state.value == "partial"
        assert result.meta.verification_status == "start_outcome_unverified"
        assert len(client.calls) == 1
        assert OperationStore(path).is_cleanup_protected("c_not_ready")
        cleanup.assert_not_awaited()
    assert read_plan.await_count == 2


def test_late_plan_cid_is_checkpointed_after_caller_cancellation_without_replay(tmp_path, monkeypatch):
    from gemini_web_core.infrastructure.operation_store import OperationStore

    monkeypatch.setenv("GEMINI_OPERATION_DB_PATH", str(tmp_path / "late.sqlite"))
    client = _NativeContractClient()
    entered = asyncio.Event()
    async def late_plan(query, chat=None, model=None):
        entered.set()
        try:
            await asyncio.sleep(30)
        except asyncio.CancelledError:
            await asyncio.sleep(0.03)
            chat.cid = "c_late"
            return DeepResearchPlan(title="late")
    client.create_deep_research_plan = AsyncMock(side_effect=late_plan)
    client.start_deep_research = AsyncMock()
    service = ResearchService(ResearchServiceDependencies(
        client_provider=lambda: client, client_initializer=AsyncMock(), cleanup_due_remote_chats=AsyncMock(),
        schedule_chat_cleanup=lambda cid, **kwargs: CleanupObservation(state=CleanupState.PENDING, upstream_chat_id=cid),
        resolve_model=lambda model: model,
    ))
    async def run():
        handle = "op_" + "b" * 32
        task = asyncio.create_task(service.start(ResearchRequest(query="synthetic", operation_id=handle)))
        await entered.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        await asyncio.sleep(0.08)
        store = OperationStore()
        record = store.get(handle)
        assert record.phase == "plan_outcome_unverified"
        assert record.upstream_chat_id == "c_late"
        assert store.is_cleanup_protected("c_late")
        assert client.create_deep_research_plan.await_count == 1
        client.start_deep_research.assert_not_awaited()
    asyncio.run(run())


def test_explicit_plan_rejection_cleans_up_without_claiming_unknown(tmp_path, monkeypatch):
    monkeypatch.setenv("GEMINI_OPERATION_DB_PATH", str(tmp_path / "rejected.sqlite"))
    client = _NativeContractClient()
    async def reject(query, chat=None, model=None):
        raise GeminiError("Permission denied. Account status: restricted")
    client.create_deep_research_plan = AsyncMock(side_effect=reject)
    cleanup = AsyncMock(return_value=CleanupObservation(state=CleanupState.COMPLETED, upstream_chat_id="c_rejected"))
    service = ResearchService(ResearchServiceDependencies(
        client_provider=lambda: client, client_initializer=AsyncMock(), cleanup_due_remote_chats=AsyncMock(),
        schedule_chat_cleanup=lambda cid, **kwargs: CleanupObservation(state=CleanupState.PENDING, upstream_chat_id=cid),
        resolve_model=lambda model: model, finalize_chat_cleanup=cleanup,
    ))
    result = asyncio.run(service.start(ResearchRequest(query="synthetic")))
    assert not result.ok and result.meta.details["failure_reason"] == "account_restricted"
    cleanup.assert_not_awaited()


def test_cancelled_plan_late_cid_gets_protected_without_restart(tmp_path, monkeypatch):
    from gemini_web_core.infrastructure.operation_store import OperationStore

    monkeypatch.setenv("GEMINI_OPERATION_DB_PATH", str(tmp_path / "cancel-late.sqlite"))
    client = _NativeContractClient()
    entered = asyncio.Event()
    async def late_plan(query, chat=None, model=None):
        entered.set()
        try:
            await asyncio.sleep(30)
        except asyncio.CancelledError:
            await asyncio.sleep(0.02)
            chat.cid = "c_cancel_late"
            return DeepResearchPlan(title="late")
    client.create_deep_research_plan = AsyncMock(side_effect=late_plan)
    client.start_deep_research = AsyncMock()
    service = ResearchService(ResearchServiceDependencies(
        client_provider=lambda: client, client_initializer=AsyncMock(), cleanup_due_remote_chats=AsyncMock(),
        schedule_chat_cleanup=lambda cid, **kwargs: CleanupObservation(state=CleanupState.PENDING, upstream_chat_id=cid),
        resolve_model=lambda model: model,
    ))
    async def run():
        task = asyncio.create_task(service.start(ResearchRequest(query="synthetic", operation_id="op_" + "c" * 32)))
        await entered.wait()
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
        await asyncio.sleep(0.06)
        store = OperationStore()
        record = store.get("op_" + "c" * 32)
        assert record.upstream_chat_id == "c_cancel_late"
        assert store.is_cleanup_protected("c_cancel_late")
        assert client.create_deep_research_plan.await_count == 1
        client.start_deep_research.assert_not_awaited()
    asyncio.run(run())


def test_plan_missing_reads_original_plan_then_confirms_once(tmp_path, monkeypatch):
    import src.services.research as research
    from src.domain import OperationState
    from gemini_web_core.infrastructure.rpc_parsers import RPCEnvelope, RPCParseResult

    monkeypatch.setenv("GEMINI_OPERATION_DB_PATH", str(tmp_path / "recover-plan.sqlite"))
    class MissingSDKPlan(_NativeContractClient):
        async def generate_content(self, prompt, **kwargs):
            self.calls.append((prompt, kwargs))
            chat = kwargs["chat"]
            chat.cid = "c_existing"
            output = ModelOutput(metadata=["c_existing", "r_existing", "rc_existing"],
                                 candidates=[Candidate(rcid="rc_existing", text="Plan reply")])
            chat.last_output = output
            return output
    client = MissingSDKPlan()
    client.start_deep_research = AsyncMock(return_value=SimpleNamespace(state="running", text="started"))
    monkeypatch.setattr(research, "execute_contract", AsyncMock(return_value=SimpleNamespace(status_code=200, text="fixture")))
    monkeypatch.setattr(research, "parse_rpc_envelope", lambda *_: RPCEnvelope(True, 1, ([None],)))
    monkeypatch.setattr(research, "parse_contract_body", lambda *a, **k: RPCParseResult("success", {
        "plan": {"title": "Existing plan", "confirm_prompt": "Start research"},
        "metadata": ["c_existing", "r_existing", "rc_existing"],
    }))
    service = ResearchService(ResearchServiceDependencies(
        client_provider=lambda: client, client_initializer=AsyncMock(), cleanup_due_remote_chats=AsyncMock(),
        schedule_chat_cleanup=lambda cid, **kw: CleanupObservation(state=CleanupState.PENDING, upstream_chat_id=cid),
        resolve_model=lambda model: model,
    ))
    result = asyncio.run(service.start(ResearchRequest(query="synthetic")))
    assert result.ok and result.data.state is OperationState.RUNNING
    assert len(client.calls) == 1
    assert client.start_deep_research.await_count == 1
    plan = client.start_deep_research.await_args.args[0]
    chat = client.start_deep_research.await_args.kwargs["chat"]
    assert plan.metadata == ["c_existing", "r_existing", "rc_existing"]
    assert (chat.cid, chat.rid, chat.rcid) == tuple(plan.metadata)


def test_plan_missing_without_verified_readback_never_confirms(tmp_path, monkeypatch):
    import src.services.research as research
    from gemini_web_core.infrastructure.rpc_parsers import RPCEnvelope, RPCParseResult

    monkeypatch.setenv("GEMINI_OPERATION_DB_PATH", str(tmp_path / "empty-plan.sqlite"))
    client = _NativeContractClient()
    async def missing(query, chat=None, model=None):
        chat.cid = "c_unknown_plan"
        raise GeminiError("Gemini did not return a deep research plan.")
    client.create_deep_research_plan = AsyncMock(side_effect=missing)
    client.start_deep_research = AsyncMock()
    monkeypatch.setattr(research, "execute_contract", AsyncMock(return_value=SimpleNamespace(status_code=200, text="fixture")))
    monkeypatch.setattr(research, "parse_rpc_envelope", lambda *_: RPCEnvelope(True, 1, ([None],)))
    monkeypatch.setattr(research, "parse_contract_body", lambda *a, **k: RPCParseResult("empty"))
    service = ResearchService(ResearchServiceDependencies(
        client_provider=lambda: client, client_initializer=AsyncMock(), cleanup_due_remote_chats=AsyncMock(),
        schedule_chat_cleanup=lambda cid, **kw: CleanupObservation(state=CleanupState.PENDING, upstream_chat_id=cid),
        resolve_model=lambda model: model,
    ))
    result = asyncio.run(service.start(ResearchRequest(query="synthetic")))
    assert result.data.state.value == "partial"
    assert client.create_deep_research_plan.await_count == 1
    client.start_deep_research.assert_not_awaited()


def test_confirmation_timeout_never_reopens_plan_confirmation(tmp_path, monkeypatch):
    from gemini_web_core.infrastructure.operation_store import OperationStore

    monkeypatch.setenv("GEMINI_OPERATION_DB_PATH", str(tmp_path / "confirmation-timeout.sqlite"))
    client = _NativeContractClient()
    async def plan(query, chat=None, model=None):
        chat.cid = "c_confirm_timeout"
        return DeepResearchPlan(cid=chat.cid, confirm_prompt="Start research")
    async def blocked(plan, chat=None):
        raise asyncio.TimeoutError
    client.create_deep_research_plan = AsyncMock(side_effect=plan)
    client.start_deep_research = AsyncMock(side_effect=blocked)
    client.fetch_latest_chat_response = AsyncMock(return_value=None)
    service = ResearchService(ResearchServiceDependencies(
        client_provider=lambda: client, client_initializer=AsyncMock(), cleanup_due_remote_chats=AsyncMock(),
        schedule_chat_cleanup=lambda cid, **kw: CleanupObservation(state=CleanupState.PENDING, upstream_chat_id=cid),
        resolve_model=lambda model: model,
    ))
    handle = "op_" + "f" * 32
    result = asyncio.run(service.start(ResearchRequest(query="synthetic", operation_id=handle)))
    assert result.data.state.value == "timed_out"
    record = OperationStore().get(handle)
    assert record.phase != "plan_outcome_unverified"
    assert record.cleanup_protected
    assert client.start_deep_research.await_count == 1
    asyncio.run(service.start(ResearchRequest(query="ignored", operation_id=handle)))
    assert client.start_deep_research.await_count == 1


def test_unknown_plan_errors_with_observed_chat_remain_recoverable(tmp_path, monkeypatch):
    from gemini_webapi.exceptions import APIError
    from gemini_web_core.infrastructure.operation_store import OperationStore

    for index, error in enumerate((APIError("synthetic parse failure"), ConnectionError("synthetic disconnect"),
                                   RuntimeError("unknown upstream failure"),
                                   ConnectionError("x is not available for use. Account status: AVAILABLE"),
                                   GeminiError("Permission denied. Account status: UNAUTHENTICATED"))):
        monkeypatch.setenv("GEMINI_OPERATION_DB_PATH", str(tmp_path / f"unknown-{index}.sqlite"))
        client = _NativeContractClient()
        async def fail_after_chat(query, chat=None, model=None):
            chat.cid = "c_unknown_error"
            raise error
        client.create_deep_research_plan = AsyncMock(side_effect=fail_after_chat)
        client.start_deep_research = AsyncMock()
        client._batch_execute = AsyncMock(side_effect=RuntimeError("offline"))
        cleanup = AsyncMock()
        service = ResearchService(ResearchServiceDependencies(
            client_provider=lambda: client, client_initializer=AsyncMock(), cleanup_due_remote_chats=AsyncMock(),
            schedule_chat_cleanup=lambda cid, **kw: CleanupObservation(state=CleanupState.PENDING, upstream_chat_id=cid),
            resolve_model=lambda model: model, finalize_chat_cleanup=cleanup,
        ))
        handle = "op_" + str(index) * 32
        result = asyncio.run(service.start(ResearchRequest(query="synthetic", operation_id=handle)))
        record = OperationStore().get(handle)
        assert result.ok and result.data.state.value == "partial" and result.data.continuation_possible
        assert record.phase == "plan_outcome_unverified" and record.cleanup_protected
        assert record.upstream_chat_id == "c_unknown_error"
        cleanup.assert_not_awaited()
        client.start_deep_research.assert_not_awaited()
        retry = asyncio.run(service.start(ResearchRequest(query="ignored", operation_id=handle)))
        assert retry.data.operation_id == handle and client.create_deep_research_plan.await_count == 1
        client.start_deep_research.assert_not_awaited()

@pytest.mark.parametrize("chat_id", ["c_0123456789abcdef", None])
def test_native_browser_observation_timeout_after_send_preserves_original_handle(monkeypatch, tmp_path, chat_id):
    from src.infrastructure import native_research_browser
    from gemini_web_core.infrastructure.operation_store import OperationStore

    monkeypatch.setenv("GEMINI_WEB_RESEARCH_TRANSPORT", "native")
    monkeypatch.setenv("GEMINI_OPERATION_DB_PATH", str(tmp_path / "operations.sqlite"))
    browser_calls = []

    async def observe(query, model_label, cookies, *, account_matches, thinking_level, on_chat, claim_confirmation):
        assert account_matches()
        browser_calls.append(query)
        if chat_id:
            await on_chat(chat_id)
        return native_research_browser.NativeResearchObservation(
            chat_id=chat_id, submitted=True, error_code="TIMED_OUT",
        )

    monkeypatch.setattr(native_research_browser, "run_native_research_browser", observe)
    client = _NativeContractClient()
    service = ResearchService(ResearchServiceDependencies(
        client_provider=lambda: client, client_initializer=AsyncMock(), cleanup_due_remote_chats=AsyncMock(),
        schedule_chat_cleanup=lambda cid, **kwargs: CleanupObservation(state=CleanupState.PENDING, upstream_chat_id=cid),
        resolve_model=lambda model: model,
    ))
    result = asyncio.run(service.start(ResearchRequest(query="synthetic research")))
    assert result.ok and result.data.state.value == "partial"
    assert result.data.upstream_chat_id == chat_id
    record = OperationStore().get(result.data.operation_id)
    assert record.phase == "plan_outcome_unverified"
    assert record.upstream_chat_id == chat_id and record.cleanup_protected
    assert browser_calls == ["synthetic research"]
    assert client.calls == []


def test_native_research_browser_post_send_loop_times_out_cleanly(monkeypatch):
    from contextlib import asynccontextmanager
    from src.infrastructure import native_research_browser as nrb

    @asynccontextmanager
    async def fake_open_browser(_exe, *, stealth=True):
        yield SimpleNamespace()

    class StalledComposer:
        def __init__(self, *_args, **_kwargs):
            self.clicks = []

        def require_account(self):
            return None

        async def navigate(self, _cookies):
            return None

        async def select_deep_research_tool(self):
            return None

        async def configure_model_and_thinking(self):
            return "tok"

        async def wait(self, action, **_kwargs):
            return {"x": 10, "y": 10}

        async def click(self, point):
            self.clicks.append(point)

        async def call(self, _method, _params=None, **_kwargs):
            return {}

        async def url(self):
            return "https://gemini.google.com/app/0123456789abcdef"

        async def evaluate(self, action, **_kwargs):
            if action == "status":
                return {"plan_title": "Stalled Plan"}
            return None

    monkeypatch.setattr(nrb, "_chrome_executable", lambda: "/usr/bin/true")
    monkeypatch.setattr(nrb, "_open_browser", fake_open_browser)
    monkeypatch.setattr(nrb, "_ResearchComposer", StalledComposer)
    monkeypatch.setattr(nrb, "_POLL_INTERVAL", 0.01)

    obs = asyncio.run(
        nrb.run_native_research_browser(
            "Stalled query",
            "pro",
            {"__Secure-1PSID": "synthetic"},
            account_matches=lambda: True,
            post_send_timeout=0.05,
        )
    )
    assert obs.state == "unverified"
    assert obs.error_code == "TIMED_OUT"
    assert obs.submitted is True
    assert obs.confirmed is False
    assert obs.chat_id == "c_0123456789abcdef"
    assert obs.title == "Stalled Plan"

    monkeypatch.setenv("GEMINI_NATIVE_RESEARCH_POST_SEND_TIMEOUT_SECONDS", "42.5")
    assert nrb._resolve_post_send_timeout(None) == 42.5
    monkeypatch.setenv("GEMINI_NATIVE_RESEARCH_POST_SEND_TIMEOUT_SECONDS", "invalid")
    assert nrb._resolve_post_send_timeout(None) == 180.0


def test_native_research_browser_timeout_after_confirm_click_returns_unverified(monkeypatch):
    from contextlib import asynccontextmanager
    from src.infrastructure import native_research_browser as nrb

    @asynccontextmanager
    async def fake_open_browser(_exe, *, stealth=True):
        yield SimpleNamespace()

    class StalledAfterConfirmComposer:
        def __init__(self, *_args, **_kwargs):
            self.clicks = []
            self.status_calls = 0

        def require_account(self):
            return None

        async def navigate(self, _cookies):
            return None

        async def select_deep_research_tool(self):
            return None

        async def configure_model_and_thinking(self):
            return "tok"

        async def wait(self, _action, **_kwargs):
            return {"x": 10, "y": 10}

        async def click(self, point):
            self.clicks.append(point)

        async def call(self, _method, _params=None, **_kwargs):
            return {}

        async def url(self):
            return "https://gemini.google.com/app/0123456789abcdef"

        async def evaluate(self, action, **_kwargs):
            if action == "status":
                self.status_calls += 1
                if self.status_calls == 1:
                    return {
                        "plan_title": "Stalled Confirm Plan",
                        "confirm_button": {"x": 20, "y": 20},
                        "confirm_present": True,
                    }
                return {
                    "plan_title": "Stalled Confirm Plan",
                    "confirm_present": True,
                    "progress": False,
                }
            return None

    monkeypatch.setattr(nrb, "_chrome_executable", lambda: "/usr/bin/true")
    monkeypatch.setattr(nrb, "_open_browser", fake_open_browser)
    monkeypatch.setattr(nrb, "_ResearchComposer", StalledAfterConfirmComposer)
    monkeypatch.setattr(nrb, "_POLL_INTERVAL", 0.01)

    obs = asyncio.run(
        nrb.run_native_research_browser(
            "Confirm stalls query",
            "pro",
            {"__Secure-1PSID": "synthetic"},
            account_matches=lambda: True,
            post_send_timeout=0.05,
        )
    )
    assert obs.state == "unverified"
    assert obs.error_code == "TIMED_OUT"
    assert obs.submitted is True
    assert obs.confirmed is True
    assert obs.chat_id == "c_0123456789abcdef"
    assert obs.title == "Stalled Confirm Plan"


def test_native_research_browser_late_confirm_gets_bounded_verification_window(monkeypatch):
    from contextlib import asynccontextmanager
    from src.infrastructure import native_research_browser as nrb

    @asynccontextmanager
    async def fake_open_browser(_exe, *, stealth=True):
        yield SimpleNamespace()

    class LateConfirmComposer:
        def __init__(self, *_args, **_kwargs):
            self.started_at = asyncio.get_running_loop().time()
            self.confirmed = False

        def require_account(self):
            return None

        async def navigate(self, _cookies):
            return None

        async def select_deep_research_tool(self):
            return None

        async def configure_model_and_thinking(self):
            return "tok"

        async def wait(self, _action, **_kwargs):
            return {"x": 10, "y": 10}

        async def click(self, point):
            if point == {"x": 30, "y": 30}:
                self.confirmed = True

        async def call(self, _method, _params=None, **_kwargs):
            return {}

        async def url(self):
            return "https://gemini.google.com/app/0123456789abcdef"

        async def evaluate(self, action, **_kwargs):
            if action != "status":
                return None
            elapsed = asyncio.get_running_loop().time() - self.started_at
            if not self.confirmed:
                if elapsed >= 0.04:
                    return {
                        "plan_title": "Late Plan",
                        "confirm_button": {"x": 30, "y": 30},
                        "confirm_present": True,
                    }
                return {"plan_title": "Late Plan", "confirm_present": False}
            return {"plan_title": "Late Plan", "confirm_present": False, "progress": True}

    monkeypatch.setattr(nrb, "_chrome_executable", lambda: "/usr/bin/true")
    monkeypatch.setattr(nrb, "_open_browser", fake_open_browser)
    monkeypatch.setattr(nrb, "_ResearchComposer", LateConfirmComposer)
    monkeypatch.setattr(nrb, "_POLL_INTERVAL", 0.005)
    monkeypatch.setattr(nrb, "_CONFIRM_PROGRESS_SETTLE_SECONDS", 0.03)

    obs = asyncio.run(
        nrb.run_native_research_browser(
            "Late confirm query",
            "pro",
            {"__Secure-1PSID": "synthetic"},
            account_matches=lambda: True,
            post_send_timeout=0.06,
        )
    )
    assert obs.state == "started"
    assert obs.submitted is True
    assert obs.confirmed is True
    assert obs.error_code is None
    assert obs.chat_id == "c_0123456789abcdef"
    assert obs.title == "Late Plan"


def test_native_research_browser_js_matches_updated_gemini_web_composer_controls():
    import json
    import shutil
    import subprocess
    from pathlib import Path

    node = shutil.which("node")
    if not node:
        pytest.skip("Node is required for native_research_browser.js contract")
    script = Path(__file__).parents[1] / "src/data/native_research_browser.js"
    program = r"""
const fs = require('fs');
const fn = eval('(' + fs.readFileSync(process.argv[1], 'utf8') + ')');

globalThis.NodeFilter = {
    SHOW_ELEMENT: 1,
    SHOW_TEXT: 4,
    FILTER_ACCEPT: 1,
    FILTER_REJECT: 2,
    FILTER_SKIP: 3,
};
globalThis.HTMLTextAreaElement = class HTMLTextAreaElement {};

function mkEl({
    tag = 'BUTTON',
    attrs = {},
    innerText = '',
    textNodes = null,
    rect = {left: 100, top: 200, width: 80, height: 32},
    classes = [],
}) {
    const el = {
        nodeType: 1,
        tagName: tag,
        innerText,
        classList: {contains: c => classes.includes(c)},
        getAttribute: k => (k in attrs ? attrs[k] : null),
        closest: () => null,
        matches: sel => sel.split(',').some(s => {
            s = s.trim();
            if (s === '[aria-hidden="true"]') return attrs['aria-hidden'] === 'true';
            if (s === ':disabled' || s === '[aria-disabled="true"]') return attrs['aria-disabled'] === 'true';
            return false;
        }),
        getClientRects: () => [rect],
        getBoundingClientRect: () => rect,
        scrollIntoView: () => {},
        contains: node => node === el,
        querySelectorAll: () => [],
        _textNodes: textNodes,
    };
    return el;
}

const toolsBtn = mkEl({attrs: {'aria-label': '打开输入菜单，以选择工具和上传内容类型'}, innerText: 'plus', rect: {left: 100, top: 100, width: 80, height: 32}});
const moreItem = mkEl({
    tag: 'DIV',
    attrs: {role: 'menuitem'},
    innerText: 'more_horiz 更多工具 keyboard_arrow_right',
    rect: {left: 100, top: 160, width: 80, height: 32},
    textNodes: [
        {text: 'more_horiz', hidden: true},
        {text: '更多工具', hidden: false},
        {text: 'keyboard_arrow_right', hidden: true},
    ],
});
const drItem = mkEl({
    tag: 'DIV',
    attrs: {role: 'menuitemcheckbox'},
    innerText: 'deep_research Deep Research',
    rect: {left: 100, top: 220, width: 80, height: 32},
    textNodes: [
        {text: 'deep_research', hidden: true},
        {text: 'Deep Research', hidden: false},
    ],
});
const drChip = mkEl({attrs: {'aria-label': '取消选择 Deep Research'}, innerText: 'deep_research Deep Research', rect: {left: 100, top: 280, width: 80, height: 32}});
const modeBtn = mkEl({
    attrs: {'aria-label': '已选模型：氦', 'data-test-id': 'bard-mode-menu-button', 'aria-expanded': 'true'},
    innerText: '氦 keyboard_arrow_down',
    rect: {left: 100, top: 340, width: 80, height: 32},
    textNodes: [
        {text: '氦', hidden: false},
        {text: 'keyboard_arrow_down', hidden: true},
    ],
});
const heliumRadio = mkEl({
    tag: 'DIV',
    attrs: {role: 'menuitemradio', 'aria-checked': 'true', 'data-test-id': 'bard-mode-option-56fdd199312815e2'},
    innerText: 'check_small 日常帮助 氦',
    rect: {left: 100, top: 400, width: 80, height: 32},
    textNodes: [
        {text: 'check_small', hidden: true},
        {text: '日常帮助 氦', hidden: false},
    ],
});
const thinkingItem = mkEl({
    tag: 'DIV',
    attrs: {role: 'menuitem'},
    innerText: '思考等级 低 keyboard_arrow_right',
    rect: {left: 100, top: 460, width: 80, height: 32},
    textNodes: [
        {text: '思考等级 低', hidden: false},
        {text: 'keyboard_arrow_right', hidden: true},
    ],
});
const editor = mkEl({
    tag: 'DIV',
    attrs: {role: 'textbox', 'aria-label': '你想研究什么？', 'data-test-id': 'prompt-input'},
    innerText: '',
    rect: {left: 100, top: 520, width: 80, height: 32},
});

const allButtons = [toolsBtn, moreItem, drItem, drChip, modeBtn, thinkingItem];
globalThis.location = {origin: 'https://gemini.google.com', pathname: '/app'};
globalThis.getComputedStyle = () => ({display: 'block', visibility: 'visible', opacity: '1'});
globalThis.window = {};
globalThis.window.top = globalThis.window;
globalThis.document = {
    activeElement: editor,
    elementFromPoint: (x, y) => {
        for (const el of [...allButtons, heliumRadio, editor]) {
            const r = el.getBoundingClientRect();
            if (x === r.left + r.width / 2 && y === r.top + r.height / 2) return el;
        }
        return null;
    },
    createTreeWalker: (el) => {
        const nodes = (el._textNodes || [{text: el.innerText, hidden: false}]).map(entry => ({
            nodeType: 3,
            nodeValue: entry.text,
            parentElement: {closest: () => (entry.hidden ? {} : null)},
        }));
        let i = 0;
        return {
            nextNode: () => {
                while (i < nodes.length) {
                    const n = nodes[i++];
                    if (!n.parentElement.closest('[aria-hidden="true"]')) return n;
                }
                return null;
            },
        };
    },
    querySelectorAll: sel => {
        if (sel.includes('menuitemradio')) return [heliumRadio];
        if (sel.includes('textbox')) return [editor];
        if (sel.includes('dialog')) return [];
        if (sel.includes('menuitem')) return allButtons;
        if (sel.includes('button')) return [toolsBtn, drChip, modeBtn];
        return [];
    },
    querySelector: () => null,
};

(async () => {
    const out = {
        tools: await fn({action: 'tools', model: '4 Helium', thinking_level: 'low'}),
        more: await fn({action: 'more', model: '4 Helium', thinking_level: 'low'}),
        research_tool: await fn({action: 'research_tool', model: '4 Helium', thinking_level: 'low'}),
        tool_selected: await fn({action: 'tool_selected', model: '4 Helium', thinking_level: 'low'}),
        mode: await fn({action: 'mode', model: '4 Helium', thinking_level: 'low'}),
        model_menu_open: await fn({action: 'model_menu_open', model: '4 Helium', thinking_level: 'low'}),
        model_checked: await fn({action: 'model_checked', model: '4 Helium', thinking_level: 'low'}),
        thinking_menu: await fn({action: 'thinking_menu', model: '4 Helium', thinking_level: 'low'}),
        editor: await fn({action: 'editor', model: '4 Helium', thinking_level: 'low'}),
    };
    console.log(JSON.stringify(out));
})();
"""
    completed = subprocess.run([node, "-e", program, str(script)], check=True, capture_output=True, text=True, timeout=5)
    parsed = json.loads(completed.stdout)
    assert parsed["tools"] == {"x": 140, "y": 116}
    assert parsed["more"] == {"x": 140, "y": 176}
    assert parsed["research_tool"] == {"x": 140, "y": 236}
    assert parsed["tool_selected"] is True
    assert parsed["mode"] == {"x": 140, "y": 356}
    assert parsed["model_menu_open"] == {"x": 140, "y": 416}
    assert parsed["model_checked"] == "已选模型：氦"
    assert parsed["thinking_menu"] == {"x": 140, "y": 476}
    assert parsed["editor"] == {"x": 140, "y": 536}


def test_operation_read_surfaces_timed_out_without_chat_instead_of_partial(monkeypatch, tmp_path):
    from gemini_web_core.infrastructure.operation_store import OperationStore
    from src.services.operations import OperationService

    monkeypatch.setenv("GEMINI_OPERATION_DB_PATH", str(tmp_path / "operations.sqlite"))
    store = OperationStore()
    handle = "op_" + "a" * 32
    store.create_or_get(handle, "gemini_research")
    store.update(
        handle,
        state="timed_out",
        phase="plan_outcome_unverified",
        verification_status="completion_not_observed",
    )
    service = OperationService(store, lambda: _NativeContractClient(), AsyncMock())
    status = asyncio.run(service.get_status(handle))
    assert not status.ok
    assert status.error is not None and status.error.code.value == "TIMED_OUT"
    assert status.data is not None and status.data.state.value == "timed_out"
    assert status.meta.operation_state is not None and status.meta.operation_state.value == "timed_out"
    result = asyncio.run(service.get_result(handle, wait_seconds=1))
    assert not result.ok
    assert result.error is not None and result.error.code.value == "TIMED_OUT"
    assert result.data is not None and result.data.state.value == "timed_out"


def test_native_research_browser_waits_for_confirm_during_plan_stop_button(monkeypatch):
    from contextlib import asynccontextmanager
    from src.infrastructure import native_research_browser as nrb

    @asynccontextmanager
    async def fake_open_browser(_exe, *, stealth=True):
        yield SimpleNamespace()

    class PlanThenConfirmComposer:
        def __init__(self, *_args, **_kwargs):
            self.status_calls = 0
            self.confirm_clicked = False

        def require_account(self):
            return None

        async def navigate(self, _cookies):
            return None

        async def select_deep_research_tool(self):
            return None

        async def configure_model_and_thinking(self):
            return "tok"

        async def wait(self, _action, **_kwargs):
            return {"x": 10, "y": 10}

        async def click(self, point):
            if point == {"x": 40, "y": 40}:
                self.confirm_clicked = True

        async def call(self, _method, _params=None, **_kwargs):
            return {}

        async def url(self):
            return "https://gemini.google.com/app/0123456789abcdef"

        async def evaluate(self, action, **_kwargs):
            if action != "status":
                return None
            self.status_calls += 1
            # Plan is still streaming: generic stop-button sets progress=True,
            # but research_progress is False and confirm_button has not appeared yet.
            if self.status_calls <= 3:
                return {"confirm_present": False, "progress": True, "research_progress": False}
            if not self.confirm_clicked:
                return {
                    "plan_title": "SQLite WAL Plan",
                    "confirm_button": {"x": 40, "y": 40},
                    "confirm_present": True,
                    "progress": False,
                    "research_progress": False,
                }
            return {
                "plan_title": "SQLite WAL Plan",
                "confirm_present": False,
                "progress": True,
                "research_progress": False,
            }

    monkeypatch.setattr(nrb, "_chrome_executable", lambda: "/usr/bin/true")
    monkeypatch.setattr(nrb, "_open_browser", fake_open_browser)
    monkeypatch.setattr(nrb, "_ResearchComposer", PlanThenConfirmComposer)
    monkeypatch.setattr(nrb, "_POLL_INTERVAL", 0.005)
    monkeypatch.setattr(nrb, "_CONFIRM_PROGRESS_SETTLE_SECONDS", 0.02)

    claimed = []
    obs = asyncio.run(
        nrb.run_native_research_browser(
            "Compare SQLite WAL",
            "4 Helium",
            {"__Secure-1PSID": "synthetic"},
            account_matches=lambda: True,
            claim_confirmation=lambda cid: claimed.append(cid) or True,
            post_send_timeout=1.0,
        )
    )
    assert claimed == ["c_0123456789abcdef"]
    assert obs.state == "started"
    assert obs.submitted is True
    assert obs.confirmed is True
    assert obs.chat_id == "c_0123456789abcdef"
    assert obs.title == "SQLite WAL Plan"
