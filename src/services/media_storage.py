"""Shared media artifact storage and format verification."""

from __future__ import annotations

import logging
import hashlib
import os
import re
import shutil
import stat
import subprocess
import tempfile
from collections.abc import Callable, Mapping
from dataclasses import dataclass, replace
from pathlib import Path
from types import ModuleType
from typing import TYPE_CHECKING, Optional, cast

from ..domain import Artifact, ArtifactKind, ArtifactState
from gemini_web_core.infrastructure.account_identity import current_account_key
from .artifacts import (artifact_from_local_path, artifact_id, classify_artifact_state, detect_av_mime_type,
                        detect_image_mime_type, probe_playable_av_tracks, response_image_items, reusable_artifact_uri)

from .task_result_storage import sync_task_directory

logger = logging.getLogger(__name__)

if TYPE_CHECKING:
    from gemini_web_core.infrastructure.operation_store import OperationRecord, OperationStore


class _ImageVerificationError(ValueError):
    pass


async def _fallback_save_media_on_403(
    *,
    media: object,
    media_type: str,
    destination: Path,
    save_name: str,
    error: Exception,
) -> Optional[str]:
    """Retry media download with in-memory cookies or Chrome's CookieJar on HTTP errors."""
    if media_type not in {"image", "video"} or not any(tok in str(error) for tok in ("403", "401", "400")):
        return None
    url = getattr(media, "url", None)
    if not isinstance(url, str) or not url.startswith("https://"):
        return None
    from urllib.parse import urlsplit
    host = (urlsplit(url).hostname or "").lower()
    if not (host == "googleusercontent.com" or host.endswith(".googleusercontent.com")
            or host == "google.com" or host.endswith(".google.com")):
        return None
    try:
        from curl_cffi.requests import AsyncSession
        from gemini_web_core.client_manager import browser_cookie_auto_load_enabled, get_configured_proxy, get_extra_cookies
        from gemini_web_core.cookie_manager import CookieManager, _bounded_macos_keychain_reader, gemini_cookie_jar
    except Exception:
        return None
    target_path = destination / save_name
    proxy = get_configured_proxy()
    candidate_urls = [url if "=" in url.rsplit("/", 1)[-1] else f"{url}=s0", url] if media_type == "image" else [url]
    headers = {"Referer": "https://gemini.google.com/"}

    extra = get_extra_cookies()
    if extra:
        for session_cookies in (dict(extra), gemini_cookie_jar(dict(extra))):
            try:
                async with AsyncSession(
                    impersonate="chrome", cookies=session_cookies, proxy=proxy, timeout=120,
                ) as session:
                    for candidate_url in candidate_urls:
                        try:
                            resp = await session.get(candidate_url, headers=headers)
                            if resp.status_code == 200 and resp.content and not resp.content[:32].lstrip().startswith(b"<"):
                                target_path.write_bytes(resp.content)
                                logger.info("artifact session-cookie fallback download succeeded path=%s bytes=%s", target_path, len(resp.content))
                                return str(target_path)
                        except Exception:
                            continue
            except Exception:
                continue

    if not browser_cookie_auto_load_enabled():
        return None
    try:
        import browser_cookie3
    except Exception:
        return None
    profile = os.environ.get("GEMINI_BROWSER_COOKIE_PROFILE", "").strip() or "Default"
    base_dir = CookieManager._chrome_base_path() if hasattr(CookieManager, "_chrome_base_path") else None
    if base_dir is None:
        return None
    cookie_file = next(
        (cand for cand in (base_dir / profile / "Cookies", base_dir / profile / "Network" / "Cookies") if cand.exists()),
        None,
    )
    if cookie_file is None:
        return None
    try:
        with _bounded_macos_keychain_reader(browser_cookie3, 10.0):
            jar = browser_cookie3.chrome(cookie_file=str(cookie_file))
    except Exception:
        return None
    async with AsyncSession(impersonate="chrome", cookies=jar, proxy=proxy, timeout=120) as session:
        for candidate_url in candidate_urls:
            try:
                resp = await session.get(candidate_url, headers=headers)
                if resp.status_code == 200 and resp.content and not resp.content[:32].lstrip().startswith(b"<"):
                    target_path.write_bytes(resp.content)
                    logger.info("artifact fallback download succeeded path=%s bytes=%s", target_path, len(resp.content))
                    return str(target_path)
            except Exception:
                continue
    return None


class ImageDecoderUnavailable(_ImageVerificationError):
    pass


def require_image_decoder() -> ModuleType:
    """Fail before generation when the optional decoder is unavailable."""
    try:
        from PIL import Image
    except ImportError:
        raise ImageDecoderUnavailable("image_decoder_unavailable") from None
    return cast(ModuleType, Image)


