"""Synthetic-only local updater transaction and ownership regressions.

No uv, shell process, launchd, real HOME or signal is used by these fixtures.
"""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
from zipfile import ZipFile

import pytest

from scripts import update_local_mcp as updater


MAIN_COMMANDS = ("gemini-web-mcp", "gemini-web-cli")


def fixture_wheel(path: Path, content: bytes = b"fixture-original", *, name="gemini-mcp-server") -> Path:
    dist = name.replace("-", "_") + "-1.0.dist-info"
    with ZipFile(path, "w") as archive:
        archive.writestr("src/__init__.py", content)
        archive.writestr(f"{dist}/METADATA", f"Metadata-Version: 2.3\nName: {name}\nVersion: 1.0\n")
        archive.writestr(f"{dist}/WHEEL", "Wheel-Version: 1.0\nRoot-Is-Purelib: true\nTag: py3-none-any\n")
        archive.writestr(f"{dist}/entry_points.txt", "[console_scripts]\ngemini-web-mcp=src:main\ngemini-web-cli=src:main\n")
        archive.writestr(f"{dist}/RECORD", "")
    return path


def release_digest(wheel: Path) -> str:
    return hashlib.sha256(hashlib.sha256(wheel.read_bytes()).digest()).hexdigest()


def make_runtime(root: Path, digest: str, *, commands=MAIN_COMMANDS) -> Path:
    runtime = root / digest[:16]
    runtime.mkdir(parents=True, exist_ok=True)
    bins = runtime / "bin"
    bins.mkdir(exist_ok=True)
    (runtime / "pyvenv.cfg").write_text("include-system-site-packages = false\n")
    for command in ("python", *commands):
        path = bins / command
        path.write_text("# synthetic executable\n")
        path.chmod(0o700)
    (runtime / "lib/python3.12/site-packages").mkdir(parents=True, exist_ok=True)
    marker = runtime / "wheel.sha256"
    marker.write_text(digest + "\n")
    marker.chmod(0o600)
    return runtime


class FakeInstall:
    def __init__(self, monkeypatch, *, commands=MAIN_COMMANDS, preflight=None, mutate=None):
        self.calls = []
        self.commands = commands
        self.preflight = preflight or {
            "status": "ok", "profile": "function", "mode": "offline",
            "enabled_tools": 8, "text_tool": "ask-gemini", "credentials_accessed": False,
            "verification_only": True, "server_name": "gemini-web-mcp-offline-verification",
        }
        self.mutate = mutate
        monkeypatch.setattr(updater, "run", self.run)

    def run(self, *args, env=None, cwd=updater.ROOT):
        self.calls.append((args, env, cwd))
        if args[:2] == ("synthetic-uv", "venv"):
            runtime = Path(args[-1])
            runtime.mkdir(parents=True, exist_ok=True)
            (runtime / "bin").mkdir(exist_ok=True)
            (runtime / "lib/python3.12/site-packages").mkdir(parents=True, exist_ok=True)
            (runtime / "pyvenv.cfg").write_text("include-system-site-packages = false\n")
            python = runtime / "bin/python"
            python.write_text("# synthetic interpreter\n")
            python.chmod(0o700)
            return ""
        if args[:3] == ("synthetic-uv", "pip", "install"):
            runtime = Path(args[args.index("--python") + 1]).parent.parent
            wheel_text = next(item for item in args if ".whl[all]" in item)
            wheel = Path(wheel_text.removesuffix("[all]"))
            if self.mutate:
                self.mutate(wheel)
            with ZipFile(wheel) as archive:
                archive.extractall(runtime / "lib/python3.12/site-packages")
            for command in self.commands:
                entry = runtime / "bin" / command
                entry.write_text("# synthetic entrypoint " + command)
                entry.chmod(0o700)
            return ""
        if args[:3] == ("synthetic-uv", "pip", "check"):
            return "ok"
        if "src.onboarding" in args:
            return json.dumps(self.preflight)
        if any("smoke_mcp_protocol.py" in item for item in args):
            return "Representative MCP protocol contracts: OK"
        raise AssertionError(f"Unexpected synthetic runner arguments: {args}")


