"""Public onboarding client for verified Gemini Web MCP installation paths.

The default preflight launches the function stdio server and verifies its
typed blank-prompt rejection without reading credentials. Live chat and image examples
are separately opt-in and keep requested/effective/observed backend evidence
distinct.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import hashlib
import io
import re
import stat
import warnings
import os
import shutil
import sys
import tempfile
import time
from collections.abc import AsyncIterator, Mapping, Sequence
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from mcp import Client, StdioServerParameters, stdio_client
from mcp_types import CallToolResult
from .surfaces.catalogs import FUNCTION_TOOLS
from .verification import VERIFICATION_ENV, VERIFICATION_SERVER_NAME, offline_environment


COOKIE_ENVIRONMENT_NAMES = ("GEMINI_PSID", "GEMINI_PSIDTS", "GEMINI_PSIDCC")
PREFLIGHT_TIMEOUT_SECONDS = 45
LIVE_TIMEOUT_SECONDS = 720
MAX_IMAGE_BYTES = 64 * 1024 * 1024
MAX_IMAGE_PIXELS = 64_000_000
MAX_IMAGE_DECODE_PIXELS = 128_000_000
MAX_OUTPUT_ENTRIES = 10000
_ACTIVE_OPERATIONS = {"accepted", "queued", "running", "partial"}
_FAILED_OPERATIONS = {"failed", "cancelled", "timed_out", "unavailable"}
_DEFAULT_IMAGE_MODELS = {"helium", "hydrogen", "flash", "fast", "gemini-4-helium", "gemini-4-hydrogen", "氦", "氢"}


class OnboardingError(RuntimeError):
    """A public onboarding check could not prove its promised result."""


def _resolve_server_command(command: str | None = None) -> str:
    if command:
        candidate = Path(command)
        if candidate.parent != Path("."):
            if not candidate.is_file():
                raise OnboardingError(f"MCP server command does not exist: {candidate}")
            return str(candidate.resolve())
        resolved = shutil.which(command)
        if resolved:
            return resolved
        raise OnboardingError(f"Cannot locate MCP server command {command!r}")

    beside_python = Path(sys.executable).parent / "gemini-web-mcp"
    if beside_python.is_file():
        return str(beside_python)
    resolved = shutil.which("gemini-web-mcp")
    if resolved:
        return resolved
    raise OnboardingError("Cannot locate the installed gemini-web-mcp entrypoint")


def _server_environment(
    *, profile: str, allow_live_account: bool, state_directory: Path | None = None,
) -> dict[str, str]:
    if not allow_live_account:
        return offline_environment(profile=profile, state_directory=state_directory)
    # Explicit live examples retain the user's selected authentication
    # environment. Never inherit a verification-only marker into live work.
    environment = os.environ.copy()
    for name in ("PYTHONPATH", "PYTHONHOME", "PYTHONUSERBASE", VERIFICATION_ENV):
        environment.pop(name, None)
    environment["GEMINI_TOOLS"] = profile
    return environment


@asynccontextmanager
async def _installed_client(
    *, profile: str, allow_live_account: bool, server_command: str | None = None,
) -> AsyncIterator[Client]:
    executable = _resolve_server_command(server_command)
    with tempfile.TemporaryDirectory(prefix="gemini-onboarding-") as directory:
        cwd = Path(directory)
        environment = _server_environment(
            profile=profile, allow_live_account=allow_live_account, state_directory=cwd,
        )
        parameters = StdioServerParameters(command=executable, env=environment, cwd=cwd)
        async with Client(stdio_client(parameters), mode="auto", cache=None) as client:
            yield client


async def _call_installed_tool(
    name: str,
    arguments: Mapping[str, Any],
    *,
    profile: str,
    allow_live_account: bool,
    server_command: str | None = None,
) -> tuple[CallToolResult, str | None, str | None]:
    async with asyncio.timeout(PREFLIGHT_TIMEOUT_SECONDS if not allow_live_account else LIVE_TIMEOUT_SECONDS):
        async with _installed_client(
            profile=profile, allow_live_account=allow_live_account, server_command=server_command,
        ) as client:
            result = await client.call_tool(name, dict(arguments))
            version = client.server_info.version if client.server_info is not None else None
            return result, client.protocol_version, version


def _first_text(result: CallToolResult) -> str:
    for item in result.content:
        if getattr(item, "type", None) == "text":
            text = getattr(item, "text", None)
            if isinstance(text, str):
                return text
    raise OnboardingError("The MCP tool did not return text content")


def domain_result_from_call(result: CallToolResult) -> dict[str, Any]:
    """Use a unique typed result; reject inconsistent decoded/wire mirrors."""
    decoded: list[dict[str, Any]] = []
    mirrored: list[dict[str, Any]] = []

    def accept(meta: Any, destination: list[dict[str, Any]]) -> None:
        if isinstance(meta, Mapping) and "domain_result" in meta:
            payload = meta["domain_result"]
            if not isinstance(payload, Mapping):
                raise OnboardingError("MCP domain result was malformed")
            destination.append(dict(payload))

    for item in result.content:
        accept(getattr(item, "meta", None), decoded)
    structured = result.structured_content
    if structured is not None and not isinstance(structured, Mapping):
        raise OnboardingError("MCP structured result was malformed")
    if isinstance(structured, Mapping):
        items = structured.get("result")
        if "result" in structured and (not isinstance(items, Sequence) or isinstance(items, (str, bytes))):
            raise OnboardingError("MCP structured result blocks were malformed")
        if isinstance(items, Sequence) and not isinstance(items, (str, bytes)):
            for item in items:
                if isinstance(item, Mapping):
                    accept(item.get("_meta"), mirrored)
    if len(decoded) > 1 or len(mirrored) > 1 or (decoded and mirrored and decoded != mirrored):
        raise OnboardingError("MCP domain result is ambiguous or inconsistent")
    selected = decoded or mirrored
    if not selected:
        raise OnboardingError("The MCP tool did not return _meta.domain_result")
    return selected[0]


def _safe_error_code(domain: Mapping[str, Any]) -> str:
    error = domain.get("error")
    value = error.get("code") if isinstance(error, Mapping) else None
    return value if isinstance(value, str) and re.fullmatch(r"[A-Z0-9_]{1,64}", value) else "UNKNOWN"


def _unified_result(result: CallToolResult) -> dict[str, Any]:
    if (result.result_type != "complete" or result.structured_content is not None
            or len(result.content) != 1 or getattr(result.content[0], "type", None) != "text"):
        raise OnboardingError("Unified MCP response was not one completed text block")
    return domain_result_from_call(result)


def verify_function_catalog(listed: Sequence[Any]) -> frozenset[str]:
    names = frozenset(tool.name for tool in listed)
    if len(listed) != len(FUNCTION_TOOLS) or names != FUNCTION_TOOLS:
        raise OnboardingError("The function tool catalog did not match its public contract")
    if any(not isinstance(tool.input_schema, Mapping) or tool.input_schema.get("additionalProperties") is not False
           or tool.output_schema is not None for tool in listed):
        raise OnboardingError("Unified function input/output schema contract did not match")
    return names


def verify_offline_text_result(result: CallToolResult) -> None:
    domain = _unified_result(result)
    error = domain.get("error")
    if (result.is_error is not True or domain.get("ok") is not False or not isinstance(error, Mapping)
            or error.get("code") != "INVALID_ARGUMENT" or error.get("message") != "prompt must not be blank."
            or domain.get("data") is not None):
        raise OnboardingError("Offline text tool did not prove the expected typed blank-input rejection")


def verification_server_identity(client: Client) -> tuple[str, str]:
    info = client.server_info
    protocol = client.protocol_version
    version = info.version if info is not None else None
    if (info is None or info.name != VERIFICATION_SERVER_NAME
            or not isinstance(protocol, str) or not protocol.strip()
            or not isinstance(version, str) or not version.strip()):
        raise OnboardingError("Installed server did not identify its verification-only protocol session")
    return protocol, version


def _file_identity(info: os.stat_result) -> tuple[int, ...]:
    return (info.st_dev, info.st_ino, info.st_mode, info.st_nlink, info.st_size, info.st_mtime_ns, info.st_ctime_ns)


def _directory_identity(path: Path) -> tuple[int, int]:
    try:
        info = path.stat(follow_symlinks=False)
        if not stat.S_ISDIR(info.st_mode) or path.resolve(strict=True) != path.absolute():
            raise OnboardingError("Output directory identity is unverified")
        return info.st_dev, info.st_ino
    except (OSError, ValueError, RuntimeError) as exc:
        if isinstance(exc, OnboardingError):
            raise
        raise OnboardingError("Output directory identity is unverified") from None


def _stable_image_bytes(path: Path, size: int) -> bytes:
    try:
        initial = path.stat(follow_symlinks=False)
        if (path.resolve(strict=True) != path.absolute() or not stat.S_ISREG(initial.st_mode)
                or initial.st_nlink != 1 or initial.st_size != size or not 0 < size <= MAX_IMAGE_BYTES):
            raise OnboardingError("Image file identity, alias, or size could not be verified")
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0))
        with os.fdopen(fd, "rb") as handle:
            before = os.fstat(handle.fileno())
            if _file_identity(before) != _file_identity(initial):
                raise OnboardingError("Image file changed before reading")
            content = handle.read(size + 1)
            after = os.fstat(handle.fileno())
        if (len(content) != size or _file_identity(before) != _file_identity(after)
                or _file_identity(after) != _file_identity(path.stat(follow_symlinks=False))
                or path.resolve(strict=True) != path.absolute()):
            raise OnboardingError("Image file changed during verification")
        return content
    except OnboardingError:
        raise
    except (OSError, ValueError, RuntimeError):
        raise OnboardingError("Image file could not be independently read") from None


def _decode_image(content: bytes, mime_type: str, width: int, height: int) -> None:
    try:
        from PIL import Image
    except ImportError as exc:
        raise OnboardingError("Install the image or all extra to independently verify image bytes") from exc
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("error", Image.DecompressionBombWarning)
            with Image.open(io.BytesIO(content)) as image:
                if image.size != (width, height) or Image.MIME.get(image.format or "") != mime_type:
                    raise OnboardingError("Image content does not match its reported MIME type or dimensions")
                image.verify()
            with Image.open(io.BytesIO(content)) as image:
                frames = getattr(image, "n_frames", 1)
                if type(frames) is not int or frames < 1 or frames > 256 or width * height * frames > MAX_IMAGE_DECODE_PIXELS:
                    raise OnboardingError("Image decode exceeds the verification budget")
                for frame in range(frames):
                    image.seek(frame)
                    if image.width * image.height > MAX_IMAGE_PIXELS:
                        raise OnboardingError("Image frame exceeds the verification budget")
                    image.load()
    except OnboardingError:
        raise
    except Exception:
        raise OnboardingError("Image bytes could not be independently decoded") from None


def verify_local_image_artifacts(
    domain_result: Mapping[str, Any], *, output_dir: Path,
    preexisting_names: set[str] | None = None, output_identity: tuple[int, int] | None = None,
) -> list[dict[str, Any]]:
    """Verify distinct, ordinary local images by bounded stable bytes, not response prose."""
    if domain_result.get("ok") is not True:
        raise OnboardingError(f"Image generation did not succeed: {_safe_error_code(domain_result)}")
    data = domain_result.get("data")
    if not isinstance(data, Mapping):
        raise OnboardingError("Image generation returned no structured artifact data")
    artifacts = data.get("artifacts")
    if not isinstance(artifacts, Sequence) or isinstance(artifacts, (str, bytes)):
        raise OnboardingError("Image generation returned no artifact list")

    try:
        output_root = output_dir.expanduser().resolve(strict=True)
    except (OSError, ValueError, RuntimeError):
        raise OnboardingError("Image output directory is unavailable") from None
    identity = _directory_identity(output_root)
    if output_identity is not None and identity != output_identity:
        raise OnboardingError("Output directory changed during image generation")
    visited_ids: set[str] = set()
    visited_paths: set[Path] = set()
    verified: list[dict[str, Any]] = []
    for candidate in artifacts:
        if not isinstance(candidate, Mapping) or candidate.get("kind") != "image" or candidate.get("state") != "local":
            continue
        artifact_id = candidate.get("id")
        local_path = candidate.get("local_path")
        if (not isinstance(artifact_id, str) or re.fullmatch(r"artifact_[0-9a-f]{24}", artifact_id) is None
                or artifact_id in visited_ids or not isinstance(local_path, str) or not local_path):
            raise OnboardingError("Local image lacks a distinct verified artifact identity")
        path = Path(local_path)
        if not path.is_absolute():
            raise OnboardingError("Local image lacks an absolute file path")
        try:
            relative = path.relative_to(output_root)
        except ValueError:
            raise OnboardingError("Artifact escaped the requested output directory") from None
        if (not relative.parts or ".." in relative.parts or path in visited_paths
                or (preexisting_names is not None and relative.parts[0] in preexisting_names)):
            raise OnboardingError("Image points to a duplicate or preexisting output file")
        size = candidate.get("size_bytes")
        width, height = candidate.get("width"), candidate.get("height")
        mime = candidate.get("mime_type")
        if type(size) is not int or not 0 < size <= MAX_IMAGE_BYTES:
            raise OnboardingError("Image size was not independently bounded and verified")
        if (type(width) is not int or type(height) is not int or width <= 0 or height <= 0
                or width * height > MAX_IMAGE_PIXELS):
            raise OnboardingError("Image dimensions were not verified or exceed the verification budget")
        if not isinstance(mime, str) or not mime.startswith("image/"):
            raise OnboardingError("Image MIME type was not verified")
        verification = candidate.get("verification")
        if not isinstance(verification, Mapping) or verification.get("status") != "verified":
            raise OnboardingError("Image artifact status is not verified")
        content = _stable_image_bytes(path, size)
        digest = hashlib.sha256(content).hexdigest()
        details = verification.get("details")
        declared_digest = details.get("sha256") if isinstance(details, Mapping) else None
        if declared_digest is not None and declared_digest != digest:
            raise OnboardingError("Image bytes differ from the declared SHA-256")
        _decode_image(content, mime, width, height)
        if hashlib.sha256(_stable_image_bytes(path, size)).hexdigest() != digest or _directory_identity(output_root) != identity:
            raise OnboardingError("Image output changed during verification")
        visited_ids.add(artifact_id)
        visited_paths.add(path)
        verified.append({
            "id": artifact_id, "local_path": str(path), "mime_type": mime, "size_bytes": size,
            "width": width, "height": height, "sha256": digest, "verification": "verified",
        })

    if not verified:
        raise OnboardingError(
            "No verified local image artifact was returned; a remote URI or response text alone is not enough"
        )
    return verified


async def run_preflight(*, server_command: str | None = None) -> dict[str, Any]:
    try:
        async with asyncio.timeout(PREFLIGHT_TIMEOUT_SECONDS):
            async with _installed_client(profile="function", allow_live_account=False, server_command=server_command) as client:
                protocol_version, server_version = verification_server_identity(client)
                names = verify_function_catalog((await client.list_tools()).tools)
                result = await client.call_tool("ask-gemini", {"prompt": ""})
                verify_offline_text_result(result)
    except OnboardingError:
        raise
    except TimeoutError:
        raise OnboardingError("Offline protocol preflight exceeded its observation window") from None
    except Exception as exc:
        raise OnboardingError(f"Offline protocol preflight could not complete ({type(exc).__name__})") from None
    return {
        "status": "ok", "mode": "offline", "credentials_accessed": False, "verification_only": True,
        "server_name": VERIFICATION_SERVER_NAME, "text_tool": "ask-gemini", "profile": "function",
        "enabled_tools": len(names), "protocol_version": protocol_version, "server_version": server_version,
    }


async def run_chat(
    prompt: str, *, model: str, thinking_level: str, server_command: str | None = None,
) -> dict[str, Any]:
    if not isinstance(prompt, str) or not prompt.strip():
        raise OnboardingError("Live chat prompt must not be blank")
    try:
        result, protocol_version, server_version = await _call_installed_tool(
            "ask-gemini", {"prompt": prompt, "model": model, "thinking_level": thinking_level},
            profile="function", allow_live_account=True, server_command=server_command,
        )
        domain_result = _unified_result(result)
        if result.is_error or domain_result.get("ok") is not True:
            raise OnboardingError(f"Live text call failed: {_safe_error_code(domain_result)}")
        text = _first_text(result)
        if not text.strip():
            raise OnboardingError("Live text call did not return a nonempty answer")
    except OnboardingError:
        raise
    except Exception as exc:
        raise OnboardingError(f"Live text call outcome is unverified ({type(exc).__name__})") from None
    return {
        "status": "ok", "mode": "live", "text_tool": "ask-gemini",
        "protocol_version": protocol_version, "server_version": server_version,
        "text": text, "result": domain_result,
    }


def _operation_data(domain: Mapping[str, Any], expected_handle: str | None = None) -> tuple[Mapping[str, Any], str, str]:
    data = domain.get("data")
    if not isinstance(data, Mapping):
        raise OnboardingError("Image operation returned no structured status")
    handle = data.get("operation_id")
    if (not isinstance(handle, str) or re.fullmatch(r"op_[0-9a-f]{32}", handle) is None
            or (expected_handle is not None and handle != expected_handle)):
        raise OnboardingError("Image operation handle is absent or does not match the original")
    if data.get("operation") != "gemini_generate_image" or data.get("media_type") != "image":
        raise OnboardingError("Image operation type does not match the original generation")
    state = data.get("state")
    if not isinstance(state, str) or state not in _ACTIVE_OPERATIONS | _FAILED_OPERATIONS | {"completed"}:
        suffix = f"; operation_id={handle}" if expected_handle is None else ""
        raise OnboardingError(f"Image operation returned an unknown state{suffix}")
    return data, handle, state


def _image_output(output_dir: Path) -> tuple[Path, tuple[int, int], set[str]]:
    requested = output_dir.expanduser().absolute()
    if requested.is_symlink():
        raise OnboardingError("Image output directory is an alias")
    requested.mkdir(parents=True, exist_ok=True)
    root = requested.resolve(strict=True)
    identity = _directory_identity(root)
    names: set[str] = set()
    for entry in root.iterdir():
        if len(names) >= MAX_OUTPUT_ENTRIES:
            raise OnboardingError("Image output directory has too many existing entries to verify")
        names.add(entry.name)
    if _directory_identity(root) != identity:
        raise OnboardingError("Image output directory changed before submission")
    return root, identity, names


async def run_image(
    prompt: str, *, output_dir: Path, model: str = "helium", filename: str | None = None,
    server_command: str | None = None,
) -> dict[str, Any]:
    if not isinstance(prompt, str) or not prompt.strip():
        raise OnboardingError("Image prompt must not be blank")
    if not isinstance(model, str) or model.strip().lower() not in _DEFAULT_IMAGE_MODELS:
        raise OnboardingError("The unified generate-image tool uses the default Helium route and does not accept model overrides")
    if filename is not None and (not isinstance(filename, str) or not filename.strip() or filename in {".", ".."} or Path(filename).name != filename
                                 or any(ch in filename for ch in "/\\") or any(ord(ch) < 32 for ch in filename)):
        raise OnboardingError("Image filename must be one nonempty file name")
    try:
        output_root, output_identity, preexisting_names = _image_output(output_dir)
    except (OSError, ValueError):
        raise OnboardingError("Image output directory could not be prepared") from None
    arguments: dict[str, Any] = {"prompt": prompt, "output_dir": str(output_root), "wait_seconds": 0}
    if filename:
        arguments["filename"] = filename
    operation_id: str | None = None
    deadline = time.monotonic() + LIVE_TIMEOUT_SECONDS
    try:
        async with asyncio.timeout(LIVE_TIMEOUT_SECONDS):
            async with _installed_client(profile="function", allow_live_account=True, server_command=server_command) as client:
                result = await client.call_tool("generate-image", arguments)
                protocol_version = client.protocol_version
                server_version = client.server_info.version if client.server_info is not None else None
                domain_result = _unified_result(result)
                if result.is_error or domain_result.get("ok") is not True:
                    raise OnboardingError(f"Image generation could not be started: {_safe_error_code(domain_result)}")
                _, operation_id, state = _operation_data(domain_result)
                if state in _FAILED_OPERATIONS:
                    raise OnboardingError(f"Image operation state={state}")
                while True:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise TimeoutError
                    result = await client.call_tool("get-operation", {"operation_id": operation_id})
                    domain_result = _unified_result(result)
                    if result.is_error or domain_result.get("ok") is not True:
                        raise OnboardingError(f"Image operation read failed: {_safe_error_code(domain_result)}")
                    data, _, state = _operation_data(domain_result, operation_id)
                    if state == "completed":
                        if data.get("artifact_state") != "local":
                            raise OnboardingError("Completed image operation did not report local artifact state")
                        break
                    if state in _FAILED_OPERATIONS:
                        raise OnboardingError(f"Image operation state={state}")
                    await asyncio.sleep(min(5, max(0, deadline - time.monotonic())))
                verified = verify_local_image_artifacts(
                    domain_result, output_dir=output_root, preexisting_names=preexisting_names,
                    output_identity=output_identity,
                )
    except TimeoutError:
        message = "Image operation observation expired; resume the original handle" if operation_id else "Image start outcome is unverified"
        raise OnboardingError(f"{message}; operation_id={operation_id}" if operation_id else message) from None
    except OnboardingError as exc:
        if operation_id is not None:
            raise OnboardingError(f"{exc}; operation_id={operation_id}") from None
        raise
    except Exception as exc:
        message = f"Image {'read' if operation_id else 'start'} outcome is unverified ({type(exc).__name__})"
        raise OnboardingError(f"{message}; operation_id={operation_id}" if operation_id else message) from None

    # Attribute routing only to artifacts whose bytes actually passed readback.
    verified_ids = {item["id"] for item in verified}
    observed_artifacts = [item for item in data["artifacts"] if isinstance(item, Mapping) and item.get("id") in verified_ids]

    def common_field(name: str) -> str | None:
        values = [item.get(name) for item in observed_artifacts]
        return values[0] if values and isinstance(values[0], str) and values[0] and all(v == values[0] for v in values) else None

    observed_backend = common_field("observed_backend")
    observed_values = [item.get("observed_backend") for item in observed_artifacts]
    observed_status = "observed" if observed_backend else "mixed" if any(observed_values) else "not_reported"
    return {
        "status": "ok", "mode": "live", "media_tool": "generate-image", "operation_id": operation_id,
        "protocol_version": protocol_version, "server_version": server_version,
        "routing": {
            "requested_model": model, "model_request_forwarded": False,
            "requested_backend": common_field("requested_backend"), "request_model": common_field("request_model"),
            "effective_backend": common_field("effective_backend"), "observed_backend": observed_backend,
            "observed_backend_status": observed_status,
        },
        "artifacts": verified,
    }


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--server-command",
        help="Override the sibling gemini-web-mcp entrypoint (primarily for verification)",
    )
    subparsers = parser.add_subparsers(dest="action")
    subparsers.add_parser("preflight", help="Call a static text tool without Gemini credentials")

    chat = subparsers.add_parser("chat", help="Make an explicitly authorized live text call")
    chat.add_argument("--allow-live-account", action="store_true", required=True)
    chat.add_argument("--prompt", required=True)
    chat.add_argument("--model", default="helium")
    chat.add_argument("--thinking-level", choices=("low", "medium", "high"), default="medium")

    image = subparsers.add_parser("image", help="Generate and independently verify a local image artifact")
    image.add_argument("--allow-live-account", action="store_true", required=True)
    image.add_argument("--prompt", required=True)
    image.add_argument("--output-dir", type=Path, required=True)
    image.add_argument("--model", default="helium", help="Compatibility label for the default Helium route only")
    image.add_argument("--filename")
    return parser


def main() -> None:
    parser = _build_parser()
    args = parser.parse_args()
    action = args.action or "preflight"
    try:
        if action == "preflight":
            payload = asyncio.run(run_preflight(server_command=args.server_command))
        elif action == "chat":
            payload = asyncio.run(
                run_chat(
                    args.prompt,
                    model=args.model,
                    thinking_level=args.thinking_level,
                    server_command=args.server_command,
                )
            )
        elif action == "image":
            payload = asyncio.run(
                run_image(
                    args.prompt,
                    output_dir=args.output_dir,
                    model=args.model,
                    filename=args.filename,
                    server_command=args.server_command,
                )
            )
        else:  # pragma: no cover - argparse constrains this branch.
            parser.error(f"Unsupported action: {action}")
    except (OnboardingError, TimeoutError) as exc:
        parser.exit(1, f"onboarding failed: {exc}\n")
    print(json.dumps(payload, ensure_ascii=False, sort_keys=True))


if __name__ == "__main__":
    main()
