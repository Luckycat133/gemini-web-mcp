"""Two-pass redacted protocol-drift capture (HAR / WIZ / Chrome CDP) for gemini-web-cli."""

from __future__ import annotations

import json
import os
from pathlib import Path
import re
from typing import Any
from urllib.parse import parse_qs, quote, urlsplit
from urllib.request import urlopen

from .cli_contract import CliUsageError

_EMAIL_RE = re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")
_HOME_PATH_RE = re.compile(r"(?:/Users/[^/\s\"'\\]+|/home/[^/\s\"'\\]+|C:\\Users\\[^\\\s\"']+)")
_SENSITIVE_HEADER_NAMES = frozenset({"cookie", "set-cookie", "authorization", "x-goog-api-key", "x-goog-authuser"})
_SENSITIVE_QUERY_KEYS = frozenset({"at", "snlm0e", "key", "token", "access_token", "auth", "sid", "psid"})
_COOKIE_TOKEN_RE = re.compile(r"(__Secure-1PSID(?:TS|CC)?|SNlM0e|SAPISID|SIDCC)=([^;\s\"'&]+)")
_WIZ_ASSIGN_RE = re.compile(r"window\.WIZ_global_data\s*=\s*(\{.*?\});", re.DOTALL)
_SENSITIVE_WIZ_KEYS = frozenset({"SNlM0e", "oPEP7c", "S06Grb", "FdrFJe", "cfb2h_secret"})
_MAX_CAPTURE_READ_BYTES = 20 * 1024 * 1024
_MAX_CDP_JSON_BYTES = 2 * 1024 * 1024


def _core_redact(text: str, known_secrets: tuple[str, ...] | list[str] = ()) -> str:
    try:
        from gemini_web_core.infrastructure.redaction import redact_text  # type: ignore[import-not-found]

        return str(redact_text(text, known_secrets=tuple(known_secrets)))
    except Exception:
        return text


class TwoPassRedactor:
    """Collect secrets across an entire capture (pass 1) then scrub retroactively (pass 2)."""

    def __init__(self) -> None:
        self._secrets: list[str] = []
        self._seen: set[str] = set()

    def register(self, value: str) -> None:
        cleaned = value.strip()
        if len(cleaned) < 6 or cleaned in self._seen:
            return
        self._seen.add(cleaned)
        self._secrets.append(cleaned)

    @property
    def secret_count(self) -> int:
        return len(self._secrets)

    def collect_from_text(self, text: str) -> None:
        for _name, val in _COOKIE_TOKEN_RE.findall(text):
            self.register(val)

    def collect_from_headers(self, headers: list[dict[str, Any]]) -> None:
        for item in headers:
            if not isinstance(item, dict):
                continue
            name = str(item.get("name") or "").strip().lower()
            value = str(item.get("value") or "")
            if name in {"cookie", "set-cookie"}:
                for segment in value.split(";"):
                    if "=" in segment:
                        _, cookie_val = segment.split("=", 1)
                        self.register(cookie_val)
            elif name in _SENSITIVE_HEADER_NAMES and value:
                self.register(value)
                parts = value.split(None, 1)
                if len(parts) == 2:
                    self.register(parts[1])

    def collect_from_url(self, url: str) -> None:
        parsed = urlsplit(url)
        for key, values in parse_qs(parsed.query, keep_blank_values=False).items():
            if key.lower() in _SENSITIVE_QUERY_KEYS:
                for val in values:
                    self.register(val)

    def scrub_cookie_header(self, raw_value: str) -> str:
        kept: list[str] = []
        for segment in raw_value.split(";"):
            part = segment.strip()
            if not part:
                continue
            if "=" in part:
                cname, _ = part.split("=", 1)
                kept.append(f"{cname.strip()}=[REDACTED]")
            else:
                kept.append(part)
        return "; ".join(kept)

    def scrub_text(self, text: str) -> str:
        result = _core_redact(text, self._secrets)
        for idx, secret in enumerate(sorted(self._secrets, key=len, reverse=True), start=1):
            placeholder = f"[REDACTED_SECRET_{idx}]"
            for variant in (secret, quote(secret, safe=""), json.dumps(secret)[1:-1]):
                if variant and variant in result:
                    result = result.replace(variant, placeholder)
        result = _COOKIE_TOKEN_RE.sub(lambda m: f"{m.group(1)}=[REDACTED]", result)
        result = _EMAIL_RE.sub("[REDACTED_EMAIL]", result)
        return _HOME_PATH_RE.sub("[REDACTED_HOME]", result)

    def scrub_object(self, value: Any) -> Any:
        if isinstance(value, str):
            return self.scrub_text(value)
        if isinstance(value, list):
            return [self.scrub_object(item) for item in value]
        if isinstance(value, dict):
            return {str(k): self.scrub_object(v) for k, v in value.items()}
        return value

    def contains_unredacted_secret(self, text: str) -> bool:
        return any(secret in text for secret in self._secrets)