def test_marker_alone_does_not_prove_an_installed_runtime(tmp_path, monkeypatch):
    wheel = fixture_wheel(tmp_path / "gemini_mcp_server-1.0-py3-none-any.whl")
    releases = tmp_path / "releases"
    releases.mkdir()
    digest = release_digest(wheel)
    runtime = releases / digest[:16]
    runtime.mkdir()
    (runtime / "wheel.sha256").write_text(digest + "\n")
    fake = FakeInstall(monkeypatch)
    with pytest.raises(RuntimeError):
        updater.install_runtime("synthetic-uv", wheel, releases, offline=True)
    assert runtime.is_dir() and not fake.calls


@pytest.mark.parametrize("alias", ["symlink", "hardlink"])
def test_marker_alias_is_never_accepted_or_deleted(tmp_path, monkeypatch, alias):
    wheel = fixture_wheel(tmp_path / "gemini_mcp_server-1.0-py3-none-any.whl")
    releases = tmp_path / "releases"
    digest = release_digest(wheel)
    runtime = make_runtime(releases, digest)
    marker = runtime / "wheel.sha256"
    marker.unlink()
    foreign = tmp_path / "unrelated-marker"
    foreign.write_text(digest + "\n")
    if alias == "symlink":
        marker.symlink_to(foreign)
    else:
        os.link(foreign, marker)
    FakeInstall(monkeypatch)
    with pytest.raises(RuntimeError):
        updater.install_runtime("synthetic-uv", wheel, releases, offline=True)
    assert marker.exists() and foreign.read_text() == digest + "\n"


@pytest.mark.parametrize("defect", ["mode", "credentials", "profile", "verification_only", "server_name"])
def test_preflight_must_prove_offline_installed_contract(tmp_path, monkeypatch, defect):
    wheel = fixture_wheel(tmp_path / "gemini_mcp_server-1.0-py3-none-any.whl")
    releases = tmp_path / "releases"
    releases.mkdir()
    receipt = {"status": "ok", "enabled_tools": 8, "text_tool": "ask-gemini", "profile": "function",
               "mode": "offline", "credentials_accessed": False, "verification_only": True,
               "server_name": "gemini-web-mcp-offline-verification"}
    receipt[defect if defect != "credentials" else "credentials_accessed"] = (
        True if defect == "credentials" else "wrong"
    )
    FakeInstall(monkeypatch, preflight=receipt)
    with pytest.raises(RuntimeError):
        updater.install_runtime("synthetic-uv", wheel, releases, offline=True)
    assert not list(releases.iterdir())


def test_preflight_uses_private_home_cwd_and_no_user_credentials(tmp_path, monkeypatch):
    wheel = fixture_wheel(tmp_path / "gemini_mcp_server-1.0-py3-none-any.whl")
    releases = tmp_path / "releases"
    releases.mkdir()
    home = tmp_path / "synthetic-personal-home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("GEMINI_PSID", "synthetic-private-cookie")
    monkeypatch.setenv("GOOGLE_APPLICATION_CREDENTIALS", "synthetic-private-path")
    monkeypatch.setenv("PYTHONPATH", "synthetic-untrusted-source")
    fake = FakeInstall(monkeypatch)
    runtime, _ = updater.install_runtime("synthetic-uv", wheel, releases, offline=True)
    preflights = [(args, env, cwd) for args, env, cwd in fake.calls if "src.onboarding" in args]
    assert len(preflights) == 1
    args, env, cwd = preflights[0]
    assert updater.ROOT != cwd and home != Path(env["HOME"])
    assert "GEMINI_PSID" not in env and "GOOGLE_APPLICATION_CREDENTIALS" not in env and "PYTHONPATH" not in env
    assert env["GEMINI_MCP_WEB_APPROVAL_WATCHER"] == "false"
    assert env["GEMINI_TASK_WEB_APPROVALS"] == "false"
    assert env["GEMINI_WEB_CLI_NO_CONFIG"] == "1"
    assert args[0] == str(runtime / "bin/python")
    assert str(runtime / "bin/gemini-web-mcp") in args


def test_private_wheel_snapshot_is_installed_even_if_original_changes(tmp_path, monkeypatch):
    wheel = fixture_wheel(tmp_path / "gemini_mcp_server-1.0-py3-none-any.whl", b"original")
    digest = release_digest(wheel)
    releases = tmp_path / "releases"
    releases.mkdir()
    used: list[Path] = []

    def replace_original(installed_wheel):
        used.append(installed_wheel)
        fixture_wheel(wheel, b"changed")

    FakeInstall(monkeypatch, mutate=replace_original)
    runtime, stored = updater.install_runtime("synthetic-uv", wheel, releases, offline=True)
    assert used and used[0] != wheel
    assert stored == digest
    assert (runtime / "lib/python3.12/site-packages/src/__init__.py").read_bytes() == b"original"
    assert release_digest(wheel) != digest


