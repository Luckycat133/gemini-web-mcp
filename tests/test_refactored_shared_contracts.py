"""Direct unit tests for shared validation, lifecycle, probe, and parser primitives."""

from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

from src.domain import (
    Artifact,
    ArtifactKind,
    ArtifactState,
    ArtifactVerification,
    ArtifactVerificationStatus,
    CleanupObservation,
    CleanupState,
    DomainResult,
    OperationState,
)
from src.domain.operations import OperationReadData
from src.infrastructure.preference_parsers import parse_preference_list, parse_preference_update
from src.infrastructure.remy_schedule_parsers import parse_remy_schedule_list, parse_remy_schedule_reply
from src.infrastructure.rpc_parsers import (
    _jspb_timestamp_pair,
    _select_exact_turn_candidate,
    scheduled_entry_from_body,
)
from src.services.account import (
    fetch_library_capability_entries,
    fetch_public_link_entries,
    fetch_tool_mode_entries,
    fetch_usage_probe_entries,
    probe_single_web_feature,
)
from src.services.media_generation import (
    MediaGenerationProgress,
    persist_interrupted_media_cleanup,
    settle_media_response_cleanup,
    video_empty_suggested_action,
)
from src.services.media_inputs import validate_media_generation_options
from src.services.prompt_store import PromptStore
from src.tools.operations import read_and_present_operation_result


def test_jspb_timestamp_pair_handles_valid_and_invalid_shapes() -> None:
    ts, formatted = _jspb_timestamp_pair([1700000000, 500_000_000])
    assert ts == 1700000000.5
    assert formatted
    assert _jspb_timestamp_pair([True, 0]) == (None, "")
    assert _jspb_timestamp_pair(None) == (None, "")


def test_scheduled_entry_from_body_unwraps_nested_and_flat_rows() -> None:
    assert scheduled_entry_from_body([["task_1", []]]) == ["task_1", []]
    assert scheduled_entry_from_body(["task_2", []]) == ["task_2", []]
    assert scheduled_entry_from_body([123]) is None
    assert scheduled_entry_from_body([]) is None


def test_select_exact_turn_candidate_enforces_uniqueness_and_chat_guard() -> None:
    candidate = ["rc_1", ["hello"], None, None, None, None, None, None, [2]]
    turn = [["c_1", "r_1"], None, None, [[candidate]]]
    selected = _select_exact_turn_candidate(
        [[turn]],
        rid="r_1",
        rcid="rc_1",
        strict_turn_chat_id="c_1",
    )
    assert isinstance(selected, tuple)
    assert selected[1] == candidate

    wrong_chat = _select_exact_turn_candidate(
        [[turn]],
        rid="r_1",
        rcid="rc_1",
        strict_turn_chat_id="c_other",
    )
    assert not isinstance(wrong_chat, tuple)
    assert wrong_chat.status == "changed_shape"


def test_extracted_remy_and_preference_parsers_preserve_empty_and_shape_guards() -> None:
    assert parse_remy_schedule_reply([]).status == "empty"
    assert parse_remy_schedule_list("bad").status == "changed_shape"
    assert parse_preference_list([[]]).status == "empty"
    assert parse_preference_update([None]).status == "empty"


def test_validate_media_generation_options_classifies_rejection_kinds() -> None:
    assert validate_media_generation_options(
        prompt="cat",
        media_type="image",
        background=False,
        operation_id="op_" + "a" * 32,
    ) == ("operation_id", "operation_id requires background=true.")
    assert validate_media_generation_options(prompt="   ", media_type="image") == (
        "blank_field",
        "prompt must not be blank.",
    )
    assert validate_media_generation_options(
        prompt="edit",
        media_type="image",
        image_path="   ",
        require_image_path=True,
        check_workflow_options=False,
    ) == ("blank_field", "image_path must not be blank.")
    assert validate_media_generation_options(
        prompt="cat",
        media_type="image",
        filename="../bad.png",
    ) == ("filename", "filename must be a single non-empty file name.")
    opt_err = validate_media_generation_options(
        prompt="song",
        media_type="image",
        music_duration="short",
    )
    assert opt_err is not None and opt_err[0] == "media_option"
    assert validate_media_generation_options(prompt="cat", media_type="image") is None


