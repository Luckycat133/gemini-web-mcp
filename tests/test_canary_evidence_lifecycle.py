"""Synthetic-only regression for capability, account and report evidence."""
from __future__ import annotations

import argparse
import asyncio
from dataclasses import replace
import json
import os
from pathlib import Path
from types import SimpleNamespace

import pytest

from gemini_web_core.infrastructure.rpc_contracts import WEB_FEATURE_PROBE_CONTRACTS, get_contract
from gemini_web_core.infrastructure.rpc_parsers import RPCParseResult
from scripts import run_live_canary as runner
from src.services import compatibility as service

MATRIX = runner.load_dependency_matrix(runner.DEFAULT_MATRIX)
CONTRACT = get_contract("library.index")


def wire(*bodies, rpc_id=CONTRACT.rpc_id, rejection=None):
    return json.dumps([
        ["wrb.fr", rpc_id, json.dumps(body), None, None, rejection, "generic"]
        for body in bodies
    ])


def response(text=None, *, status=200):
    return SimpleNamespace(status_code=status, text=wire([["synthetic-row"]]) if text is None else text)


def fake_transport():
    return SimpleNamespace(cookies={"__Secure-1PSID": os.environ.get("GEMINI_PSID")})


def report(**kwargs):
    return service.build_canary_report(matrix=MATRIX, repository_commit="a" * 40, trigger="test", **kwargs)


@pytest.mark.parametrize("bodies", [( [], []), ([["synthetic-row"]], []), ([], {"shape": "private"})])
def test_duplicate_matching_rpc_bodies_are_not_compatible(bodies):
    result = service.assess_probe_response(CONTRACT, response(wire(*bodies)))
    assert result.outcome == "envelope_drift"
    assert result.body_count == 2


@pytest.mark.parametrize("status", [True, 99, 600, "200", 200.0])
def test_invalid_http_status_is_not_serialized(status):
    result = service.assess_probe_response(CONTRACT, response(status=status))
    assert result.outcome == "transport_failed"
    assert result.status_code is None


def test_boolean_rpc_rejection_is_malformed_not_capability_gating():
    result = service.assess_probe_response(CONTRACT, response(wire([], rejection=[True])))
    assert result.outcome == "envelope_drift"
    assert result.reject_code is None


@pytest.mark.parametrize("status", ["changed_shape", "rejected", "invented"])
def test_parser_must_explicitly_accept_the_body(monkeypatch, status):
    monkeypatch.setattr(service, "parse_contract_body", lambda *_: RPCParseResult(status))
    result = service.assess_probe_response(CONTRACT, response())
    assert result.outcome == "parser_drift"
    assert result.parser_stage == "parser"


def test_parser_exception_remains_parser_drift_not_transport_failure(monkeypatch):
    def fail(*_):
        raise TypeError("synthetic-private-body")
    monkeypatch.setattr(service, "parse_contract_body", fail)
    result = service.assess_probe_response(CONTRACT, response())
    assert result.outcome == "parser_drift"
    assert result.parser_stage == "parser"
    assert "synthetic-private-body" not in json.dumps(result.to_dict())


def test_envelope_exception_remains_envelope_drift(monkeypatch):
    def fail(*_):
        raise TypeError("synthetic-private-envelope")
    monkeypatch.setattr(service, "parse_rpc_envelope", fail)
    result = service.assess_probe_response(CONTRACT, response())
    assert result.outcome == "envelope_drift"


def test_response_body_budget_is_checked_before_parsing(monkeypatch):
    called = False
    def parse(*_):
        nonlocal called
        called = True
        raise AssertionError("over-budget response reached parser")
    monkeypatch.setattr(service, "parse_rpc_envelope", parse)
    result = service.assess_probe_response(CONTRACT, response("x" * (8 * 1024 * 1024 + 1)))
    assert result.outcome == "envelope_drift"
    assert not called