def test_reuse_refuses_modified_installed_wheel_file(tmp_path, monkeypatch):
    wheel = fixture_wheel(tmp_path / "gemini_mcp_server-1.0-py3-none-any.whl")
    releases = tmp_path / "releases"
    releases.mkdir()
    FakeInstall(monkeypatch)
    runtime, _ = updater.install_runtime("synthetic-uv", wheel, releases, offline=True)
    path = runtime / "lib/python3.12/site-packages/src/__init__.py"
    path.write_bytes(b"modified")
    with pytest.raises(RuntimeError):
        updater.install_runtime("synthetic-uv", wheel, releases, offline=True)
    assert path.read_bytes() == b"modified"


def test_missing_required_command_cannot_receive_verification_marker(tmp_path, monkeypatch):
    wheel = fixture_wheel(tmp_path / "gemini_mcp_server-1.0-py3-none-any.whl")
    releases = tmp_path / "releases"
    releases.mkdir()
    FakeInstall(monkeypatch, commands=("gemini-web-mcp",))
    with pytest.raises(RuntimeError):
        updater.install_runtime("synthetic-uv", wheel, releases, offline=True)
    assert not list(releases.iterdir())


def test_wrong_distribution_wheel_is_not_executed(tmp_path, monkeypatch):
    wheel = fixture_wheel(tmp_path / "gemini_mcp_server-1.0-py3-none-any.whl", name="synthetic-foreign")
    releases = tmp_path / "releases"
    releases.mkdir()
    fake = FakeInstall(monkeypatch)
    with pytest.raises(RuntimeError):
        updater.install_runtime("synthetic-uv", wheel, releases, offline=True)
    assert not fake.calls


def old_releases(tmp_path):
    releases = tmp_path / "releases"
    releases.mkdir()
    old = make_runtime(releases, "1" * 64)
    retained = make_runtime(releases, "2" * 64)
    current = make_runtime(releases, "3" * 64)
    for index, path in enumerate((old, retained, current)):
        os.utime(path, (1000 + index, 1000 + index))
    return releases, old, retained, current


def test_prune_never_removes_unknown_or_incomplete_directories(tmp_path, monkeypatch):
    releases, old, _, current = old_releases(tmp_path)
    foreign = releases / "foreign-user-folder"
    foreign.mkdir()
    (foreign / "valuable").write_text("synthetic marker")
    incomplete = releases / ("a" * 16)
    incomplete.mkdir()
    monkeypatch.setattr(updater, "_active_release_names", lambda _r: set())
    removed = updater.prune_old_releases(releases, current=current, keep=1)
    assert old.name in removed
    assert foreign.is_dir() and incomplete.is_dir()
    assert (foreign / "valuable").read_text() == "synthetic marker"


def test_failed_process_inventory_disables_pruning(tmp_path, monkeypatch):
    releases, old, retained, current = old_releases(tmp_path)
    def fail(*_args, **_kwargs):
        raise subprocess.CalledProcessError(1, "ps")
    monkeypatch.setattr(updater.subprocess, "check_output", fail)
    assert updater.prune_old_releases(releases, current=current, keep=1) == []
    assert old.exists() and retained.exists()


def test_prune_rechecks_active_processes_before_deleting(tmp_path, monkeypatch):
    releases, old, _, current = old_releases(tmp_path)
    checks = 0
    def active(_path):
        nonlocal checks
        checks += 1
        return set() if checks == 1 else {old.name}
    monkeypatch.setattr(updater, "_active_release_names", active)
    removed = updater.prune_old_releases(releases, current=current, keep=1)
    assert old.name not in removed and old.exists() and checks >= 2