def _read_bounded_text(path: Path) -> str:
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(path, flags)
    except OSError as exc:
        raise CliUsageError(f"Cannot safely open {path}: {exc}", error_kind="misuse", exit_code=2) from exc
    try:
        st = os.fstat(fd)
        if st.st_size > _MAX_CAPTURE_READ_BYTES:
            raise CliUsageError(
                f"Capture file exceeds {_MAX_CAPTURE_READ_BYTES} bytes limit.",
                error_kind="misuse",
                exit_code=2,
            )
        with os.fdopen(fd, "rb") as handle:
            fd = -1
            return handle.read(_MAX_CAPTURE_READ_BYTES + 1).decode("utf-8", errors="replace")
    finally:
        if fd >= 0:
            os.close(fd)


def _extract_known_core_protocol() -> tuple[str | None, set[str]]:
    expected_bl: str | None = None
    known_rpcs: set[str] = set()
    try:
        from gemini_web_core.services import process_session_protocol

        expected_bl = getattr(process_session_protocol, "_DEFAULT_BUILD_LABEL", None)
    except Exception:
        pass
    try:
        from gemini_web_core import constants as core_constants

        for attr in dir(core_constants):
            val = getattr(core_constants, attr, None)
            if isinstance(val, str) and re.fullmatch(r"[A-Za-z0-9]{4,8}", val) and attr.isupper():
                known_rpcs.add(val)
        rpc_enum = getattr(core_constants, "RPC", None)
        if rpc_enum is not None:
            for member in rpc_enum:
                mval = getattr(member, "value", None)
                if isinstance(mval, str) and re.fullmatch(r"[A-Za-z0-9]{4,8}", mval):
                    known_rpcs.add(mval)
    except Exception:
        pass
    try:
        from gemini_web_core.infrastructure import rpc_contracts

        registry = getattr(rpc_contracts, "RPC_CONTRACTS", None)
        if isinstance(registry, dict):
            for spec in registry.values():
                rpc_id = getattr(spec, "rpc_id", None)
                if isinstance(rpc_id, str) and rpc_id:
                    known_rpcs.add(rpc_id)
    except Exception:
        pass
    try:
        from gemini_webapi.constants import GRPC

        for member in GRPC:
            if isinstance(member.value, str):
                known_rpcs.add(member.value)
    except Exception:
        pass
    return expected_bl, known_rpcs


def _wiz_value_free_shape(wiz: dict[str, Any]) -> dict[str, str]:
    shape: dict[str, str] = {}
    for key in sorted(wiz.keys()):
        val = wiz[key]
        if key in _SENSITIVE_WIZ_KEYS:
            shape[str(key)] = "redacted"
        else:
            shape[str(key)] = type(val).__name__
    return shape


def _core_drift_canary_shape(wiz: dict[str, Any]) -> dict[str, Any] | None:
    try:
        from gemini_web_core.infrastructure.drift_canary import shape_of

        sanitized = {k: (None if k in _SENSITIVE_WIZ_KEYS else v) for k, v in wiz.items()}
        result = shape_of(sanitized)
        return result if isinstance(result, dict) else None
    except Exception:
        return None