def _decode_generated_image(path: str) -> tuple[int, int]:
    mime = detect_image_mime_type(path)
    if mime is None:
        raise _ImageVerificationError("image_signature_unrecognized")
    decoder = require_image_decoder()
    try:
        with decoder.open(path) as image:
            if decoder.MIME.get(image.format) != mime:
                raise _ImageVerificationError("image_signature_mismatch")
            image.verify()
        # verify() validates the container without decoding its pixels.
        with decoder.open(path) as image:
            image.load()
            return int(image.width), int(image.height)
    except _ImageVerificationError:
        raise
    except (OSError, ValueError, SyntaxError, decoder.DecompressionBombError):
        raise _ImageVerificationError("image_decode_failed") from None


def _decode_animated_video_gif(path: str) -> tuple[int, int]:
    """A video-mode GIF is primary media only if its animation is decodable."""
    decoder = require_image_decoder()
    try:
        with decoder.open(path) as image:
            if image.format != "GIF" or getattr(image, "n_frames", 1) < 2:
                raise _ImageVerificationError("video_gif_not_animated")
            for frame in range(image.n_frames):
                image.seek(frame)
                image.load()
            return int(image.width), int(image.height)
    except _ImageVerificationError:
        raise
    except (OSError, ValueError, SyntaxError, decoder.DecompressionBombError):
        raise _ImageVerificationError("video_gif_decode_failed") from None


def _mark_image_decoded(artifact: Artifact) -> Artifact:
    return replace(artifact, verification=replace(
        artifact.verification, methods=(*artifact.verification.methods, "image_pixels_decoded"),
    ))


@dataclass(frozen=True)
class _MediaFileSnapshot:
    size: int
    digest: str
    identity: tuple[int, int, int, int, int]


def _file_identity(info: os.stat_result) -> tuple[int, int, int, int, int]:
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def _media_file_snapshot(path: Path, *, durable: bool = False,
                         expected_size: int | None = None, max_size: int | None = None) -> _MediaFileSnapshot:
    """Bind a digest to one stable, unaliased regular file descriptor."""
    before = path.lstat()
    if not stat.S_ISREG(before.st_mode) or before.st_nlink != 1 or before.st_size <= 0:
        raise ValueError("saved artifact is not an unaliased nonempty file")
    if ((expected_size is not None and before.st_size != expected_size)
            or (max_size is not None and before.st_size > max_size)):
        raise ValueError("saved artifact size changed or exceeds the limit")
    fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0))
    with os.fdopen(fd, "rb") as stream:
        opened = os.fstat(stream.fileno())
        if _file_identity(opened) != _file_identity(before) or opened.st_nlink != 1:
            raise ValueError("saved artifact changed while opening")
        checksum = hashlib.sha256()
        remaining = before.st_size
        while remaining:
            chunk = stream.read(min(128 * 1024, remaining))
            if not chunk:
                raise ValueError("saved artifact shrank while reading")
            checksum.update(chunk)
            remaining -= len(chunk)
        if stream.read(1):
            raise ValueError("saved artifact grew while reading")
        digest = checksum.hexdigest()
        if durable:
            os.fsync(stream.fileno())
        after = os.fstat(stream.fileno())
    final = path.lstat()
    identity = _file_identity(before)
    if (_file_identity(after) != identity or _file_identity(final) != identity
            or after.st_nlink != 1 or final.st_nlink != 1):
        raise ValueError("saved artifact changed while reading")
    return _MediaFileSnapshot(before.st_size, digest, identity)


def verify_saved_media_file(path: Path, *, size_bytes: int, sha256: str) -> None:
    snapshot = _media_file_snapshot(path, expected_size=size_bytes)
    if snapshot.size != size_bytes or snapshot.digest != sha256:
        raise ValueError("saved artifact changed")