def main_fixture(tmp_path, monkeypatch, *, commands=updater.COMMANDS):
    home = tmp_path / "home"
    shared = home / ".local/share/gemini-web-mcp"
    releases = shared / "releases"
    bins = home / ".local/bin"
    bins.mkdir(parents=True)
    releases.mkdir(parents=True)
    previous = make_runtime(releases, "a" * 64, commands=updater.COMMANDS)
    current = shared / "current"
    current.symlink_to(previous, target_is_directory=True)
    wheel = fixture_wheel(tmp_path / "gemini_mcp_server-1.0-py3-none-any.whl")
    FakeInstall(monkeypatch, commands=commands)
    installed, digest = updater.install_runtime("synthetic-uv", wheel, releases, offline=True)
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))
    monkeypatch.setattr(updater.shutil, "which", lambda _: "synthetic-uv")
    monkeypatch.setattr(updater, "install_runtime", lambda *_a, **_k: (installed, digest))
    monkeypatch.setattr(updater, "_restart_gateway_if_loaded", lambda: False)
    monkeypatch.setattr(updater, "prune_old_releases", lambda *_a, **_k: [])
    monkeypatch.setattr(sys, "argv", ["update_local_mcp", "--wheel", str(wheel), "--offline"])
    return bins, current, previous, installed


def test_link_creation_failure_does_not_switch_current_or_leave_half_install(tmp_path, monkeypatch):
    bins, current, previous, _ = main_fixture(tmp_path, monkeypatch)
    original = Path.symlink_to
    def fail_second(self, target, *args, **kwargs):
        if self == bins / "gemini-web-cli":
            raise OSError("synthetic link failure")
        return original(self, target, *args, **kwargs)
    monkeypatch.setattr(Path, "symlink_to", fail_second)
    with pytest.raises((RuntimeError, OSError, SystemExit)):
        updater.main()
    assert current.resolve() == previous
    assert not os.path.lexists(bins / "gemini-web-mcp")


def test_foreign_current_pointer_is_not_replaced(tmp_path, monkeypatch):
    _, current, _, _ = main_fixture(tmp_path, monkeypatch)
    foreign = tmp_path / "other-user-runtime"
    foreign.mkdir()
    current.unlink()
    current.symlink_to(foreign)
    with pytest.raises((RuntimeError, SystemExit)):
        updater.main()
    assert current.resolve() == foreign


def test_unrelated_legacy_symlink_is_preserved(tmp_path, monkeypatch):
    bins, current, _, installed = main_fixture(tmp_path, monkeypatch)
    arbitrary = tmp_path / "gemini-web-mcp-unrelated"
    arbitrary.mkdir()
    legacy = bins / updater.LEGACY_COMMANDS[0]
    legacy.symlink_to(arbitrary / "foreign")
    updater.main()
    assert current.resolve() == installed and legacy.is_symlink()
    assert legacy.readlink() == arbitrary / "foreign"


def test_existing_optional_managed_command_must_not_become_dangling(tmp_path, monkeypatch):
    bins, current, previous, _ = main_fixture(tmp_path, monkeypatch, commands=MAIN_COMMANDS)
    optional = bins / "gemini-web-gateway"
    optional.symlink_to(current / "bin/gemini-web-gateway")
    assert optional.is_file()
    with pytest.raises((RuntimeError, SystemExit)):
        updater.main()
    assert current.resolve() == previous and optional.is_file()


def fake_ps(monkeypatch, rows):
    def inventory(args, **_kwargs):
        # Support the baseline format as well as the identity-rich replacement.
        selected = next(iter(rows)) if not callable(rows) else rows()
        if "uid" in " ".join(args) and "lstart" in " ".join(args):
            return "PID PPID UID STARTED COMMAND\n" + "\n".join(
                f"{pid} {ppid} {os.geteuid()} Mon Jan 1 10:00:00 2027 {cmd}" for pid, ppid, cmd in selected
            )
        return "PID PPID COMMAND\n" + "\n".join(f"{pid} {ppid} {cmd}" for pid, ppid, cmd in selected)
    monkeypatch.setattr(updater.subprocess, "check_output", inventory)


def test_refresh_requires_exact_managed_executable_not_suffix_match(tmp_path, monkeypatch):
    releases, old, _, current = old_releases(tmp_path)
    calls = []
    fake_ps(monkeypatch, lambda: [(4000, 1, f"python -c echo {old}/bin/gemini-web-mcp")])
    monkeypatch.setattr(updater.os, "kill", lambda pid, sig: calls.append(pid))
    monkeypatch.setattr(updater, "_touch_mcp_configs", lambda: [])
    updater._refresh_stale_mcp_processes(releases, current=current)
    assert calls == []