def _parse_har_capture(har_path: Path, redactor: TwoPassRedactor) -> dict[str, Any]:
    raw_text = _read_bounded_text(har_path)
    try:
        payload = json.loads(raw_text)
    except json.JSONDecodeError as exc:
        raise CliUsageError(f"Invalid HAR JSON in {har_path}: {exc}", error_kind="misuse", exit_code=2) from exc
    entries = payload.get("log", {}).get("entries", []) if isinstance(payload, dict) else []
    if not isinstance(entries, list):
        raise CliUsageError("HAR payload is missing log.entries list.", error_kind="misuse", exit_code=2)

    # Pass 1: collect all secrets across all entries before emitting scrubbed output.
    observed_rpcs: set[str] = set()
    observed_build_labels: list[str] = []
    endpoints: set[str] = set()
    raw_summaries: list[dict[str, Any]] = []
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        raw_req = entry.get("request")
        req: dict[str, Any] = raw_req if isinstance(raw_req, dict) else {}
        raw_resp = entry.get("response")
        resp: dict[str, Any] = raw_resp if isinstance(raw_resp, dict) else {}
        url = str(req.get("url") or "")
        redactor.collect_from_url(url)
        raw_req_headers = req.get("headers")
        req_headers: list[dict[str, Any]] = [h for h in raw_req_headers if isinstance(h, dict)] if isinstance(raw_req_headers, list) else []
        raw_resp_headers = resp.get("headers")
        resp_headers: list[dict[str, Any]] = [h for h in raw_resp_headers if isinstance(h, dict)] if isinstance(raw_resp_headers, list) else []
        redactor.collect_from_headers(req_headers)
        redactor.collect_from_headers(resp_headers)
        raw_post = req.get("postData")
        post_text = str(raw_post.get("text") or "") if isinstance(raw_post, dict) else ""
        if post_text:
            redactor.collect_from_text(post_text)
        parsed = urlsplit(url)
        query = parse_qs(parsed.query, keep_blank_values=False)
        for rpc_group in query.get("rpcids", []):
            for rpc_id in rpc_group.split(","):
                if rpc_id.strip():
                    observed_rpcs.add(rpc_id.strip())
        for bl in query.get("bl", []):
            if bl.strip() and bl.strip() not in observed_build_labels:
                observed_build_labels.append(bl.strip())
        if parsed.netloc:
            endpoints.add(f"{parsed.scheme}://{parsed.netloc}{parsed.path}")
        raw_summaries.append({
            "method": str(req.get("method") or "GET"),
            "url": url,
            "status": resp.get("status"),
            "request_headers": [
                {
                    "name": str(h.get("name") or ""),
                    "value": (
                        redactor.scrub_cookie_header(str(h.get("value") or ""))
                        if str(h.get("name") or "").strip().lower() in {"cookie", "set-cookie"}
                        else ("[REDACTED]" if str(h.get("name") or "").strip().lower() in _SENSITIVE_HEADER_NAMES else str(h.get("value") or ""))
                    ),
                }
                for h in req_headers
                if isinstance(h, dict)
            ],
        })

    # Pass 2: retroactively scrub every captured entry using all collected secrets.
    scrubbed_entries = redactor.scrub_object(raw_summaries)
    return {
        "source": "har",
        "entry_count": len(scrubbed_entries),
        "observed_build_label": observed_build_labels[0] if observed_build_labels else None,
        "observed_rpcs": sorted(observed_rpcs),
        "endpoints": sorted(redactor.scrub_text(ep) for ep in endpoints),
        "entries": scrubbed_entries,
        "wiz_shape": None,
    }


def _parse_wiz_capture(wiz_path: Path, redactor: TwoPassRedactor) -> dict[str, Any]:
    raw_text = _read_bounded_text(wiz_path)
    wiz_obj: dict[str, Any] | None = None
    try:
        parsed = json.loads(raw_text)
        if isinstance(parsed, dict):
            wiz_obj = parsed
    except json.JSONDecodeError:
        match = _WIZ_ASSIGN_RE.search(raw_text)
        if match:
            try:
                parsed = json.loads(match.group(1))
                if isinstance(parsed, dict):
                    wiz_obj = parsed
            except json.JSONDecodeError:
                wiz_obj = None
    if wiz_obj is None:
        raise CliUsageError(f"Could not extract WIZ_global_data JSON from {wiz_path}.", error_kind="misuse", exit_code=2)
    for key in _SENSITIVE_WIZ_KEYS:
        val = wiz_obj.get(key)
        if isinstance(val, str):
            redactor.register(val)
    redactor.collect_from_text(raw_text)
    build_label = wiz_obj.get("cfb2h") if isinstance(wiz_obj.get("cfb2h"), str) else None
    return {
        "source": "wiz_file",
        "entry_count": 0,
        "observed_build_label": build_label,
        "observed_rpcs": [],
        "endpoints": [],
        "entries": [],
        "wiz_shape": _wiz_value_free_shape(wiz_obj),
        "wiz_drift_shape": _core_drift_canary_shape(wiz_obj),
    }