def test_unknown_exception_class_name_does_not_publish_account_marker():
    error = type("SyntheticCookiePrivateToken", (Exception,), {})("synthetic-private-message")
    result = service.failed_probe(CONTRACT, error)
    assert result.error_type == "Exception"
    assert "SyntheticCookiePrivateToken" not in json.dumps(result.to_dict())


def test_unrecognized_build_label_is_not_a_safe_web_diagnostic():
    result = report(client=SimpleNamespace(language="en-US", build_label="synthetic-private-session"))
    assert result["web"]["build_label"] is None


def test_locale_beyond_schema_bound_is_omitted():
    result = report(client=SimpleNamespace(language="en-" + "-".join(["abcdefgh"] * 7), build_label=None))
    assert result["web"]["locale"] is None


def test_empty_evidence_cannot_be_healthy():
    result = report()
    assert result["status"] != "healthy"
    assert result["terminal_state"] == "failed"


def test_explicit_healthy_cannot_override_drift():
    failed = service.assess_probe_response(CONTRACT, response("not JSON"))
    with pytest.raises(ValueError):
        report(results=(failed,), status="healthy")


def test_duplicate_capability_results_do_not_make_coverage():
    item = service.assess_probe_response(CONTRACT, response())
    with pytest.raises(ValueError):
        report(results=(item, item))


def test_result_metadata_must_match_actual_read_only_registry():
    item = service.assess_probe_response(CONTRACT, response())
    with pytest.raises(ValueError):
        report(results=(replace(item, source_path="/synthetic-private-account"),))


def test_dependency_metadata_interpolation_is_bounded(monkeypatch):
    monkeypatch.setattr(service, "version", lambda _: "1.0\nprivate-token")
    result = report()
    assert "private-token" not in json.dumps(result)
    assert all(value["installed"] == "unknown" for name, value in result["dependencies"].items() if name != "python")


def test_summary_does_not_interpolate_unvalidated_values():
    rendered = service.render_report_summary({
        "status": "synthetic-private-status", "repository_commit": "synthetic-private-commit",
        "web": {"build_label": "synthetic-private-build", "locale": "synthetic-private-locale"},
        "summary": {"available": "synthetic-private-summary"},
    })
    assert "synthetic-private" not in rendered


@pytest.mark.parametrize("contracts", [
    (replace(CONTRACT, mode="mutation"),),
    (replace(CONTRACT, rpc_id="otherRpc"),),
    (CONTRACT, CONTRACT),
    (get_contract("history.rename"),),
    (),
])
def test_untrusted_or_duplicate_probe_registries_fail_before_dispatch(monkeypatch, contracts):
    calls = []
    async def dispatch(*args, **kwargs):
        calls.append(args)
        return response()
    monkeypatch.setattr(service, "execute_contract", dispatch)
    with pytest.raises(ValueError):
        asyncio.run(service.probe_live_capabilities(object(), contracts=contracts))
    assert not calls


@pytest.mark.parametrize("timeout", [True, float("nan"), float("inf"), 0.0, -1.0, 121.0])
def test_invalid_probe_timeout_has_no_dispatch(monkeypatch, timeout):
    calls = []
    async def dispatch(*args, **kwargs):
        calls.append(args)
        return response()
    monkeypatch.setattr(service, "execute_contract", dispatch)
    with pytest.raises(ValueError):
        asyncio.run(service.probe_live_capabilities(object(), contracts=(CONTRACT,), timeout_seconds=timeout))
    assert not calls


def test_account_switch_discards_probe_set_and_stops_other_calls(monkeypatch):
    monkeypatch.setenv("GEMINI_PSID", "synthetic-account-a")
    calls = []
    async def dispatch(client, key, **kwargs):
        calls.append(key)
        monkeypatch.setenv("GEMINI_PSID", "synthetic-account-b")
        return response()
    monkeypatch.setattr(service, "execute_contract", dispatch)
    with pytest.raises(PermissionError):
        asyncio.run(service.probe_live_capabilities(
            fake_transport(), contracts=(CONTRACT, get_contract("library.assets"))))
    assert calls == [CONTRACT.key]