def test_refresh_cannot_prove_attached_host_idle_from_ps_alone(tmp_path, monkeypatch):
    releases, old, _, current = old_releases(tmp_path)
    calls = []
    fake_ps(monkeypatch, lambda: [(10, 1, "Antigravity.app"), (4000, 10, str(old / "bin/gemini-web-mcp"))])
    monkeypatch.setattr(updater.os, "kill", lambda pid, sig: calls.append(pid))
    monkeypatch.setattr(updater, "_touch_mcp_configs", lambda: [])
    updater._refresh_stale_mcp_processes(releases, current=current)
    assert calls == []


def test_refresh_rechecks_pid_identity_before_signal(tmp_path, monkeypatch):
    releases, old, _, current = old_releases(tmp_path)
    calls = []
    observations = iter([
        [(4000, 1, str(old / "bin/gemini-web-mcp"))],
        [(4000, 1, "synthetic-new-unrelated-process")],
    ])
    fake_ps(monkeypatch, lambda: next(observations))
    monkeypatch.setattr(updater.os, "kill", lambda pid, sig: calls.append(pid))
    monkeypatch.setattr(updater, "_touch_mcp_configs", lambda: [])
    updater._refresh_stale_mcp_processes(releases, current=current)
    assert calls == []


@pytest.mark.parametrize("bad", ["symlink", "hardlink", "nonempty"])
def test_install_lock_preserves_unverified_existing_files(tmp_path, bad):
    shared = tmp_path / "shared"
    shared.mkdir()
    lock = shared / "install.lock"
    foreign = tmp_path / "foreign"
    foreign.write_text("synthetic-private-lock-content")
    if bad == "symlink":
        lock.symlink_to(foreign)
    elif bad == "hardlink":
        os.link(foreign, lock)
    else:
        lock.write_text("synthetic-private-lock-content")
    with pytest.raises(updater.UpdateError):
        with updater.install_lock(shared):
            raise AssertionError("unverified lock admitted writer")
    assert lock.read_text() == "synthetic-private-lock-content"
    assert foreign.read_text() == "synthetic-private-lock-content"


def test_install_lock_is_persistent_private_and_bounded(tmp_path):
    shared = tmp_path / "shared"
    shared.mkdir()
    lock = shared / "install.lock"
    lock.touch(mode=0o644)
    before = lock.stat().st_ino
    with updater.install_lock(shared) as check:
        check()
        assert lock.stat().st_mode & 0o777 == 0o600
        with pytest.raises(updater.UpdateError, match="still owns"):
            with updater.install_lock(shared, timeout=0):
                raise AssertionError("contended lock admitted second writer")
    assert lock.stat().st_ino == before and lock.read_bytes() == b""


def test_lock_identity_replacement_is_detected_before_activation(tmp_path):
    shared = tmp_path / "shared"
    shared.mkdir()
    with updater.install_lock(shared) as check:
        old = shared / "install.lock"
        old.rename(shared / "retained-lock")
        old.touch(mode=0o600)
        with pytest.raises(updater.UpdateError, match="identity changed"):
            check()
    assert old.is_file() and (shared / "retained-lock").is_file()


def test_valid_runtime_reuse_rechecks_receipt_without_installing_again(tmp_path, monkeypatch):
    wheel = fixture_wheel(tmp_path / "gemini_mcp_server-1.0-py3-none-any.whl")
    releases = tmp_path / "releases"
    releases.mkdir()
    fake = FakeInstall(monkeypatch)
    runtime, digest = updater.install_runtime("synthetic-uv", wheel, releases, offline=True)
    receipt = (runtime / "runtime-receipt.json").read_bytes()
    fake.calls.clear()
    reused, reused_digest = updater.install_runtime("synthetic-uv", wheel, releases, offline=True)
    assert reused == runtime and reused_digest == digest
    assert (runtime / "runtime-receipt.json").read_bytes() == receipt
    assert any("src.onboarding" in args for args, _, _ in fake.calls)
    assert not any(args[:2] == ("synthetic-uv", "venv") or args[:3] == ("synthetic-uv", "pip", "install")
                   for args, _, _ in fake.calls)


