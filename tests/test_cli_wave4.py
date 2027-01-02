"""Wave 4 CLI tests: machine-readable contract, TOCTOU-safe purge, and 2-pass capture-drift."""

from __future__ import annotations

import fcntl
import io
import json
import os
from pathlib import Path
import sqlite3
import stat
import time
from unittest.mock import patch

import pytest

from src import cli, cli_capture_drift, cli_contract, cli_purge


# ---------------------------------------------------------------------------
# Machine-readable CLI contract
# ---------------------------------------------------------------------------


def test_json_schema_version_flag_prints_1_and_exits_0(capsys):
    with pytest.raises(SystemExit) as exc:
        cli.main(["--json-schema-version"])
    assert exc.value.code == 0
    assert capsys.readouterr().out.strip() == str(cli_contract.CLI_SCHEMA_VERSION)


def test_error_kinds_closed_enum_and_classification():
    expected = {
        "misuse",
        "config_invalid",
        "auth_expired",
        "permission_denied",
        "rate_limited",
        "network",
        "upstream_changed",
        "secret_in_output",
        "interrupted",
        "unknown",
    }
    assert set(cli_contract.ERROR_KINDS) == expected
    assert cli_contract.classify_error_kind({"code": "AUTH_REQUIRED"}) == "auth_expired"
    assert cli_contract.classify_error_kind({"code": "RATE_LIMITED"}) == "rate_limited"
    assert cli_contract.classify_error_kind({"code": "UPSTREAM_CHANGED"}) == "upstream_changed"
    assert cli_contract.classify_error_kind({"code": "SECRET_IN_OUTPUT"}) == "secret_in_output"
    assert cli_contract.classify_error_kind(exc=TimeoutError("boom")) == "network"
    assert cli_contract.classify_error_kind(exc=KeyboardInterrupt()) == "interrupted"
    assert cli_contract.classify_error_kind(exc=cli_contract.CliUsageError("bad")) == "misuse"


def test_cli_json_envelope_includes_schema_version_and_error_kind(monkeypatch, capsys):
    monkeypatch.setenv("GEMINI_WEB_CLI_NO_CONFIG", "1")
    monkeypatch.setattr(
        cli,
        "doctor_payload",
        lambda **_k: {"overall_status": "ok", "checks": [], "browser_profiles": [], "recommendations": []},
    )
    with pytest.raises(SystemExit) as exc_ok:
        cli.main(["--json", "--compact", "doctor"])
    assert exc_ok.value.code == 0
    out_ok = json.loads(capsys.readouterr().out)
    assert out_ok["schema_version"] == 1
    assert out_ok["error_kind"] is None

    monkeypatch.setattr(cli, "doctor_payload", lambda **_k: (_ for _ in ()).throw(TimeoutError("upstream timeout")))
    with pytest.raises(SystemExit) as exc_err:
        cli.main(["--json", "--compact", "doctor"])
    assert exc_err.value.code == 1
    out_err = json.loads(capsys.readouterr().out)
    assert out_err["schema_version"] == 1
    assert out_err["error_kind"] == "network"
    assert out_err["error"]["error_kind"] == "network"


# ---------------------------------------------------------------------------
# Safe purge (--dry-run / --yes / --json / non-TTY / TOCTOU)
# ---------------------------------------------------------------------------