def test_cancellation_suppressed_at_deadline_cannot_report_available(monkeypatch):
    async def dispatch(*args, **kwargs):
        try:
            await asyncio.sleep(1)
        except asyncio.CancelledError:
            return response()
    monkeypatch.setattr(service, "execute_contract", dispatch)
    result = asyncio.run(service.probe_live_capabilities(
        fake_transport(), contracts=(CONTRACT,), timeout_seconds=0.01))[0]
    assert result.outcome == "transport_failed"
    assert result.error_code == "TRANSPORT_TIMEOUT"


def synthetic_runner(monkeypatch):
    """Patch all old and prospective acquisition points; no real client is possible."""
    from gemini_web_core import client_wrapper, client_manager
    monkeypatch.setenv("GEMINI_PSID", "synthetic-canary-a")
    old_client = SimpleNamespace(language="en-US", build_label="boq_assistant-bard-web-server_20260803.01_p0")
    initialized = SimpleNamespace(language="zh-CN", build_label="boq_assistant-bard-web-server_20260803.02_p0",
                                  cookies={"__Secure-1PSID": "synthetic-canary-a"})
    monkeypatch.setattr(runner, "find_spec", lambda _: None)
    calls = []
    def get_client():
        calls.append("get")
        return old_client
    async def initialize():
        calls.append("initialize")
        return initialized
    async def legacy_reset():
        calls.append("global_session_reset")
    class Manager:
        def get_client(self):
            return get_client()
        async def initialize(self):
            return await initialize()
        async def reset_async(self):
            calls.append("retire_transport")
    async def probes(client, **kwargs):
        calls.append(("probe", client))
        return [service.assess_probe_response(CONTRACT, response())]
    monkeypatch.setattr(client_wrapper, "get_gemini_client", get_client)
    monkeypatch.setattr(client_wrapper, "initialize_client", initialize)
    monkeypatch.setattr(client_wrapper, "reset_client_async", legacy_reset)
    monkeypatch.setattr(client_manager, "ClientManager", Manager)
    monkeypatch.setattr(client_manager, "get_extra_cookies", lambda: {"__Secure-1PSID": "synthetic-canary-a"})
    monkeypatch.setattr(runner, "probe_live_capabilities", probes)
    args = argparse.Namespace(allow_live_account=True, repository_commit="a" * 40,
                              matrix=runner.DEFAULT_MATRIX, probe_timeout_seconds=1.0)
    env = {"GEMINI_LIVE_CANARY_ENABLED": "true", "GEMINI_LIVE_CANARY_DEDICATED_ACCOUNT": "true",
           "GEMINI_PSID": "synthetic-canary-a", "GITHUB_EVENT_NAME": "test"}
    return args, env, calls, initialized


def test_missing_dedicated_credential_never_falls_back_to_current_or_browser(monkeypatch):
    args, env, calls, _ = synthetic_runner(monkeypatch)
    env.pop("GEMINI_PSID")
    result = asyncio.run(runner.execute_canary(args, environment=env))
    assert result["status"] == "not_run"
    assert not calls


def test_environment_credential_cannot_differ_from_effective_account(monkeypatch):
    args, env, calls, _ = synthetic_runner(monkeypatch)
    env["GEMINI_PSID"] = "synthetic-canary-b"
    result = asyncio.run(runner.execute_canary(args, environment=env))
    assert result["status"] != "healthy"
    assert not calls


def test_uses_initialized_transport_and_never_resets_global_sessions(monkeypatch):
    args, env, calls, initialized = synthetic_runner(monkeypatch)
    result = asyncio.run(runner.execute_canary(args, environment=env))
    assert ("probe", initialized) in calls
    assert "retire_transport" in calls
    assert "global_session_reset" not in calls
    assert result["status"] != "healthy"  # partial set of 1/21 does not close drift issue