def test_reuse_detects_unexpected_code_and_dependency_change(tmp_path, monkeypatch):
    wheel = fixture_wheel(tmp_path / "gemini_mcp_server-1.0-py3-none-any.whl")
    releases = tmp_path / "releases"
    releases.mkdir()
    FakeInstall(monkeypatch)
    runtime, _ = updater.install_runtime("synthetic-uv", wheel, releases, offline=True)
    site = runtime / "lib/python3.12/site-packages"
    file = site / "src/unexpected.py"
    file.write_text("synthetic extra project source")
    with pytest.raises(updater.UpdateError):
        updater.install_runtime("synthetic-uv", wheel, releases, offline=True)
    file.unlink()
    dependency = site / "unexpected_dependency.py"
    dependency.write_text("synthetic changed dependency")
    with pytest.raises(updater.UpdateError):
        updater.install_runtime("synthetic-uv", wheel, releases, offline=True)
    assert dependency.exists()


def test_receipt_detects_mutated_entrypoint_after_initial_install(tmp_path, monkeypatch):
    wheel = fixture_wheel(tmp_path / "gemini_mcp_server-1.0-py3-none-any.whl")
    releases = tmp_path / "releases"
    releases.mkdir()
    FakeInstall(monkeypatch)
    runtime, _ = updater.install_runtime("synthetic-uv", wheel, releases, offline=True)
    command = runtime / "bin/gemini-web-cli"
    command.write_text("synthetic changed command")
    with pytest.raises(updater.UpdateError):
        updater.install_runtime("synthetic-uv", wheel, releases, offline=True)
    assert command.read_text() == "synthetic changed command"


def test_private_wheel_snapshot_mutation_is_rejected_before_marker(tmp_path, monkeypatch):
    wheel = fixture_wheel(tmp_path / "gemini_mcp_server-1.0-py3-none-any.whl")
    releases = tmp_path / "releases"
    releases.mkdir()
    def mutate_snapshot(installed_wheel):
        fixture_wheel(installed_wheel, b"changed-snapshot")
    FakeInstall(monkeypatch, mutate=mutate_snapshot)
    with pytest.raises(updater.UpdateError):
        updater.install_runtime("synthetic-uv", wheel, releases, offline=True)
    assert not list(releases.iterdir())


@pytest.mark.parametrize("member", ["../foreign", "src/../alias.py", "/absolute", "src\\alias.py"])
def test_unsafe_wheel_member_is_rejected_before_uv(tmp_path, monkeypatch, member):
    wheel = fixture_wheel(tmp_path / "gemini_mcp_server-1.0-py3-none-any.whl")
    with ZipFile(wheel, "a") as archive:
        archive.writestr(member, b"synthetic unsafe member")
    releases = tmp_path / "releases"
    releases.mkdir()
    fake = FakeInstall(monkeypatch)
    with pytest.raises(updater.UpdateError):
        updater.install_runtime("synthetic-uv", wheel, releases, offline=True)
    assert not fake.calls and not list(releases.iterdir())


def test_late_activation_failure_never_runs_optional_host_maintenance(tmp_path, monkeypatch):
    bins, current, _, installed = main_fixture(tmp_path, monkeypatch)
    sync = updater._sync_directory
    calls = []

    def fail_after_pointer(path):
        if path == current.parent and current.resolve() == installed:
            raise OSError("synthetic directory fsync failure")
        return sync(path)

    monkeypatch.setattr(updater, "_sync_directory", fail_after_pointer)
    monkeypatch.setattr(updater, "_restart_gateway_if_loaded", lambda: calls.append("restart"))
    monkeypatch.setattr(updater, "prune_old_releases", lambda *_a, **_k: calls.append("prune"))
    with pytest.raises(updater.ActivationUnverified):
        updater.main()
    assert current.resolve() == installed
    assert (bins / "gemini-web-mcp").resolve() == installed / "bin/gemini-web-mcp"
    assert calls == []


def test_current_replaced_during_install_is_not_overwritten(tmp_path, monkeypatch):
    bins, current, _, installed = main_fixture(tmp_path, monkeypatch)
    competing = make_runtime(installed.parent, "c" * 64, commands=updater.COMMANDS)

    def replace_pointer(*_args, **_kwargs):
        current.unlink()
        current.symlink_to(competing, target_is_directory=True)
        return installed, updater._marker_digest(installed)

    monkeypatch.setattr(updater, "install_runtime", replace_pointer)
    with pytest.raises(updater.UpdateError):
        updater.main()
    assert current.resolve() == competing
    assert not os.path.lexists(bins / "gemini-web-mcp")


