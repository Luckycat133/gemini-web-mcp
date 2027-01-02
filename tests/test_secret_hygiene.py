"""CI hygiene check: scan src/, tests/, and scripts/ for real secrets and private home paths."""

from __future__ import annotations

import os
from pathlib import Path
import re

REPO_ROOT = Path(__file__).resolve().parents[1]
SCAN_DIRS = ("src", "tests", "scripts")
MAX_SCAN_BYTES = 2 * 1024 * 1024
TEXT_SUFFIXES = frozenset({".py", ".json", ".toml", ".yaml", ".yml", ".js", ".md", ".sh", ".txt"})

_HOME_PATH_RE = re.compile(
    r"(?:/Users/(?P<mac_user>[A-Za-z0-9._-]+)|/home/(?P<linux_user>[A-Za-z0-9._-]+)|C:\\\\?Users\\\\?(?P<win_user>[A-Za-z0-9._-]+))"
)
_ALLOWED_SYNTHETIC_USERS = frozenset({
    "alice",
    "bob",
    "x",
    "user",
    "users",
    "test",
    "testuser",
    "example",
    "runner",
    "dev",
    "me",
    "name",
    "yourname",
    "username",
    "someone",
    "demo",
    "ci",
    "root",
    "admin",
})

_SECRET_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("real_google_api_key", re.compile(r"\bAIza[0-9A-Za-z_-]{35}\b")),
    ("real_github_pat", re.compile(r"\bghp_[0-9A-Za-z]{36}\b")),
    ("real_aws_access_key", re.compile(r"\bAKIA[0-9A-Z]{16}\b")),
    ("real_slack_token", re.compile(r"\bxox[baprs]-[0-9A-Za-z-]{16,}\b")),
    ("real_pem_private_key", re.compile(r"-----BEGIN (?:RSA |EC |OPENSSH |DSA )?PRIVATE KEY-----")),
    ("real_gemini_psid_cookie", re.compile(r"__Secure-1PSID\s*[:=]\s*[\"']?g\.a000[0-9A-Za-z._-]{30,}")),
    ("real_gemini_psidts_cookie", re.compile(r"__Secure-1PSIDTS\s*[:=]\s*[\"']?sidts-[0-9A-Za-z._-]{30,}")),
)


def _read_regular_file_bounded(path: Path) -> str | None:
    """Open with O_NOFOLLOW and bounded read; skip symlinks and binary files."""
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(path, flags)
    except OSError:
        return None
    try:
        st = os.fstat(fd)
        if st.st_size > MAX_SCAN_BYTES:
            return None
        with os.fdopen(fd, "rb") as handle:
            fd = -1
            raw = handle.read(MAX_SCAN_BYTES)
        if b"\x00" in raw:
            return None
        return raw.decode("utf-8", errors="ignore")
    finally:
        if fd >= 0:
            os.close(fd)


def scan_repository_for_leaks(root: Path = REPO_ROOT) -> list[str]:
    findings: list[str] = []
    for dirname in SCAN_DIRS:
        base = root / dirname
        if not base.is_dir():
            continue
        for path in sorted(base.rglob("*")):
            if "__pycache__" in path.parts or path.is_symlink() or not path.is_file():
                continue
            if path.suffix.lower() not in TEXT_SUFFIXES:
                continue
            rel = path.relative_to(root).as_posix()
            if rel == "tests/test_secret_hygiene.py":
                continue
            content = _read_regular_file_bounded(path)
            if content is None:
                continue
            for lineno, line in enumerate(content.splitlines(), start=1):
                for match in _HOME_PATH_RE.finditer(line):
                    user = (match.group("mac_user") or match.group("linux_user") or match.group("win_user") or "").lower()
                    if user and user not in _ALLOWED_SYNTHETIC_USERS:
                        findings.append(f"{rel}:{lineno}: private_home_path ({match.group(0)})")
                for rule_name, pattern in _SECRET_PATTERNS:
                    if pattern.search(line):
                        findings.append(f"{rel}:{lineno}: {rule_name}")
    return findings


def test_no_secrets_or_private_home_paths_in_repository() -> None:
    findings = scan_repository_for_leaks(REPO_ROOT)
    assert findings == [], "Secret / private-path hygiene violations:\n" + "\n".join(findings)


def test_secret_hygiene_scanner_detects_real_leaks_and_allows_placeholders(tmp_path: Path) -> None:
    src_dir = tmp_path / "src"
    src_dir.mkdir()
    (src_dir / "clean.py").write_text('PATH = "/Users/alice/demo"\nCOOKIE = "__Secure-1PSID=synthetic"\n', encoding="utf-8")
    assert scan_repository_for_leaks(tmp_path) == []

    (src_dir / "leaky.py").write_text(
        'HOME = "/Users/realperson99/secret"\n'
        'COOKIE = "__Secure-1PSID=g.a000ABCDEFGHIJKLMNOPQRSTUVWXYZ1234567890"\n',
        encoding="utf-8",
    )
    leaks = scan_repository_for_leaks(tmp_path)
    assert any("private_home_path" in item for item in leaks)
    assert any("real_gemini_psid_cookie" in item for item in leaks)