def test_matrix_cannot_inject_markdown_or_credential_strings(tmp_path):
    payload = json.loads(runner.DEFAULT_MATRIX.read_text())
    payload["dependencies"]["gemini-web-core"]["requirement"] = "private-token | [private](https://invalid.test)"
    path = tmp_path / "matrix.json"
    path.write_text(json.dumps(payload))
    with pytest.raises(ValueError):
        runner.load_dependency_matrix(path)


def full_results():
    from tests.test_rpc_contracts import PARSER_FIXTURES
    return tuple(
        service.assess_probe_response(contract, response(
            wire(PARSER_FIXTURES[contract.parser]["cases"]["success"]["body"], rpc_id=contract.rpc_id)
        ))
        for contract in WEB_FEATURE_PROBE_CONTRACTS
    )


def test_complete_canary_uses_actual_core_fixtures_and_only_owns_its_transport(monkeypatch, tmp_path):
    from tests.test_rpc_contracts import PARSER_FIXTURES
    args, env, calls, initialized = synthetic_runner(monkeypatch)
    original_cache = tmp_path / "existing-foreign-cache"
    original_cache.mkdir()
    marker = original_cache / "unowned"
    marker.write_text("synthetic marker")
    monkeypatch.setenv("GEMINI_COOKIE_PATH", str(original_cache))
    monkeypatch.setenv("GEMINI_SHARED_COOKIE_CACHE_DIR", str(original_cache))
    monkeypatch.setenv("GEMINI_AUTO_REFRESH", "true")
    monkeypatch.setenv("GEMINI_BROWSER_AUTO_LOAD", "true")
    order = iter(WEB_FEATURE_PROBE_CONTRACTS)
    cache_paths = set()

    async def batch(rpcs, **options):
        contract = next(order)
        assert rpcs[0].rpcid == contract.rpc_id
        assert options["current_retry"] == 0
        assert os.environ["GEMINI_AUTO_REFRESH"] == os.environ["GEMINI_BROWSER_AUTO_LOAD"] == "false"
        cache = Path(os.environ["GEMINI_COOKIE_PATH"])
        cache_paths.add(cache)
        assert cache != original_cache and cache.is_dir()
        assert os.environ["GEMINI_SHARED_COOKIE_CACHE_DIR"] == str(cache)
        calls.append(contract.key)
        fixture = PARSER_FIXTURES[contract.parser]["cases"]["success"]
        return response(wire(fixture["body"], rpc_id=contract.rpc_id))

    initialized._batch_execute = batch
    monkeypatch.setattr(runner, "probe_live_capabilities", service.probe_live_capabilities)
    result = asyncio.run(runner.execute_canary(args, environment=env))
    service.validate_official_report(result)
    assert result["status"] == "healthy"
    assert result["summary"]["available"] == result["summary"]["total"] == len(WEB_FEATURE_PROBE_CONTRACTS)
    assert result["web"]["locale"] == "zh-CN"
    assert calls == ["initialize", *(contract.key for contract in WEB_FEATURE_PROBE_CONTRACTS), "retire_transport"]
    assert len(cache_paths) == 1 and not next(iter(cache_paths)).exists()
    assert os.environ["GEMINI_COOKIE_PATH"] == os.environ["GEMINI_SHARED_COOKIE_CACHE_DIR"] == str(original_cache)
    assert os.environ["GEMINI_AUTO_REFRESH"] == os.environ["GEMINI_BROWSER_AUTO_LOAD"] == "true"
    assert marker.read_text() == "synthetic marker"


def test_sdk_browser_extra_blocks_even_explicit_dedicated_live_path(monkeypatch):
    args, env, calls, _ = synthetic_runner(monkeypatch)
    monkeypatch.setattr(runner, "find_spec", lambda _: object())
    result = asyncio.run(runner.execute_canary(args, environment=env))
    assert result["status"] == "not_run"
    assert result["failure"]["error_code"] == "BROWSER_FALLBACK_PRESENT"
    assert not calls