def test_media_cleanup_settlement_and_interrupted_persistence_helpers() -> None:
    assert "Review the cleanup status" in (
        video_empty_suggested_action("video", ArtifactState.EMPTY, "c_123") or ""
    )
    assert video_empty_suggested_action("image", ArtifactState.EMPTY, "c_123") is None

    progress = MediaGenerationProgress(
        last_chat_id="c_123",
        registration_failures={
            "c_123": CleanupObservation(state=CleanupState.FAILED, upstream_chat_id="c_123", source="init"),
        },
    )
    finalize_mock = AsyncMock(
        return_value=CleanupObservation(state=CleanupState.RETAINED, upstream_chat_id="c_123", source="settled")
    )
    settled = asyncio.run(
        settle_media_response_cleanup(
            SimpleNamespace(metadata=["c_123"]),
            state=ArtifactState.QUEUED,
            has_save_failures=False,
            retain_chat=False,
            delete_after_seconds=60,
            source="skill_create:video",
            result=DomainResult.success({"ok": True}),
            progress=progress,
            finalize_fn=finalize_mock,
        )
    )
    finalize_mock.assert_awaited_once()
    assert finalize_mock.await_args.kwargs["retain_chat"] is True
    assert finalize_mock.await_args.kwargs["source"] == "skill_create:video:deferred"
    assert not settled.warnings

    scheduled_calls: list[dict] = []
    persist_interrupted_media_cleanup(
        SimpleNamespace(metadata=["c_123"]),
        retain_chat=False,
        delete_after_seconds=30,
        source="skill_edit",
        schedule_fn=lambda _resp, **kw: scheduled_calls.append(kw),
        is_queued_fn=lambda _resp: True,
        logger=SimpleNamespace(warning=lambda *_a: None, exception=lambda *_a: None),
        warning_message="warn",
    )
    assert scheduled_calls == [{"retain_chat": True, "delete_after_seconds": 30, "source": "skill_edit:interrupted:deferred"}]


def test_account_probe_readers_unwrap_observed_rpc_bodies() -> None:
    probe_def = {"surface": "test", "name": "p", "rpcid": "RPC1", "payload": "[]", "source_path": "/app"}
    client = SimpleNamespace(
        _batch_execute=AsyncMock(return_value=SimpleNamespace(status_code=200, text="raw"))
    )

    async def run() -> None:
        feat = await probe_single_web_feature(
            client, probe_def, summarize_fn=lambda _t, _r: {"parsed": True, "reject_code": None}
        )
        assert feat["ok"] is True
        _, links = await fetch_public_link_entries(
            client,
            limit=1,
            get_probe_fn=lambda _s, _n: probe_def,
            execute_rpc_fn=AsyncMock(return_value=SimpleNamespace(text="raw")),
            extract_bodies_fn=lambda _t, _r: [[["id1", "Title 1", False, None, "https://example.com"], ["id2"]]],
        )
        assert len(links) == 1 and links[0]["id"] == "id1"
        _, usage = await fetch_usage_probe_entries(
            client,
            "usage_quota",
            get_probe_fn=lambda _s, _n: probe_def,
            execute_rpc_fn=AsyncMock(return_value=SimpleNamespace(text="raw")),
            extract_bodies_fn=lambda _t, _r: [[[["pro", 1, 2, [1700000000, 0], 100, 80]]]],
        )
        assert usage[0]["remaining_value"] == 80
        _, lib = await fetch_library_capability_entries(
            client,
            get_probe_fn=lambda _s, _n: probe_def,
            execute_rpc_fn=AsyncMock(return_value=SimpleNamespace(text="raw")),
            extract_bodies_fn=lambda _t, _r: [[[[["a1"], "Cap", "Desc", "Details"]]]],
        )
        assert lib[0]["name"] == "Cap"
        _, leading, modes = await fetch_tool_mode_entries(
            client,
            get_probe_fn=lambda _s, _n: probe_def,
            execute_rpc_fn=AsyncMock(return_value=SimpleNamespace(text="raw")),
            extract_bodies_fn=lambda _t, _r: [[True, [[1, True, 10, 2, None, "ready"]]]],
        )
        assert leading is True and modes[0]["mode_id"] == 1

    asyncio.run(run())


def test_prompt_store_and_operation_result_helper(tmp_path: Path, monkeypatch) -> None:
    store_file = tmp_path / "prompts.json"
    store = PromptStore(store_file)
    pid = store.create("Code Review", "Check invariants", "dev")
    assert pid == "code_review"
    assert store.get_by_name("CODE REVIEW") is not None
    assert len(store.list_all()) == 1
    assert store.delete("code review") is True
    assert store.list_all() == []

    report_path = tmp_path / "report.md"
    report_path.write_text("Verified report body", encoding="utf-8")
    artifact = Artifact(
        "art_1",
        ArtifactKind.REPORT,
        ArtifactState.LOCAL,
        local_path=str(report_path),
        verification=ArtifactVerification(ArtifactVerificationStatus.VERIFIED),
    )

    class FakeSvc:
        def __init__(self, *_args):
            pass

        async def get_result(self, operation_id: str):
            return DomainResult.success(
                OperationReadData(
                    operation_id,
                    "gemini_research",
                    OperationState.COMPLETED,
                    False,
                    True,
                    "research_artifact_verified",
                    report="Verified report body",
                    artifacts=(artifact,),
                )
            )

    monkeypatch.setattr("src.tools.operations.OperationService", FakeSvc)
    content = asyncio.run(
        read_and_present_operation_result("op_" + "b" * 32, status_only=False, include_text=False, omitted_label="report")
    )
    assert "Full report in verified local artifact." in content[0].text
