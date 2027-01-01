"""Project completed MCP account replies onto the CLI's JSON result envelope.

Account handlers return either typed domain metadata, or legacy JSON for
specific catalogs. A tool's transport success is not evidence of business
success. Never fall back from malformed or contradictory metadata to prose.
"""
from __future__ import annotations

import base64
import json
import math
from dataclasses import dataclass, field
from typing import Any

from .mcp_sdk import CallToolResult, ImageContent, InputRequiredResult, TextContent
from ..domain import OperationState


class InvalidCLIResult(ValueError):
    """A completed reply could not be attributed to one consistent result."""


def strict_json_loads(text: str) -> Any:
    """Do not silently choose the last duplicate key or accept nonfinite JSON."""
    def object_pairs(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        result: dict[str, Any] = {}
        for key, value in pairs:
            if key in result:
                raise ValueError("Duplicate JSON object key.")
            result[key] = value
        return result

    def finite_float(value: str) -> float:
        parsed = float(value)
        if not math.isfinite(parsed):
            raise ValueError("Nonfinite JSON number.")
        return parsed

    def reject_constant(_value: str) -> Any:
        raise ValueError("Nonfinite JSON number.")

    return json.loads(text, object_pairs_hook=object_pairs, parse_float=finite_float, parse_constant=reject_constant)


def _canonical(value: Any) -> str:
    # JSON equality is type-sensitive (unlike Python's True == 1).
    encoded = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)
    encoded.encode("utf-8", errors="strict")
    return encoded


def _agree(left: Any, right: Any) -> bool:
    return _canonical(left) == _canonical(right)


@dataclass
class CLIResult:
    ok: bool
    data: Any = None
    texts: list[str] = field(default_factory=list)
    error: dict[str, Any] | None = None
    meta: dict[str, Any] | None = None
    warnings: list[dict[str, Any]] = field(default_factory=list)
    images: list[dict[str, Any]] = field(default_factory=list)

    def envelope(self, command: str, tool: str) -> dict[str, Any]:
        output = {
            "ok": self.ok, "command": command, "tool": tool, "data": self.data,
            "text": "\n\n".join(self.texts) if self.texts else None, "error": self.error,
            "meta": self.meta, "warnings": self.warnings,
        }
        if self.images:
            output["images"] = self.images
        return output

    def warn(self, code: str, message: str) -> None:
        self.warnings.append({"code": code, "message": message})


def _unverified() -> CLIResult:
    return CLIResult(False, error={
        "code": "CLI_RESULT_UNVERIFIED",
        "message": "Tool response could not be verified. Check the existing account or operation state before retrying.",
    })


def _tool_failure(data: Any = None, texts: list[str] | None = None) -> CLIResult:
    return CLIResult(False, data=data, texts=texts or [], error={
        "code": "TOOL_ERROR",
        "message": "Tool did not verify success. Check the existing account or operation state before retrying.",
    })


def _typed_projection(payload: dict[str, Any], *, is_error: bool, texts: list[str]) -> CLIResult:
    ok = payload.get("ok")
    error = payload.get("error")
    meta = payload.get("meta")
    warnings = payload.get("warnings", [])
    if type(ok) is not bool or (is_error and ok):
        raise InvalidCLIResult()
    if ok and error is not None:
        raise InvalidCLIResult()
    if not ok and (not isinstance(error, dict) or not isinstance(error.get("code"), str)
                   or not error["code"] or not isinstance(error.get("message"), str) or not error["message"]):
        raise InvalidCLIResult()
    if meta is not None:
        if not isinstance(meta, dict):
            raise InvalidCLIResult()
        state = meta.get("operation_state")
        if state is not None:
            failed = {OperationState.FAILED.value, OperationState.TIMED_OUT.value,
                      OperationState.CANCELLED.value, OperationState.UNAVAILABLE.value}
            if not isinstance(state, str) or state not in {item.value for item in OperationState} or (state in failed) == ok:
                raise InvalidCLIResult()
    if not isinstance(warnings, list) or not all(isinstance(row, dict) for row in warnings):
        raise InvalidCLIResult()
    if ok and texts and texts[0].lstrip().startswith("❌"):
        raise InvalidCLIResult()
    # A local CLI cannot emit non-JSON numbers or objects as receipts.
    _canonical(payload)
    return CLIResult(ok, payload.get("data"), texts, error, meta, list(warnings))