def test_cached_extra_cookie_from_another_account_blocks_client_creation(monkeypatch):
    from gemini_web_core import client_manager
    args, env, calls, _ = synthetic_runner(monkeypatch)
    monkeypatch.setattr(client_manager, "get_extra_cookies", lambda: {"__Secure-1PSID": "synthetic-foreign"})
    result = asyncio.run(runner.execute_canary(args, environment=env))
    assert result["status"] == "failed"
    assert result["failure"]["stage"] == "account"
    assert not calls
    assert "synthetic-foreign" not in json.dumps(result)


@pytest.mark.parametrize("guest", [False, True])
def test_different_actual_transport_or_sdk_guest_stops_before_probe(monkeypatch, guest):
    args, env, calls, initialized = synthetic_runner(monkeypatch)
    if guest:
        initialized._cookie_source = "Guest"
    else:
        initialized.cookies = {"__Secure-1PSID": "synthetic-other"}
    result = asyncio.run(runner.execute_canary(args, environment=env))
    assert result["status"] == "failed"
    assert result["failure"]["stage"] == "account"
    assert calls == ["initialize", "retire_transport"]
    assert result["web"] == {"locale": None, "build_label": None}


def test_account_changed_during_initialization_retires_only_owned_transport(monkeypatch):
    from gemini_web_core import client_manager
    args, env, calls, initialized = synthetic_runner(monkeypatch)

    async def switch(_self):
        calls.append("initialize")
        monkeypatch.setenv("GEMINI_PSID", "synthetic-new-account")
        return initialized

    monkeypatch.setattr(client_manager.ClientManager, "initialize", switch)
    result = asyncio.run(runner.execute_canary(args, environment=env))
    assert result["failure"]["error_code"] == "ACCOUNT_SCOPE_CHANGED"
    assert result["capabilities"] == []
    assert calls == ["initialize", "retire_transport"]


def test_retirement_failure_cannot_leave_successful_report(monkeypatch):
    from gemini_web_core import client_manager
    args, env, calls, _ = synthetic_runner(monkeypatch)

    async def probes(*_, **kwargs):
        return full_results()

    async def retire(_self):
        raise OSError("synthetic-private-close-detail")

    monkeypatch.setattr(runner, "probe_live_capabilities", probes)
    monkeypatch.setattr(client_manager.ClientManager, "reset_async", retire)
    result = asyncio.run(runner.execute_canary(args, environment=env))
    assert result["status"] == "failed"
    assert result["failure"]["stage"] == "retirement"
    assert "synthetic-private-close-detail" not in json.dumps(result)


@pytest.mark.parametrize("http_status", [401, 403, 429])
def test_auth_or_rate_limited_http_stops_all_later_probes(monkeypatch, http_status):
    monkeypatch.setenv("GEMINI_PSID", "synthetic-a")
    calls = []

    async def dispatch(client, key, **kwargs):
        calls.append(key)
        return response(status=http_status)

    monkeypatch.setattr(service, "execute_contract", dispatch)
    result = asyncio.run(service.probe_live_capabilities(
        fake_transport(), contracts=(CONTRACT, get_contract("library.assets"))))
    assert calls == [CONTRACT.key]
    assert result[0].status_code == http_status and len(result) == 1


def test_transport_cookie_switch_during_dispatch_discards_all_evidence(monkeypatch):
    monkeypatch.setenv("GEMINI_PSID", "synthetic-a")
    client = fake_transport()
    calls = []

    async def dispatch(current, key, **kwargs):
        calls.append(key)
        current.cookies["__Secure-1PSID"] = "synthetic-foreign"
        return response()

    monkeypatch.setattr(service, "execute_contract", dispatch)
    with pytest.raises(PermissionError):
        asyncio.run(service.probe_live_capabilities(client, contracts=(CONTRACT, get_contract("library.assets"))))
    assert calls == [CONTRACT.key]