def test_standalone_update_never_creates_dangling_companion_commands(tmp_path, monkeypatch, capsys):
    bins, current, _, installed = main_fixture(tmp_path, monkeypatch, commands=MAIN_COMMANDS)
    updater.main()
    output = json.loads(capsys.readouterr().out)
    assert output["activation_verified"] is True
    assert current.resolve() == installed
    assert {path.name for path in bins.iterdir()} == set(MAIN_COMMANDS)
    assert set(output["installed_commands"]) == set(MAIN_COMMANDS)


def test_exact_legacy_link_is_cleaned_only_after_activation(tmp_path, monkeypatch, capsys):
    bins, current, _, installed = main_fixture(tmp_path, monkeypatch)
    legacy = bins / updater.LEGACY_COMMANDS[0]
    legacy.symlink_to(current / "bin" / legacy.name)
    updater.main()
    receipt = json.loads(capsys.readouterr().out)
    assert current.resolve() == installed
    assert not os.path.lexists(legacy)
    assert receipt["legacy_links_removed"] == [legacy.name]


def test_verified_orphan_retirement_does_not_touch_shared_host_configs(tmp_path, monkeypatch):
    releases, old, _, current = old_releases(tmp_path)
    calls = []
    fake_ps(monkeypatch, lambda: [(4000, 1, f"{old}/bin/python3.12 {old}/bin/gemini-web-mcp")])
    monkeypatch.setattr(updater.os, "kill", lambda pid, sig: calls.append((pid, sig)))
    monkeypatch.setattr(updater, "_touch_mcp_configs", lambda: pytest.fail("unrelated host reload must not run"))
    result = updater._refresh_stale_mcp_processes(releases, current=current)
    assert result["refreshed"] == [4000] and len(calls) == 1
    assert result["touched_configs"] == []


def test_orphan_with_descendant_is_preserved(tmp_path, monkeypatch):
    releases, old, _, current = old_releases(tmp_path)
    fake_ps(monkeypatch, lambda: [(4000, 1, str(old / "bin/gemini-web-mcp")),
                                (4001, 4000, "synthetic operation worker")])
    monkeypatch.setattr(updater.os, "kill", lambda *_args: pytest.fail("busy orphan must not be signaled"))
    result = updater._refresh_stale_mcp_processes(releases, current=current)
    assert result["skipped_busy"] == [4000]


@pytest.mark.parametrize("output", [
    "",
    "PID PPID UID STARTED COMMAND\n",
    "PID PPID UID STARTED COMMAND\nnot a valid process row",
])
def test_malformed_process_inventory_is_not_empty_evidence(tmp_path, monkeypatch, output):
    releases, old, _, current = old_releases(tmp_path)
    monkeypatch.setattr(updater.subprocess, "check_output", lambda *_a, **_k: output)
    monkeypatch.setattr(updater.os, "kill", lambda *_args: pytest.fail("no verified process identity"))
    diagnostic = {}
    assert updater.prune_old_releases(releases, current=current, keep=1, diagnostics=diagnostic) == []
    assert diagnostic["pruning_verified"] is False and old.is_dir()
    assert updater._refresh_stale_mcp_processes(releases, current=current)["process_inventory_verified"] is False


def test_prune_retains_old_runtime_referenced_by_identity_inventory(tmp_path, monkeypatch):
    releases, old, retained, current = old_releases(tmp_path)
    fake_ps(monkeypatch, lambda: [(4000, 1, f"synthetic-host {old}/bin/gemini-web-cli")])
    assert updater.prune_old_releases(releases, current=current, keep=1) == [retained.name]
    assert old.exists() and current.exists()


def test_missing_verification_receipt_after_install_blocks_activation(tmp_path, monkeypatch):
    bins, current, previous, installed = main_fixture(tmp_path, monkeypatch)
    (installed / updater._RECEIPT).unlink()
    monkeypatch.setattr(updater, "_restart_gateway_if_loaded", lambda: pytest.fail("unverified activation"))
    with pytest.raises(updater.UpdateError):
        updater.main()
    assert current.resolve() == previous
    assert not os.path.lexists(bins / "gemini-web-mcp")