def _normalized_content_block(block: dict[str, Any]) -> dict[str, Any]:
    # SDK minors differ in whether optional top-level fields are omitted or null.
    return {key: value for key, value in block.items()
            if key != "_meta" and not (key == "annotations" and value is None)}


def _domain_value(meta: Any) -> dict[str, Any] | None:
    if meta is None:
        return None
    if not isinstance(meta, dict):
        raise InvalidCLIResult()
    if "domain_result" not in meta:
        return None
    value = meta["domain_result"]
    if not isinstance(value, dict):
        raise InvalidCLIResult()
    return value


def _unique_domain(values: list[dict[str, Any]]) -> dict[str, Any] | None:
    if len(values) > 1:
        raise InvalidCLIResult()
    return values[0] if values else None


def _structured_payload(result: CallToolResult) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    structured = result.structured_content
    if structured is None:
        return None, None
    if not isinstance(structured, dict):
        raise InvalidCLIResult()
    if "result" not in structured:
        return structured, None
    if set(structured) != {"result"} or not isinstance(structured["result"], list):
        raise InvalidCLIResult()
    mirrored = structured["result"]
    if len(mirrored) != len(result.content):
        raise InvalidCLIResult()
    domains = []
    for decoded, candidate in zip(result.content, mirrored, strict=True):
        if not isinstance(candidate, dict) or not _agree(
            _normalized_content_block(decoded.model_dump(by_alias=True)),
            _normalized_content_block(candidate),
        ):
            raise InvalidCLIResult()
        value = _domain_value(candidate.get("_meta"))
        if value is not None:
            domains.append(value)
    # The content wrapper is only a serialization of result.content. Some
    # SDK versions retain optional metadata on just one mirror; accept that
    # evidence, but never select between two conflicting typed payloads.
    return None, _unique_domain(domains)


def _domain_metadata(result: CallToolResult) -> dict[str, Any] | None:
    selected = []
    for item in result.content:
        value = _domain_value(item.meta)
        if value is not None:
            selected.append(value)
    return _unique_domain(selected)


def _legacy_json(texts: list[str]) -> dict[str, Any] | None:
    candidates = []
    for text in texts:
        candidate = text.lstrip()
        if not candidate.startswith(("{", "[")):
            continue
        value = strict_json_loads(candidate)
        if not isinstance(value, dict):
            raise InvalidCLIResult()
        candidates.append(value)
    if len(candidates) > 1:
        raise InvalidCLIResult()
    return candidates[0] if candidates else None


def _legacy_projection(payload: dict[str, Any], *, is_error: bool, texts: list[str], allow_implicit_catalog: bool) -> CLIResult:
    _canonical(payload)
    if is_error:
        # Raw transport diagnostics are not account receipts.
        return _tool_failure()
    if "ok" in payload:
        ok = payload["ok"]
        if type(ok) is not bool or (ok and payload.get("error") is not None):
            raise InvalidCLIResult()
        # Legacy flat JSON includes important sibling fields (ID, read-back
        # status, diagnostics, pagination). Preserve those as the data object.
        data = payload if "data" not in payload or set(payload) - {"ok", "data", "error"} else payload["data"]
        if not ok:
            return _tool_failure(data, texts)
        if texts and texts[0].lstrip().startswith("❌"):
            raise InvalidCLIResult()
        return CLIResult(True, data, texts)
    # A legacy catalog can have no explicit success field, but must at least
    # return its machine-readable items. Other prose or arbitrary objects are
    # not evidence and may hide a failed write.
    if payload.get("error") is not None:
        return _tool_failure()
    if allow_implicit_catalog and isinstance(payload.get("items"), list):
        return CLIResult(True, payload, texts)
    raise InvalidCLIResult()