@pytest.mark.parametrize("version", [True, 0, 2, -1])
def test_reviewed_matrix_version_must_be_supported(tmp_path, version):
    payload = json.loads(runner.DEFAULT_MATRIX.read_text())
    payload["schema_version"] = version
    path = tmp_path / "matrix.json"
    path.write_text(json.dumps(payload))
    with pytest.raises(ValueError):
        runner.load_dependency_matrix(path)


def test_duplicate_matrix_json_keys_fail_closed(tmp_path):
    path = tmp_path / "matrix.json"
    path.write_text(runner.DEFAULT_MATRIX.read_text().replace('"schema_version": 1', '"schema_version": 1, "schema_version": 1'))
    with pytest.raises(ValueError):
        runner.load_dependency_matrix(path)


def test_remote_schema_references_are_rejected_before_live_or_validation(tmp_path):
    path = tmp_path / "schema.json"
    path.write_text(json.dumps({"allOf": [{"$ref": "https://invalid.test/private-schema"}]}))
    with pytest.raises(ValueError):
        runner.load_report_validator(path)


def test_custom_schema_can_neither_weaken_canonical_report_nor_block_failure_receipt(monkeypatch, tmp_path):
    async def unsafe(_):
        result = report(results=full_results())
        result["raw_response"] = "synthetic-private-raw"
        return result

    monkeypatch.setattr(runner, "execute_canary", unsafe)
    custom = tmp_path / "custom.json"
    custom.write_text("{}")
    destination = tmp_path / "report.json"
    assert runner.main(["--output", str(destination), "--schema", str(custom)]) == 1
    first = json.loads(destination.read_text())
    assert first["failure"]["error_code"] == "REPORT_SCHEMA_INVALID"
    assert "synthetic-private-raw" not in destination.read_text()
    runner.load_report_validator(runner.DEFAULT_SCHEMA).validate(first)
    # A restrictive schema cannot turn a fallback failure receipt into a traceback.
    custom.write_text("false")
    assert runner.main(["--output", str(destination), "--schema", str(custom)]) == 1
    assert json.loads(destination.read_text())["status"] == "failed"


def test_invalid_official_report_rejected_even_if_historical_schema_accepts_shape():
    result = report(results=(service.assess_probe_response(CONTRACT, response()),))
    runner.load_report_validator(runner.DEFAULT_SCHEMA).validate(result)
    with pytest.raises(ValueError):
        service.validate_official_report(result)


@pytest.mark.parametrize("defect", ["partial", "duplicate", "summary", "state", "commit", "timestamp",
                                   "web", "extra", "version", "metadata", "http", "outcome"])
def test_publication_replaces_unverified_report_with_safe_failure(tmp_path, defect):
    from datetime import datetime, timedelta, timezone
    from scripts.publish_live_canary_report import prepare_publication
    now = datetime(2026, 12, 15, 12, tzinfo=timezone.utc)
    result = report(results=full_results(), generated_at=now)
    outcome = "success"
    if defect == "partial":
        result = report(results=full_results()[:-1], generated_at=now)
    elif defect == "duplicate":
        result["capabilities"][1] = result["capabilities"][0]
    elif defect == "summary":
        result["summary"]["available"] += 1
    elif defect == "state":
        result["terminal_state"] = "failed"
    elif defect == "commit":
        result["repository_commit"] = "b" * 40
    elif defect == "timestamp":
        result["generated_at"] = (now - timedelta(hours=2)).isoformat().replace("+00:00", "Z")
    elif defect == "web":
        result["web"]["build_label"] = "synthetic-private-build"
    elif defect == "extra":
        result["raw_response"] = "synthetic-private-raw"
    elif defect == "version":
        result["dependencies"]["gemini-webapi"]["installed"] = "synthetic-private-dep"
    elif defect == "metadata":
        result["capabilities"][0]["rpc_id"] = "synthetic-private"
    elif defect == "http":
        result["capabilities"][0]["status_code"] = 503
    else:
        outcome = "failure"
    path = tmp_path / "report.json"
    runner._write_report(path, result)
    safe, valid = prepare_publication(path, expected_commit="a" * 40, expected_trigger="test",
                                      canary_outcome=outcome, now=now)
    assert not valid and safe["status"] == "failed"
    assert safe["failure"]["error_code"] == "REPORT_OUTCOME_MISMATCH"
    assert safe["capabilities"] == []
    assert json.loads(path.read_text()) == safe
    assert "synthetic-private" not in path.read_text() + service.render_issue_diagnostics(safe)