def _capture_from_cdp(cdp_url: str, redactor: TwoPassRedactor, *, timeout: float = 10.0) -> dict[str, Any]:
    base = cdp_url.rstrip("/")
    if not base.startswith(("http://", "https://")):
        raise CliUsageError("--cdp-url must start with http:// or https://.", error_kind="misuse", exit_code=2)
    list_url = base if base.endswith("/json") else f"{base}/json"
    with urlopen(list_url, timeout=timeout) as resp:  # noqa: S310
        raw_bytes = resp.read(_MAX_CDP_JSON_BYTES + 1)
    if len(raw_bytes) > _MAX_CDP_JSON_BYTES:
        raise ConnectionError(f"CDP /json target list exceeded {_MAX_CDP_JSON_BYTES} bytes.")
    targets = json.loads(raw_bytes.decode("utf-8"))
    if not isinstance(targets, list):
        raise ConnectionError("Unexpected CDP /json target payload.")

    def _is_gemini_url(candidate: str) -> bool:
        host = (urlsplit(candidate).hostname or "").lower()
        return host == "gemini.google.com" or host.endswith(".gemini.google.com")

    gemini_targets = [t for t in targets if isinstance(t, dict) and _is_gemini_url(str(t.get("url") or ""))]
    for target in gemini_targets:
        redactor.collect_from_url(str(target.get("url") or ""))
    endpoints = sorted({redactor.scrub_text(str(t.get("url") or "")) for t in gemini_targets})
    return {
        "source": "cdp",
        "entry_count": len(gemini_targets),
        "observed_build_label": None,
        "observed_rpcs": [],
        "endpoints": endpoints,
        "entries": [
            {"id": str(t.get("id") or ""), "type": str(t.get("type") or ""), "url": redactor.scrub_text(str(t.get("url") or ""))}
            for t in gemini_targets
        ],
        "wiz_shape": None,
    }


def write_scrubbed_capture(output_path: Path, payload: dict[str, Any], redactor: TwoPassRedactor) -> None:
    """Write 0o600 O_NOFOLLOW scrubbed JSON after verifying no collected secrets survived."""
    serialized = json.dumps(payload, ensure_ascii=False, indent=2) + "\n"
    if redactor.contains_unredacted_secret(serialized):
        raise CliUsageError(
            "Refused to write drift capture because an unredacted secret remained in output.",
            error_kind="secret_in_output", exit_code=1, code="SECRET_IN_OUTPUT",
        )
    output_path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(output_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_NOFOLLOW", 0), 0o600)
    try:
        try:
            os.fchmod(fd, 0o600)
        except OSError:
            pass
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            fd = -1
            handle.write(serialized)
    finally:
        if fd >= 0:
            os.close(fd)


def run_capture_drift(
    *,
    har_path: str | None = None,
    wiz_file: str | None = None,
    cdp_url: str | None = None,
    output_path: str | None = None,
) -> dict[str, Any]:
    """Capture/analyze Gemini Web protocol metadata with 2-pass redaction and core drift diff."""
    sources = [bool(har_path), bool(wiz_file), bool(cdp_url)]
    if sum(sources) > 1:
        raise CliUsageError("Specify at most one of --har, --wiz-file, or --cdp-url.", error_kind="misuse", exit_code=2)

    redactor = TwoPassRedactor()
    if har_path:
        captured = _parse_har_capture(Path(har_path).expanduser(), redactor)
    elif wiz_file:
        captured = _parse_wiz_capture(Path(wiz_file).expanduser(), redactor)
    else:
        url = (cdp_url or os.environ.get("GEMINI_CHROME_CDP_URL") or "http://127.0.0.1:9222").strip()
        captured = _capture_from_cdp(url, redactor)

    expected_bl, known_rpcs = _extract_known_core_protocol()
    observed_bl = captured.get("observed_build_label")
    observed_rpcs = list(captured.get("observed_rpcs") or [])
    unknown_rpcs = sorted(rpc for rpc in observed_rpcs if rpc not in known_rpcs)
    matched_rpcs = sorted(rpc for rpc in observed_rpcs if rpc in known_rpcs)

    report: dict[str, Any] = {
        "source": captured["source"],
        "entry_count": captured["entry_count"],
        "expected_build_label": expected_bl,
        "observed_build_label": observed_bl,
        "build_label_drifted": bool(observed_bl and expected_bl and observed_bl != expected_bl),
        "known_rpcs": matched_rpcs,
        "unknown_rpcs": unknown_rpcs,
        "endpoints": captured["endpoints"],
        "entries": captured["entries"],
        "wiz_key_count": len(captured["wiz_shape"]) if isinstance(captured["wiz_shape"], dict) else 0,
        "wiz_shape": captured["wiz_shape"],
        "wiz_drift_shape": captured.get("wiz_drift_shape"),
        "redacted_secret_count": redactor.secret_count,
    }
    report = redactor.scrub_object(report)
    if redactor.contains_unredacted_secret(json.dumps(report, ensure_ascii=False)):
        raise CliUsageError(
            "Unredacted secret detected in drift capture payload.",
            error_kind="secret_in_output",
            exit_code=1,
            code="SECRET_IN_OUTPUT",
        )

    written_path: str | None = None
    if output_path:
        dest = Path(output_path).expanduser()
        write_scrubbed_capture(dest, report, redactor)
        written_path = str(dest)

    return {
        "ok": True,
        "command": "capture-drift",
        "tool": None,
        "data": {**report, "output_path": written_path},
        "text": None,
        "error": None,
    }