def _seed_state_dir(root: Path, *, now: float) -> dict[str, Path]:
    media_dir = root / "api-media"
    locks_dir = root / "locks"
    media_dir.mkdir(parents=True)
    locks_dir.mkdir(parents=True)

    old_media = media_dir / "old.jpg"
    old_media.write_bytes(b"a" * 1024)
    os.utime(old_media, (now - 48 * 3600, now - 48 * 3600))

    fresh_media = media_dir / "fresh.jpg"
    fresh_media.write_bytes(b"b" * 512)
    os.utime(fresh_media, (now - 60, now - 60))

    symlink_media = media_dir / "link.jpg"
    symlink_media.symlink_to(fresh_media)

    old_lock = locks_dir / "stale.lock"
    old_lock.write_bytes(b"")
    os.utime(old_lock, (now - 72 * 3600, now - 72 * 3600))

    active_lock = locks_dir / "active.lock"
    active_lock.write_bytes(b"")
    os.utime(active_lock, (now - 72 * 3600, now - 72 * 3600))

    ops_db = root / "operations.sqlite3"
    with sqlite3.connect(str(ops_db)) as conn:
        conn.execute(
            "CREATE TABLE operations (operation_id TEXT PRIMARY KEY, state TEXT, cleanup_protected INTEGER, created_at REAL, updated_at REAL)"
        )
        conn.execute("INSERT INTO operations VALUES ('op_old_done', 'completed', 0, ?, ?)", (now - 50 * 3600, now - 50 * 3600))
        conn.execute("INSERT INTO operations VALUES ('op_old_prot', 'failed', 1, ?, ?)", (now - 50 * 3600, now - 50 * 3600))
        conn.execute("INSERT INTO operations VALUES ('op_fresh', 'completed', 0, ?, ?)", (now - 60, now - 60))

    cleanup_db = root / "cleanup.sqlite3"
    with sqlite3.connect(str(cleanup_db)) as conn:
        conn.execute("CREATE TABLE cleanup (chat_id TEXT, state TEXT, delete_at REAL)")
        for i in range(5):
            conn.execute("INSERT INTO cleanup VALUES (?, 'completed', ?)", (f"c_done_{i}", now - (100 - i)))
        conn.execute("INSERT INTO cleanup VALUES ('c_pend', 'pending', ?)", (now + 300,))
        conn.execute("INSERT INTO cleanup VALUES ('c_ret', 'retained', 0.0)")

    return {
        "old_media": old_media,
        "fresh_media": fresh_media,
        "symlink_media": symlink_media,
        "old_lock": old_lock,
        "active_lock": active_lock,
        "ops_db": ops_db,
        "cleanup_db": cleanup_db,
    }


def test_purge_refuses_json_and_non_tty_without_yes_or_dry_run(monkeypatch, tmp_path, capsys):
    monkeypatch.setenv("GEMINI_WEB_CLI_NO_CONFIG", "1")
    with pytest.raises(SystemExit) as exc_json:
        cli.main(["purge", "--json", "--state-dir", str(tmp_path)])
    assert exc_json.value.code == 2
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is False
    assert payload["error_kind"] == "misuse"

    # Non-TTY stdin without --yes/--dry-run also exits 2 (misuse).
    monkeypatch.setattr(cli.sys, "stdin", io.StringIO(""))
    with pytest.raises(SystemExit) as exc_tty:
        cli.main(["purge", "--state-dir", str(tmp_path)])
    assert exc_tty.value.code == 2
    payload_tty = json.loads(capsys.readouterr().out)
    assert payload_tty["error_kind"] == "misuse"


def test_purge_rejects_invalid_numeric_flags(tmp_path):
    with pytest.raises(cli_contract.CliUsageError) as exc_nan:
        cli_purge.run_purge(dry_run=True, max_age_hours=float("nan"), state_dir=str(tmp_path))
    assert exc_nan.value.exit_code == 2 and exc_nan.value.error_kind == "misuse"

    with pytest.raises(cli_contract.CliUsageError) as exc_neg:
        cli_purge.run_purge(dry_run=True, keep_completed=-1, state_dir=str(tmp_path))
    assert exc_neg.value.exit_code == 2 and exc_neg.value.error_kind == "misuse"