def test_verified_full_publication_can_recover_issue_and_retains_distinct_drifts(tmp_path):
    from datetime import datetime, timezone
    from scripts.publish_live_canary_report import prepare_publication
    now = datetime(2026, 12, 15, 12, tzinfo=timezone.utc)
    for expected in ("healthy", "degraded", "drift"):
        observations = list(full_results())
        if expected == "degraded":
            observations[0] = service.assess_probe_response(WEB_FEATURE_PROBE_CONTRACTS[0], response(
                wire([], rpc_id=WEB_FEATURE_PROBE_CONTRACTS[0].rpc_id, rejection=[7])))
        if expected == "drift":
            observations[0] = service.assess_probe_response(WEB_FEATURE_PROBE_CONTRACTS[0], response("not json"))
        evidence = report(results=observations, generated_at=now)
        path = tmp_path / "report.json"
        runner._write_report(path, evidence)
        safe, valid = prepare_publication(path, expected_commit="a" * 40, expected_trigger="test",
                                          canary_outcome="failure" if expected == "drift" else "success", now=now)
        assert valid and safe == evidence and safe["status"] == expected
        if expected == "drift":
            assert "history.recent" in service.render_issue_diagnostics(safe)


def test_missing_report_receives_new_sanitized_failure_artifact(tmp_path):
    from scripts.publish_live_canary_report import prepare_publication
    path = tmp_path / "absent.json"
    result, valid = prepare_publication(path, expected_commit="a" * 40, expected_trigger="test",
                                        canary_outcome="failure")
    assert not valid and result["failure"]["error_code"] == "REPORT_UNAVAILABLE"
    assert path.is_file() and path.stat().st_mode & 0o777 == 0o600


@pytest.mark.parametrize("stage", ["fsync", "replace"])
def test_report_publish_precommit_failure_preserves_previous_valid_bytes(monkeypatch, tmp_path, stage):
    path = tmp_path / "report.json"
    runner._write_report(path, report())
    original = path.read_bytes()

    def fail(*_args, **_kwargs):
        raise OSError("synthetic private failure")

    monkeypatch.setattr(runner.os, stage, fail)
    with pytest.raises(OSError):
        runner._write_report(path, report(results=full_results()))
    assert path.read_bytes() == original
    assert not list(tmp_path.glob(".live-canary-*.tmp"))


@pytest.mark.parametrize("kind", ["symlink", "hardlink"])
def test_report_publication_never_reads_or_overwrites_an_aliased_file(tmp_path, kind):
    from scripts.publish_live_canary_report import prepare_publication
    owner = tmp_path / "unrelated"
    secret = b"synthetic-private-file"
    owner.write_bytes(secret)
    alias = tmp_path / "report.json"
    if kind == "symlink":
        alias.symlink_to(owner)
    else:
        os.link(owner, alias)
    with pytest.raises((OSError, ValueError)):
        prepare_publication(alias, expected_commit="a" * 40, expected_trigger="test", canary_outcome="failure")
    assert owner.read_bytes() == secret
    assert os.path.samefile(owner, alias)


