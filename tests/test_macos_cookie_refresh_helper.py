"""Exercise the actual AppKit bundle with an isolated, compile-time-only fake CLI."""
import fcntl
import json
from pathlib import Path
import plistlib
import subprocess
import sys

import pytest

pytestmark = pytest.mark.skipif(sys.platform != "darwin", reason="AppKit requires macOS")


@pytest.fixture(scope="module")
def helper(tmp_path_factory):
    root = tmp_path_factory.mktemp("cookie-refresh-bundle")
    app = root / "Cookie Refresh Test.app"
    binary = app / "Contents/MacOS/RefreshTest"
    binary.parent.mkdir(parents=True)
    source = Path(__file__).resolve().parents[1] / "scripts/macos_cookie_refresh/main.swift"
    subprocess.run(["/usr/bin/xcrun", "swiftc", "-D", "COOKIE_REFRESH_TESTING", "-framework", "AppKit",
                    str(source), "-o", str(binary)], check=True, capture_output=True)
    (app / "Contents/Info.plist").write_bytes(plistlib.dumps({
        "CFBundleExecutable": "RefreshTest", "CFBundleIdentifier": "com.gemini-web-mcp.cookie-refresh.test",
        "CFBundleName": "Cookie Refresh Test", "CFBundlePackageType": "APPL", "LSUIElement": True,
    }))
    subprocess.run(["/usr/bin/codesign", "--force", "--sign", "-", str(app)], check=True, capture_output=True)
    return app


def run_helper(helper, tmp_path, code):
    cli = tmp_path / "fake-cli"
    cli.write_text(f"#!{Path(sys.executable).resolve()}\n" + code)
    cli.chmod(0o700)
    state = tmp_path / "state"
    subprocess.run(["/usr/bin/open", "-g", "-n", "-W", "--env", f"GEMINI_COOKIE_REFRESH_TEST_CLI={cli}",
                    "--env", f"GEMINI_COOKIE_REFRESH_TEST_STATE={state}", str(helper), "--args", "--once"],
                   check=True, timeout=15, capture_output=True)
    return state / "status.json"


def test_verified_receipt_has_no_fake_schedule_and_is_private(helper, tmp_path):
    receipt = run_helper(helper, tmp_path, "print('{\"ok\":true,\"data\":{\"verified\":true}}')\n")
    result = json.loads(receipt.read_text())
    assert result["ok"] is True and result["verified"] is True
    assert result["mode"] == "once" and "next_attempt_at" not in result
    assert receipt.stat().st_mode & 0o777 == 0o600


def test_error_receipt_redacts_unrecognized_cli_values(helper, tmp_path):
    receipt = run_helper(helper, tmp_path,
        "print('{\"ok\":false,\"error\":{\"auth_reason\":\"PRIVATE_COOKIE_VALUE\"}}')\n")
    result = json.loads(receipt.read_text())
    assert result["ok"] is False and result["error"] == "REFRESH_FAILED"
    assert "PRIVATE_COOKIE_VALUE" not in receipt.read_text()


def test_hung_cli_ignoring_sigterm_is_bounded(helper, tmp_path):
    receipt = run_helper(helper, tmp_path,
        "import signal,time\nsignal.signal(signal.SIGTERM,signal.SIG_IGN)\ntime.sleep(60)\n")
    assert json.loads(receipt.read_text())["error"] == "CLI_TIMEOUT"


def test_inherited_pipe_does_not_block_exit(helper, tmp_path):
    receipt = run_helper(helper, tmp_path,
        "import subprocess,sys\nsubprocess.Popen([sys.executable,'-c','import time;time.sleep(4)'])\n"
        "print('{\"ok\":true,\"data\":{\"verified\":true}}',flush=True)\n")
    assert json.loads(receipt.read_text())["ok"] is True


def test_once_does_not_report_a_refresh_when_worker_lock_is_busy(helper, tmp_path):
    state = tmp_path / "state"
    state.mkdir()
    with (state / "worker.lock").open("w") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        receipt = run_helper(helper, tmp_path, "raise AssertionError('must not run')\n")
        assert not receipt.exists()