def _verify_local_media_artifact(path: Path, item: dict, record: OperationRecord, *, include_duration: bool) -> Artifact:
    kind = ArtifactKind(item["kind"])
    if kind not in {ArtifactKind.IMAGE, ArtifactKind.AUDIO, ArtifactKind.VIDEO}:
        raise ValueError("saved artifact is not media")
    before = _media_file_snapshot(path, expected_size=item["size_bytes"])
    if (before.size, before.digest) != (item["size_bytes"], item["sha256"]):
        raise ValueError("saved artifact changed")
    generated_image = record.media_type == "image" and kind == ArtifactKind.IMAGE
    artifact = artifact_from_local_path(
        kind, str(path), source_chat_id=record.upstream_chat_id,
        requested_backend=record.requested_model, request_model=record.request_model,
        effective_backend=record.effective_backend,
        observed_backend=None,
        duration_probe=_probe_duration if include_duration else None,
        dimensions_probe=_decode_generated_image if generated_image else None,
    )
    if (artifact.state != ArtifactState.LOCAL or artifact.local_path != str(path)
            or artifact.size_bytes != before.size or _media_file_snapshot(path) != before):
        raise ValueError("saved artifact did not verify")
    if generated_image:
        artifact = _mark_image_decoded(artifact)
    mime = item.get("mime_type")
    if isinstance(mime, str) and mime.split("/", 1)[0] not in {kind.value, "application"}:
        raise ValueError("saved media MIME and kind disagree")
    # The original format verifier, rather than the filename suffix, proved
    # the MIME type stored in the ledger. In particular an audio-only MP4
    # container must not turn into a video on a cached read.
    return replace(artifact, id=item["artifact_id"], mime_type=item.get("mime_type") or artifact.mime_type,
                   verification=replace(artifact.verification,
                       methods=(*artifact.verification.methods, "sha256_checked"),
                       details={**artifact.verification.details, "sha256": before.digest}))


def read_verified_media_artifacts(
    store: OperationStore, record: OperationRecord, *, include_duration: bool = False,
) -> tuple[Artifact, ...]:
    """Read only unique, exact saved artifact identities under the original output root."""
    items = store.get_media_artifacts(record.operation_id)
    if not items:
        return ()
    if not record.output_dir:
        raise ValueError("missing media destination")
    destination = Path(record.output_dir)
    root = destination.resolve()
    if not root.is_dir() or destination != root:
        raise ValueError("saved media destination changed")
    from .media_checkpoint import read_pending_media_checkpoint, verify_media_checkpoint_ledger
    pending = read_pending_media_checkpoint(store, record)
    if pending is not None:
        verify_media_checkpoint_ledger(store, record, pending)
    artifacts = []
    ids: set[str] = set()
    paths: set[Path] = set()
    for item in items:
        path = Path(item["local_path"])
        if (not path.is_absolute() or path != path.resolve() or not path.is_relative_to(root)
                or path in paths or item["artifact_id"] in ids):
            raise ValueError("saved artifact location or identity changed")
        paths.add(path)
        ids.add(item["artifact_id"])
        artifacts.append(_verify_local_media_artifact(path, item, record, include_duration=include_duration))
    # A concurrent ledger change cannot replace this snapshot's artifact set.
    if store.get_media_artifacts(record.operation_id) != items:
        raise ValueError("saved media manifest changed")
    return tuple(artifacts)


def media_artifact_signature(artifacts: tuple[Artifact, ...]) -> tuple:
    """Compare saved result identity/locations/bytes across await boundaries."""
    return tuple(sorted((item.id, item.kind.value, item.local_path or "", item.size_bytes,
                         item.verification.details.get("sha256")) for item in artifacts))


def reconcile_remote_media_types(remote: tuple[Artifact, ...], local: tuple[Artifact, ...]) -> tuple[Artifact, ...]:
    """Prefer verified local content over a contradictory URL-derived media type."""
    known: dict[str, set[ArtifactKind]] = {}
    for artifact in local:
        if artifact.uri and artifact.state == ArtifactState.LOCAL:
            known.setdefault(artifact.uri, set()).add(artifact.kind)
    return tuple(item for item in remote if not item.uri or item.uri not in known or item.kind in known[item.uri])


def classify_generated_media(
    response: object, artifacts: tuple[Artifact, ...], media_type: str, failures: tuple[str, ...],
) -> ArtifactState:
    """A preview must not prove that the requested media was generated."""
    allowed = {
        "image": {ArtifactKind.IMAGE}, "image_edit": {ArtifactKind.IMAGE},
        "video": {ArtifactKind.VIDEO}, "music": {ArtifactKind.AUDIO, ArtifactKind.VIDEO},
    }.get(media_type, set())
    primary = tuple(
        item for item in artifacts
        if item.kind in allowed
        or (media_type == "video" and item.kind == ArtifactKind.IMAGE and item.mime_type == "image/gif"
            and (item.state != ArtifactState.LOCAL or "animated_video_gif" in item.verification.methods))
    )
    state = classify_artifact_state(response, primary)
    if state != ArtifactState.QUEUED and failures and (
        state == ArtifactState.EMPTY or (media_type == "video" and not any(a.state == ArtifactState.LOCAL for a in primary))
    ):
        return ArtifactState.FAILED
    return state


def _safe_media_filename(prompt: str, media_type: str) -> str:
    stem = re.sub(r"[^A-Za-z0-9._-]+", "_", prompt.strip())[:48].strip("._-")
    return stem or media_type