def _stale_browser_frame_images(projected: CLIResult, images: list[ImageContent]) -> list[dict[str, Any]]:
    """A verified new frame on a stale-input failure is safe observation evidence."""
    from ..services.browser_frame_storage import MAX_INLINE_FRAME_BYTES, verify_browser_frame

    data, meta = projected.data, projected.meta
    if (projected.ok or not isinstance(data, dict) or data.get("state") != "frame_changed"
            or not isinstance(meta, dict) or meta.get("verification_status") != "browser_frame_changed"
            or not isinstance(projected.error, dict) or projected.error.get("code") != "VERIFICATION_FAILED"
            or len(images) != 1 or data.get("input_sent") is not False):
        return []
    artifacts = data.get("artifacts")
    if not isinstance(artifacts, list) or len(artifacts) != 1 or not isinstance(artifacts[0], dict):
        return []
    artifact = artifacts[0]
    verification = artifact.get("verification")
    if (artifact.get("kind") != "image" or artifact.get("state") != "local"
            or artifact.get("mime_type") != "image/png" or artifact.get("source_chat_id") not in (None, data.get("chat_id"))
            or not isinstance(verification, dict) or verification.get("status") != "verified"):
        return []
    details, size = verification.get("details"), artifact.get("size_bytes")
    image = images[0]
    if (not isinstance(details, dict) or details.get("sha256") != data.get("frame_sha256")
            or type(size) is not int or not 0 < size <= MAX_INLINE_FRAME_BYTES or image.mime_type != "image/png"
            or len(image.data) > ((MAX_INLINE_FRAME_BYTES + 2) // 3) * 4):
        return []
    try:
        raw = base64.b64decode(image.data, validate=True)
        width, height = artifact.get("width"), artifact.get("height")
        dimensions = None
        if width is not None or height is not None:
            if type(width) is not int or type(height) is not int:
                return []
            dimensions = (width, height)
        frame = verify_browser_frame(raw, dimensions=dimensions, maximum=MAX_INLINE_FRAME_BYTES)
        if len(raw) != size or frame.sha256 != data.get("frame_sha256"):
            return []
    except (ValueError, OSError, ImportError, TypeError):
        return []
    return [image.model_dump(by_alias=True, exclude_none=True)]


def project_cli_result(
    result: CallToolResult | InputRequiredResult, *, include_images: bool = False, allow_implicit_catalog: bool = False,
) -> CLIResult:
    if isinstance(result, InputRequiredResult) or result.result_type == "input_required":
        return CLIResult(False, error={
            "code": "CLI_INPUT_REQUIRED",
            "message": "Tool requested interactive input; this one-shot CLI cannot complete it. Check existing state before retrying.",
        })
    if not isinstance(result, CallToolResult) or result.result_type != "complete":
        return _unverified()
    try:
        texts = [item.text for item in result.content if isinstance(item, TextContent)]
        structured, mirrored = _structured_payload(result)
        typed = _domain_metadata(result)
        if typed is not None and mirrored is not None and not _agree(typed, mirrored):
            raise InvalidCLIResult()
        if typed is None:
            typed = mirrored
        if structured is not None and "domain_result" in structured:
            direct = structured["domain_result"]
            if set(structured) != {"domain_result"} or not isinstance(direct, dict):
                raise InvalidCLIResult()
            if typed is not None and not _agree(typed, direct):
                raise InvalidCLIResult()
            typed = direct
            structured = None
        if typed is not None:
            if structured is not None and not _agree(typed, structured):
                raise InvalidCLIResult()
            projected = _typed_projection(typed, is_error=result.is_error, texts=texts)
        elif result.is_error or (texts and texts[0].lstrip().startswith("❌")):
            projected = _tool_failure()
        else:
            legacy = _legacy_json(texts)
            if structured is not None and legacy is not None and not _agree(structured, legacy):
                raise InvalidCLIResult()
            payload = structured if structured is not None else legacy
            if payload is None:
                raise InvalidCLIResult()
            # A direct domain-shaped reply is supported by older transports.
            if "meta" in payload or "warnings" in payload:
                projected = _typed_projection(payload, is_error=result.is_error, texts=texts)
            else:
                projected = _legacy_projection(payload, is_error=result.is_error, texts=texts,
                                               allow_implicit_catalog=allow_implicit_catalog)
        if include_images:
            images = [item for item in result.content if isinstance(item, ImageContent)]
            if projected.ok:
                projected.images = [item.model_dump(by_alias=True, exclude_none=True) for item in images]
            elif typed is not None:
                projected.images = _stale_browser_frame_images(projected, images)
        return projected
    except (InvalidCLIResult, TypeError, ValueError, OverflowError, RecursionError):
        # No raw output or exception details on an ambiguous/unverified path.
        return _unverified()