def test_purge_dry_run_and_yes_preserve_active_locks_symlinks_and_protected_rows(tmp_path):
    now = time.time()
    seeded = _seed_state_dir(tmp_path, now=now)

    # Hold an active flock on active.lock so purge preserves it.
    with seeded["active_lock"].open("rb") as lock_fh:
        fcntl.flock(lock_fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        try:
            dry = cli_purge.run_purge(dry_run=True, json_mode=True, max_age_hours=24.0, keep_completed=2, state_dir=str(tmp_path), now=now)
            assert dry["ok"] is True
            assert dry["data"]["dry_run"] is True
            assert dry["data"]["freed_bytes"] == 1024
            assert dry["data"]["deleted_files"] == 2  # old.jpg + stale.lock
            assert dry["data"]["deleted_rows"] == {"operations": 1, "cleanup": 3}
            assert seeded["old_media"].exists()  # untouched on dry-run

            live = cli_purge.run_purge(yes=True, json_mode=True, max_age_hours=24.0, keep_completed=2, state_dir=str(tmp_path), now=now)
            assert live["ok"] is True
            assert live["data"]["freed_bytes"] == 1024
            assert live["data"]["deleted_files"] == 2
            assert live["data"]["deleted_rows"] == {"operations": 1, "cleanup": 3}
            assert not seeded["old_media"].exists()
            assert not seeded["old_lock"].exists()
            assert seeded["fresh_media"].exists()
            assert seeded["symlink_media"].is_symlink()
            assert seeded["active_lock"].exists()

            with sqlite3.connect(str(seeded["ops_db"])) as conn:
                remaining_ops = {r[0] for r in conn.execute("SELECT operation_id FROM operations")}
            assert remaining_ops == {"op_old_prot", "op_fresh"}

            with sqlite3.connect(str(seeded["cleanup_db"])) as conn:
                remaining_cleanup = conn.execute("SELECT state, COUNT(*) FROM cleanup GROUP BY state").fetchall()
            assert dict(remaining_cleanup) == {"completed": 2, "pending": 1, "retained": 1}
        finally:
            fcntl.flock(lock_fh.fileno(), fcntl.LOCK_UN)


def test_purge_toctou_skips_file_mutated_between_lstat_and_unlink(tmp_path):
    now = time.time()
    media_dir = tmp_path / "api-media"
    media_dir.mkdir()
    target = media_dir / "race.jpg"
    target.write_bytes(b"x" * 100)
    os.utime(target, (now - 48 * 3600, now - 48 * 3600))

    real_lstat = os.lstat
    calls = {"n": 0}

    def mutating_lstat(path):
        st = real_lstat(path)
        if Path(path) == target:
            calls["n"] += 1
            if calls["n"] == 1:
                # Simulate concurrent rewrite right after initial fingerprint capture.
                target.write_bytes(b"y" * 250)
        return st

    with patch("src.cli_purge.os.lstat", side_effect=mutating_lstat):
        res = cli_purge.run_purge(yes=True, json_mode=True, max_age_hours=24.0, state_dir=str(tmp_path), now=now)
    assert res["data"]["deleted_files"] == 0
    assert res["data"]["skipped_changed"] == 1
    assert target.exists()


def test_purge_refuses_symlink_state_dir_and_subdir_symlinks(tmp_path):
    now = time.time()
    victim_dir = tmp_path / "victim"
    victim_dir.mkdir()
    precious = victim_dir / "precious.txt"
    precious.write_bytes(b"precious")
    os.utime(precious, (now - 96 * 3600, now - 96 * 3600))

    state_dir = tmp_path / "state"
    state_dir.mkdir()
    (state_dir / "api-media").symlink_to(victim_dir)
    (state_dir / "locks").symlink_to(victim_dir)

    res = cli_purge.run_purge(yes=True, json_mode=True, max_age_hours=24.0, state_dir=str(state_dir), now=now)
    assert res["data"]["deleted_files"] == 0
    assert precious.exists()

    sym_state = tmp_path / "sym-state"
    sym_state.symlink_to(victim_dir)
    with pytest.raises(cli_contract.CliUsageError) as exc:
        cli_purge.run_purge(yes=True, json_mode=True, state_dir=str(sym_state), now=now)
    assert exc.value.exit_code == 2 and exc.value.error_kind == "misuse"
    assert precious.exists()


# ---------------------------------------------------------------------------
# Two-pass redacted capture-drift (HAR / WIZ / CDP)
# ---------------------------------------------------------------------------


def test_capture_drift_har_two_pass_redaction_and_0600_output(tmp_path):
    import base64

    secret_tok = "SecretTokenValue987654321"
    secret_b64 = base64.b64encode(secret_tok.encode("utf-8")).decode("ascii")
    har_path = tmp_path / "sample.har"
    har_payload = {
        "log": {
            "entries": [
                {
                    # Entry 1 leaks secret_tok (raw + base64) BEFORE entry 2 reveals it in Cookie header!
                    "request": {
                        "method": "POST",
                        "url": f"https://gemini.google.com/_/BardChatUi/data/batchexecute?rpcids=BU8M4c,qNCTkf,SFvMZb,Zz99Xx&bl=boq_gemini-web-uiserver_20990101.00_p0&note={secret_tok}&b64={secret_b64}",
                        "headers": [
                            {"name": "X-Debug", "value": "owner=alice.dev@example.org path=/Users/alice/work"},
                        ],
                    },
                    "response": {"status": 200, "headers": []},
                },
                {
                    "request": {
                        "method": "POST",
                        "url": "https://gemini.google.com/_/BardChatUi/data/batchexecute?rpcids=NkpXw",
                        "headers": [
                            {"name": "Cookie", "value": f"__Secure-1PSID={secret_tok}; __Secure-1PSIDTS=sidts_secret_value_abc123"},
                            {"name": "Authorization", "value": "Bearer super_secret_bearer_token_xyz"},
                        ],
                    },
                    "response": {"status": 200, "headers": []},
                },
            ]
        }
    }
    har_path.write_text(json.dumps(har_payload), encoding="utf-8")
    out_file = tmp_path / "drift_report.json"

    res = cli_capture_drift.run_capture_drift(har_path=str(har_path), output_path=str(out_file))
    assert res["ok"] is True
    data = res["data"]
    assert data["source"] == "har"
    assert data["build_label_drifted"] is True
    for expected_known in ("BU8M4c", "NkpXw", "qNCTkf", "SFvMZb"):
        assert expected_known in data["known_rpcs"]
        assert expected_known not in data["unknown_rpcs"]
    assert "Zz99Xx" in data["unknown_rpcs"]
    assert data["redacted_secret_count"] >= 3

    written = out_file.read_text(encoding="utf-8")
    assert stat.S_IMODE(out_file.stat().st_mode) == 0o600
    assert secret_tok not in written
    assert secret_b64 not in written
    assert "sidts_secret_value_abc123" not in written
    assert "super_secret_bearer_token_xyz" not in written
    assert "alice.dev@example.org" not in written
    assert "/Users/alice" not in written
    # Cookie names are preserved even while values are redacted.
    assert "__Secure-1PSID=[REDACTED]" in written


def test_capture_drift_wiz_file_html_is_value_free(tmp_path):
    wiz_html = tmp_path / "shell.html"
    wiz_html.write_text(
        '<script>window.WIZ_global_data = {"cfb2h": "boq_gemini-web-uiserver_20990101.01_p0", "SNlM0e": "SUPER_SECRET_SNLM0E_12345", "oPEP7c": "user@example.com", "flag": true};</script>',
        encoding="utf-8",
    )
    res = cli_capture_drift.run_capture_drift(wiz_file=str(wiz_html))
    data = res["data"]
    assert data["source"] == "wiz_file"
    assert data["observed_build_label"] == "boq_gemini-web-uiserver_20990101.01_p0"
    assert data["build_label_drifted"] is True
    assert data["wiz_shape"] == {"SNlM0e": "redacted", "cfb2h": "str", "flag": "bool", "oPEP7c": "redacted"}
    serialized = json.dumps(data)
    assert "SUPER_SECRET_SNLM0E_12345" not in serialized
    assert "user@example.com" not in serialized


def test_capture_drift_cdp_and_output_refuses_symlink(tmp_path):
    fake_targets = json.dumps([
        {"id": "tab-1", "type": "page", "url": "https://gemini.google.com/app?token=TopSecretToken12345"},
        {"id": "tab-2", "type": "page", "url": "https://evil.test/?next=gemini.google.com"},
        {"id": "tab-3", "type": "page", "url": "https://example.org/other"},
    ]).encode("utf-8")

    class _FakeResp:
        def __enter__(self):
            return self

        def __exit__(self, *_a):
            return False

        def read(self, _limit=-1):
            return fake_targets

    with patch("src.cli_capture_drift.urlopen", return_value=_FakeResp()):
        res = cli_capture_drift.run_capture_drift(cdp_url="http://127.0.0.1:9222")
    assert res["ok"] is True
    assert res["data"]["entry_count"] == 1
    assert "evil.test" not in json.dumps(res["data"])
    assert "TopSecretToken12345" not in json.dumps(res["data"])

    real_target = tmp_path / "real.json"
    real_target.write_text("{}", encoding="utf-8")
    sym_out = tmp_path / "sym.json"
    sym_out.symlink_to(real_target)
    with pytest.raises(OSError):
        cli_capture_drift.write_scrubbed_capture(sym_out, {"ok": True}, cli_capture_drift.TwoPassRedactor())