def test_report_postcommit_sync_failure_does_not_claim_publication(monkeypatch, tmp_path):
    path = tmp_path / "report.json"
    runner._write_report(path, report())
    original_sync = runner.os.fsync
    calls = 0

    def fail_directory(fd):
        nonlocal calls
        calls += 1
        if calls == 2:
            raise OSError("synthetic directory sync failure")
        original_sync(fd)

    monkeypatch.setattr(runner.os, "fsync", fail_directory)
    with pytest.raises(OSError):
        runner._write_report(path, report(results=full_results()))
    # No rollback/rewrite after uncertain publication. The workflow exit and
    # independent verifier must determine whether evidence is safe to publish.
    assert json.loads(path.read_text())["status"] == "healthy"
    assert not list(tmp_path.glob(".live-canary-*.tmp"))


def test_undecodable_empty_string_is_not_positive_opaque_parser_evidence():
    raw = json.dumps([["wrb.fr", CONTRACT.rpc_id, "", None, None, None, "generic"]])
    result = service.assess_probe_response(CONTRACT, response(raw))
    assert result.outcome == "parser_drift"


def test_sdk_failure_after_closing_transport_cannot_reinitialize_on_next_probe(monkeypatch):
    monkeypatch.setenv("GEMINI_PSID", "synthetic-a")
    client = fake_transport()
    client._running = True
    calls = []

    async def close_then_fail(current, key, **kwargs):
        calls.append(key)
        current._running = False
        raise ConnectionError("synthetic-private-sdk-error")

    monkeypatch.setattr(service, "execute_contract", close_then_fail)
    results = asyncio.run(service.probe_live_capabilities(client, contracts=(CONTRACT, get_contract("library.assets"))))
    assert calls == [CONTRACT.key]
    assert results[0].outcome == "transport_failed" and len(results) == 1


@pytest.mark.parametrize(("canary", "publication", "valid", "upload", "status", "should_close"), [
    ("success", "success", "true", "success", "healthy", True),
    ("success", "success", "true", "success", "degraded", True),
    ("failure", "success", "true", "success", "healthy", False),
    ("success", "success", "false", "success", "healthy", False),
    ("success", "failure", "true", "success", "healthy", False),
    ("success", "success", "true", "failure", "healthy", False),
    ("failure", "success", "true", "success", "drift", False),
])
def test_workflow_issue_script_closes_only_after_verified_complete_upload(canary, publication, valid, upload, status, should_close):
    import shutil
    import subprocess
    import textwrap
    node = shutil.which("node")
    if not node:
        pytest.skip("Node is unavailable for optional local GitHub-script fixture")
    workflow = (runner.PROJECT_ROOT / ".github/workflows/live-canary.yml").read_text()
    script = textwrap.dedent(workflow.split("script: |\n", 1)[1].split("      - name: Enforce", 1)[0])
    stub = """
    const calls = [];
    const context = {serverUrl: "https://invalid.test", repo: {owner: "synthetic", repo: "example"}, runId: 1};
    const github = {
      paginate: async () => [{number: 5, title: "[live-canary] Gemini Web compatibility drift"}],
      rest: {issues: {
        listForRepo: () => { throw Error("must only use the synthetic paginate stub"); },
        createComment: async item => { calls.push(["comment", item.body]); },
        update: async item => { calls.push(["update", item.state]); },
        create: async () => { throw Error("unexpected create with existing issue"); },
      }}
    };
    (async () => {
    """ + script + """
      console.log(JSON.stringify(calls));
    })().catch(() => { process.exitCode = 1; });
    """
    completed = subprocess.run([node, "-e", stub], capture_output=True, text=True, timeout=5,
                               env={**os.environ, "CANARY_OUTCOME": canary, "PUBLICATION_OUTCOME": publication,
                                    "PUBLICATION_VALID": valid, "UPLOAD_OUTCOME": upload,
                                    "CANARY_STATE": json.dumps({"status": status, "body": "synthetic checked report"})})
    assert completed.returncode == 0
    calls = json.loads(completed.stdout)
    assert (["update", "closed"] in calls) == should_close
    assert calls[0][0] == "comment"