def _valid_media_filename(filename: str | None) -> bool:
    """A caller may name a file, but cannot escape the requested directory."""
    if filename is None:
        return True
    return bool(
        filename.strip()
        and filename not in {".", ".."}
        and Path(filename).name == filename
        and not any(character in filename for character in ("/", "\\", "\x00"))
        and not any(ord(character) < 32 for character in filename)
    )


def _unused_media_filename(destination: Path, filename: str) -> str:
    """Avoid overwriting an existing named artifact on repeated requests."""
    candidate = Path(filename)
    if not os.path.lexists(destination / candidate):
        return filename
    suffix = candidate.suffix
    stem = candidate.stem if suffix else candidate.name
    index = 2
    while os.path.lexists(destination / f"{stem}_{index}{suffix}"):
        index += 1
    return f"{stem}_{index}{suffix}"


def _reserve_music_filename(destination: Path, filename: str) -> str:
    """Reserve a destination atomically so concurrent calls cannot overwrite it."""
    destination.mkdir(parents=True, exist_ok=True)
    while True:
        candidate = _unused_media_filename(destination, filename)
        try:
            fd = os.open(destination / candidate, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        except FileExistsError:
            continue
        os.close(fd)
        return candidate


def _rename_music_suffix(path: str, suffix: str) -> str:
    """Change a validated container's suffix without replacing any file."""
    source = Path(path)
    if source.suffix.lower() == suffix:
        return path
    while True:
        candidate = source.with_name(_unused_media_filename(source.parent, source.stem + suffix))
        try:
            os.link(source, candidate)
        except FileExistsError:
            continue
        try:
            source.unlink()
        except BaseException:
            try:
                candidate.unlink()
            except OSError:
                logger.warning("Could not roll back media suffix link")
            raise
        return str(candidate)


def _directory_identity(path: Path) -> tuple[int, int]:
    info = path.lstat()
    if not stat.S_ISDIR(info.st_mode):
        raise ValueError("media destination is not a directory")
    return info.st_dev, info.st_ino


def _staged_media_path(stage: Path, raw: str) -> Path:
    path = Path(raw)
    if not path.is_absolute():
        path = stage / path if path.parent == Path(".") else path.absolute()
    if (path.parent != stage or path != path.resolve()
            or not stat.S_ISREG(path.lstat().st_mode) or path.lstat().st_nlink != 1):
        raise ValueError("media saver returned an unowned path")
    return path


def _remove_owned_output(path: Path, identity: tuple[int, int]) -> None:
    try:
        info = path.lstat()
        if (info.st_dev, info.st_ino) == identity:
            path.unlink()
    except OSError:
        pass


def _publish_staged_artifact(artifact: Artifact, destination: Path,
                             ensure_destination: Callable[[], None]) -> tuple[Artifact, tuple[int, int]]:
    assert artifact.local_path is not None
    source = Path(artifact.local_path)
    expected_digest = artifact.verification.details.get("sha256")
    snapshot = _media_file_snapshot(source, durable=True)
    if snapshot.digest != expected_digest or snapshot.size != artifact.size_bytes:
        raise ValueError("staged media changed")
    ensure_destination()
    identity = snapshot.identity[:2]
    while True:
        target = destination / _unused_media_filename(destination, source.name)
        try:
            os.link(source, target, follow_symlinks=False)
            break
        except FileExistsError:
            continue
    try:
        # The published name only ever points to the already verified, synced
        # bytes. Remove the staging link before verifying the final descriptor.
        source.unlink()
        ensure_destination()
        verify_saved_media_file(target, size_bytes=snapshot.size, sha256=snapshot.digest)
        sync_task_directory(destination)
        ensure_destination()
        current = target.lstat()
        if (current.st_dev, current.st_ino) != identity:
            raise ValueError("published media identity changed")
        verify_saved_media_file(target, size_bytes=snapshot.size, sha256=snapshot.digest)
    except BaseException:
        _remove_owned_output(target, identity)
        raise
    return replace(artifact, id=artifact_id(artifact.kind, uri=artifact.uri, local_path=str(target)),
                   local_path=str(target), verification=replace(artifact.verification,
                       methods=(*artifact.verification.methods, "file_fsynced", "directory_fsynced"))), identity


def _normalize_saved_image_extension(path: str) -> str:
    """Keep a saved image's filename consistent with its actual bytes."""
    source = Path(path)
    mime_type = detect_image_mime_type(source)
    suffixes = {
        "image/jpeg": (".jpg", ".jpeg"),
        "image/png": (".png",),
        "image/gif": (".gif",),
        "image/webp": (".webp",),
    }.get(mime_type or "")
    if suffixes is None or source.suffix.lower() in suffixes:
        return path
    try:
        return _rename_music_suffix(path, suffixes[0])
    except OSError as error:
        logger.warning("Could not align saved image extension error_type=%s", type(error).__name__)
        return path


def _probe_duration(path: str) -> Optional[float]:
    if not shutil.which("ffprobe"):
        return None
    try:
        completed = subprocess.run(
            [
                "ffprobe",
                "-v",
                "error",
                "-show_entries",
                "format=duration",
                "-of",
                "default=noprint_wrappers=1:nokey=1",
                path,
            ],
            check=True,
            capture_output=True,
            text=True,
            timeout=15,
        )
        return float(completed.stdout.strip())
    except (OSError, subprocess.SubprocessError, ValueError):
        return None


async def _save_generated_media(
    response,
    *,
    media_type: str,
    output_dir: Optional[str],
    filename: Optional[str],
    prompt: str,
    media_items: Optional[list] = None,
    requested_model: str,
    request_model: str,
    effective_backend: str,
    observed_backend: str | None,
    source_chat_id: str | None,
    duration_probe=None,
    track_probe=None,
    require_complete: bool = False,
    can_publish: Callable[[], bool] = lambda: True,
) -> "_MediaSaveOutcome":
    """Stage all upstream downloads, verify them and publish only durable local bytes."""
    expected_owner = getattr(response, "_mcp_media_owner", current_account_key())
    original_can_publish = can_publish

    def owner_can_publish() -> bool:
        return current_account_key() == expected_owner and original_can_publish()

    can_publish = owner_can_publish
    media_items = media_items if media_items is not None else _response_media_items(response, media_type)
    if not media_items:
        return _MediaSaveOutcome()
    if not can_publish():
        return _MediaSaveOutcome(failures=("media_owner_changed",))
    if not _valid_media_filename(filename):
        return _MediaSaveOutcome(failures=("invalid_filename",))
    original_destination = Path(output_dir or "generated_media").expanduser().absolute()
    root = original_destination.resolve()
    staged: Path | None = None
    stage_identity: tuple[int, int] | None = None
    published: list[Artifact] = []
    owned: dict[Path, tuple[int, int]] = {}
    failures: list[str] = []
    try:
        missing_parents = []
        ancestor = root
        while not ancestor.exists():
            missing_parents.append(ancestor.parent)
            ancestor = ancestor.parent
        root.mkdir(parents=True, exist_ok=True)
        for parent in reversed(missing_parents):
            sync_task_directory(parent)
        root_identity = _directory_identity(root)
        staged = Path(tempfile.mkdtemp(prefix=".gemini-media-", dir=root))
        stage_identity = _directory_identity(staged)

        def ensure_destination() -> None:
            if (not can_publish() or original_destination.resolve() != root
                    or _directory_identity(root) != root_identity
                    or _directory_identity(staged) != stage_identity):
                raise ValueError("media destination or owner changed")

        def collect_allowed() -> bool:
            try:
                ensure_destination()
            except (OSError, ValueError):
                return False
            return True

        collected = await _collect_generated_media(
            response, media_type=media_type, staging_root=staged, public_destination=root,
            can_publish=collect_allowed, filename=filename, prompt=prompt, media_items=media_items,
            requested_model=requested_model, request_model=request_model, effective_backend=effective_backend,
            observed_backend=observed_backend, source_chat_id=source_chat_id,
            duration_probe=duration_probe, track_probe=track_probe)
        failures.extend(collected.failures)
        ensure_destination()
        # Identical bytes may legitimately be saved under multiple requested
        # filenames. Preserve those separate local outputs. What must never
        # be published is a single remote identity with conflicting bytes.
        groups: dict[str, list[Artifact]] = {}
        for artifact in collected.artifacts:
            groups.setdefault(artifact.id, []).append(artifact)
        compatible: list[Artifact] = []
        for group in groups.values():
            fingerprints = {(item.size_bytes, item.verification.details.get("sha256")) for item in group}
            if len(fingerprints) != 1:
                failures.append("conflicting_media_identity")
            else:
                compatible.extend(group)
        published_ids: set[str] = set()
        if not (require_complete and failures):
            for artifact in compatible:
                try:
                    saved, identity = _publish_staged_artifact(artifact, root, ensure_destination)
                    assert saved.local_path is not None
                    owned[Path(saved.local_path)] = identity
                    if saved.id in published_ids:
                        saved = replace(saved, id=artifact_id(saved.kind, local_path=saved.local_path))
                    published_ids.add(saved.id)
                    published.append(saved)
                except (OSError, ValueError) as error:
                    failures.append(f"{type(error).__name__}:publish")
                    if require_complete:
                        break
        ensure_destination()
    except (OSError, ValueError) as error:
        failures.append(f"{type(error).__name__}:publication")
        for path, identity in owned.items():
            _remove_owned_output(path, identity)
        published.clear()
    finally:
        if staged is not None:
            try:
                if _directory_identity(staged) == stage_identity:
                    shutil.rmtree(staged)
            except (OSError, ValueError):
                # Never remove a substituted directory; its ownership cannot
                # be proved. A private abandoned staging directory is safer.
                pass
    if require_complete and failures:
        for path, identity in owned.items():
            _remove_owned_output(path, identity)
        published.clear()
    lines = tuple(f"{artifact.kind.value}: {artifact.local_path}" +
                  (f" ({artifact.duration_seconds:.2f}s)" if artifact.duration_seconds is not None else "")
                  for artifact in published)
    return _MediaSaveOutcome(lines=lines, artifacts=tuple(published), failures=tuple(failures))


async def _collect_generated_media(
    response,
    *,
    media_type: str,
    staging_root: Path,
    public_destination: Path,
    can_publish: Callable[[], bool],
    filename: Optional[str],
    prompt: str,
    media_items: Optional[list] = None,
    requested_model: str,
    request_model: str,
    effective_backend: str,
    observed_backend: str | None,
    source_chat_id: str | None,
    duration_probe = None,
    track_probe = None,
) -> "_MediaSaveOutcome":
    duration_probe = duration_probe or _probe_duration
    track_probe = track_probe or probe_playable_av_tracks
    media_items = media_items if media_items is not None else _response_media_items(response, media_type)
    if not media_items:
        return _MediaSaveOutcome()

    saved_artifacts: list[Artifact] = []
    failures: list[str] = []
    for index, media in enumerate(media_items, 1):
        base_name = filename or _safe_media_filename(prompt, media_type)
        if len(media_items) > 1:
            name_path = Path(base_name)
            base_name = (
                f"{name_path.stem}_{index}{name_path.suffix}"
                if name_path.suffix
                else f"{base_name}_{index}"
            )
        requests: list[tuple[str | None, str]] = []
        if media_type == "music":
            # The upstream saver downloads both streams concurrently using the
            # same supplied filename. A filename with a suffix makes them
            # overwrite each other, so download each stream separately.
            stem = Path(base_name).stem if Path(base_name).suffix else base_name
            if getattr(media, "mp3_url", None):
                requests.append(("audio", f"{stem}.mp3"))
            if getattr(media, "url", None):
                requests.append(("video", f"{stem}.mp4"))
        else:
            # The SDK writes the supplied destination unconditionally; a
            # suffix also prevents it from generating an unreserved filename.
            if not Path(base_name).suffix:
                base_name += ".png" if media_type == "image" else ".mp4"
            requests = [(None, base_name)]
        if not requests:
            failures.append(f"item_{index}:no_media_url")
        for expected_kind, save_name in requests:
            if not can_publish():
                failures.append("media_owner_changed")
                break
            try:
                destination = Path(tempfile.mkdtemp(prefix="stream-", dir=staging_root))
                stage_identity = _directory_identity(destination)
                save_name = _reserve_music_filename(
                    destination, _unused_media_filename(public_destination, save_name))
            except (OSError, ValueError) as error:
                failures.append(f"{type(error).__name__}:reserve")
                continue
            save_kwargs = {"path": str(destination), "filename": save_name, "verbose": False}
            if expected_kind is not None:
                save_kwargs["download_type"] = expected_kind
            try:
                raw_saved = await media.save(**save_kwargs)
            except Exception as error:
                fallback_saved = None
                if can_publish():
                    fallback_saved = await _fallback_save_media_on_403(
                        media=media, media_type=media_type, destination=destination, save_name=save_name, error=error)
                if fallback_saved is not None:
                    raw_saved = fallback_saved
                else:
                    logger.error(
                        "artifact save failed media_type=%s index=%s error_type=%s",
                        media_type, index, type(error).__name__)
                    failures.append(f"{type(error).__name__}:save")
                    continue
            if not can_publish():
                failures.append("media_owner_changed")
                break
            saved = _normalize_saved_paths(raw_saved, media_type)
            if saved is None:
                failures.append(f"item_{index}:unsupported_save_result")
                continue
            if _directory_identity(destination) != stage_identity:
                failures.append(f"item_{index}:destination_changed")
                continue
            used_paths: set[Path] = set()
            if expected_kind is not None:
                # Preserve thumbnails, but never count them as the main stream.
                thumbnails = {key: value for key, value in saved.items() if "thumb" in key.lower()}
                saved = {expected_kind: saved.get(expected_kind), **thumbnails}
            elif media_type == "video" and "video" not in saved:
                failures.append("video:no_saved_path")
            for kind, path in sorted(saved.items()):
                if not path:
                    if "thumb" in kind.lower():
                        continue
                    failures.append(f"{kind}:no_saved_path")
                    continue
                try:
                    stage_path = _staged_media_path(destination, path)
                    if stage_path in used_paths:
                        raise ValueError("duplicate saved media path")
                    used_paths.add(stage_path)
                    original_bytes = _media_file_snapshot(stage_path)
                    path = str(stage_path)
                except (OSError, ValueError):
                    failures.append(f"{kind}:unowned_saved_path")
                    continue
                artifact_kind = _saved_artifact_kind(media_type, kind)
                animated_video = False
                if media_type == "video" and artifact_kind == ArtifactKind.VIDEO:
                    detected_image_mime = detect_image_mime_type(path)
                    if detected_image_mime == "image/gif":
                        # Video GIF mode may return an animated GIF as its
                        # primary stream. Static previews do not prove video.
                        artifact_kind = ArtifactKind.IMAGE
                        try:
                            _decode_animated_video_gif(path)
                            animated_video = True
                        except _ImageVerificationError as error:
                            failures.append(f"{kind}:{error}")
                            continue
                    elif detected_image_mime:
                        # Some upstream responses return only a static preview under the video key.
                        failures.append(f"{kind}:content_signature")
                        artifact_kind = ArtifactKind.IMAGE
                if media_type == "video" and artifact_kind == ArtifactKind.VIDEO:
                    container = detect_av_mime_type(path)
                    if container == "video/mp4":
                        try:
                            path = _rename_music_suffix(path, ".mp4")
                        except OSError:
                            failures.append(f"{kind}:extension")
                            continue
                    tracks = track_probe(path) if container == "video/mp4" else None
                    if tracks is None or "video" not in tracks:
                        failures.append(f"{kind}:content_signature")
                        continue
                if media_type == "music" and expected_kind is not None and kind == expected_kind:
                    container = detect_av_mime_type(path)
                    # AVFoundation chooses parsers partly from the extension;
                    # normalize the container before probing its tracks.
                    provisional_suffix = (
                        ".mp4" if container == "video/mp4"
                        else ".wav" if container == "audio/wav"
                        else ".mp3"
                    )
                    if container:
                        try:
                            path = _rename_music_suffix(path, provisional_suffix)
                        except OSError:
                            failures.append(f"{kind}:extension")
                            continue
                    tracks = track_probe(path) if container else None
                    if not tracks:
                        failures.append(f"{kind}:content_signature")
                        continue
                    if expected_kind == "audio" and "audio" not in tracks:
                        failures.append(f"{kind}:audio_track_missing")
                        continue
                    if expected_kind not in tracks:
                        failures.append(f"{kind}:track_missing")
                    if container == "audio/mpeg" and "audio" in tracks:
                        mime_type, suffix, artifact_kind = "audio/mpeg", ".mp3", ArtifactKind.AUDIO
                    elif container == "audio/wav" and "audio" in tracks:
                        mime_type, suffix, artifact_kind = "audio/wav", ".wav", ArtifactKind.AUDIO
                    elif container == "video/mp4" and "video" in tracks:
                        mime_type, suffix, artifact_kind = "video/mp4", ".mp4", ArtifactKind.VIDEO
                    elif container == "video/mp4" and "audio" in tracks:
                        mime_type, suffix, artifact_kind = "audio/mp4", ".m4a", ArtifactKind.AUDIO
                    else:
                        failures.append(f"{kind}:content_signature")
                        continue
                    try:
                        path = _rename_music_suffix(path, suffix)
                    except OSError:
                        failures.append(f"{kind}:extension")
                        continue
                if artifact_kind == ArtifactKind.IMAGE:
                    path = _normalize_saved_image_extension(path)
                if "thumbnail" in kind.lower() or "thumb" in kind.lower() or (
                    media_type == "video" and artifact_kind == ArtifactKind.IMAGE
                ):
                    uri = getattr(media, "mp3_thumbnail", None) if "audio" in kind.lower() else getattr(media, "thumbnail", None)
                else:
                    uri = (getattr(media, "mp3_url", None) if expected_kind == "audio" else
                           getattr(media, "url", None)) if expected_kind is not None else _saved_artifact_uri(media, artifact_kind)
                uri = reusable_artifact_uri(uri)
                generated_image = media_type == "image" and artifact_kind == ArtifactKind.IMAGE
                try:
                    artifact = artifact_from_local_path(
                        artifact_kind,
                        path,
                        title=getattr(media, "title", None),
                        uri=uri,
                        source_chat_id=source_chat_id,
                        requested_backend=requested_model,
                        request_model=request_model,
                        effective_backend=effective_backend,
                        observed_backend=observed_backend,
                        duration_probe=duration_probe,
                        dimensions_probe=(_decode_generated_image if generated_image else
                                          _decode_animated_video_gif if animated_video else None),
                    )
                except _ImageVerificationError as error:
                    failures.append(f"{kind}:{error}")
                    continue
                if generated_image and artifact.state == ArtifactState.LOCAL:
                    artifact = _mark_image_decoded(artifact)
                if animated_video and artifact.state == ArtifactState.LOCAL:
                    artifact = replace(artifact, verification=replace(artifact.verification,
                        methods=(*artifact.verification.methods, "animated_video_gif")))
                if media_type == "music" and expected_kind is not None and kind == expected_kind and artifact.state == ArtifactState.LOCAL:
                    artifact = replace(artifact, mime_type=mime_type, verification=replace(
                        artifact.verification,
                        methods=(*artifact.verification.methods, "media_content_signature", "media_track_probe")
                    ))
                if media_type == "video" and artifact_kind == ArtifactKind.VIDEO and artifact.state == ArtifactState.LOCAL:
                    artifact = replace(artifact, mime_type="video/mp4", verification=replace(
                        artifact.verification, methods=(*artifact.verification.methods, "media_content_signature", "media_track_probe")
                    ))
                if artifact.state != ArtifactState.LOCAL:
                    failures.append(f"{kind}:verification")
                    continue
                try:
                    final_bytes = _media_file_snapshot(Path(path))
                    if ((final_bytes.size, final_bytes.digest, final_bytes.identity[:2])
                            != (original_bytes.size, original_bytes.digest, original_bytes.identity[:2])
                            or artifact.size_bytes != final_bytes.size):
                        raise ValueError("media changed during verification")
                except (OSError, ValueError):
                    failures.append(f"{kind}:verification")
                    continue
                saved_artifacts.append(replace(artifact, verification=replace(
                    artifact.verification, methods=(*artifact.verification.methods, "sha256_checked"),
                    details={**artifact.verification.details, "sha256": final_bytes.digest})))
            if not saved:
                failures.append(f"item_{index}:no_saved_path")
    return _MediaSaveOutcome(
        artifacts=tuple(saved_artifacts),
        failures=tuple(failures),
    )


def _response_media_items(response, media_type: str) -> list:
    if media_type == "image":
        images: list = response_image_items(response, generated_only=True)
        if getattr(response, "candidates", None) is None:
            return images or list(getattr(response, "media", None) or [])
        return images
    if media_type == "video":
        videos = list(getattr(response, "videos", None) or [])
        if videos:
            return videos
        return [
            item for item in response_image_items(response, generated_only=True)
            if getattr(item, "_mcp_asset_type", type(item).__name__) == "AnimatedGeneratedImage"
            or str(getattr(item, "title", "") or "").lower().endswith(".gif")
        ]
    return list(getattr(response, "media", None) or [])


def _normalize_saved_paths(saved, media_type: str) -> dict[str, str | None] | None:
    if isinstance(saved, (str, Path)):
        return {media_type: str(saved)}
    if isinstance(saved, Mapping):
        normalized: dict[str, str | None] = {}
        for kind, path in saved.items():
            if path is None:
                normalized[str(kind)] = None
            elif isinstance(path, (str, Path)):
                normalized[str(kind)] = str(path)
            else:
                return None
        return normalized
    return None


@dataclass(frozen=True)
class _MediaSaveOutcome:
    lines: tuple[str, ...] = ()
    artifacts: tuple[Artifact, ...] = ()
    failures: tuple[str, ...] = ()


def _saved_artifact_kind(media_type: str, saved_kind: str) -> ArtifactKind:
    normalized = saved_kind.lower()
    if "thumbnail" in normalized or "thumb" in normalized:
        return ArtifactKind.IMAGE
    if normalized in {"video", "mp4", "webm"}:
        return ArtifactKind.VIDEO
    if normalized in {"audio", "mp3", "music", "wav", "m4a"}:
        return ArtifactKind.AUDIO
    if normalized in {"image", "png", "jpg", "jpeg", "webp", "gif"}:
        return ArtifactKind.IMAGE
    if media_type == "music":
        return ArtifactKind.AUDIO
    if media_type == "image":
        return ArtifactKind.IMAGE
    return ArtifactKind.VIDEO


def _saved_artifact_uri(media, kind: ArtifactKind) -> str | None:
    if kind == ArtifactKind.AUDIO:
        return getattr(media, "mp3_url", None) or getattr(media, "url", None)
    return getattr(media, "url", None)
