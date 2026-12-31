"""Exact-account Notebook/source mutations with independent metadata read-back."""
from __future__ import annotations

from dataclasses import dataclass
import os
import stat
from typing import Any, Awaitable, Callable

from gemini_web_core.client_manager import ClientAuthenticationRequired
from gemini_web_core.client_manager import ClientRateLimited
from ..domain import DomainErrorCode, DomainResult
from gemini_web_core.domain.results import classify_exception, OperationState
from ..domain.notebook_admin import NotebookChange, NotebookFileSourceChange, NotebookRegisteredSourceChange, NotebookURLSourceChange
from gemini_web_core.infrastructure.account_identity import current_account_key
from gemini_web_core.infrastructure.notebook_admin import (
    NOTEBOOK_FILE_MAX_BYTES,
    NOTEBOOK_FILE_MIME,
    create_payload,
    get_payload,
    parse_source_created,
    source_create_payload,
    source_delete_payload,
    source_file_create_payload,
    source_url_create_payload,
    upload_source_file,
)
from gemini_web_core.services.deadlines import await_before_deadline
from ..tools.utils import validate_local_file_path
from .notebook_evidence import (
    is_native_notebook_identity, is_notebook_identity, notebook_account_scope, verify_project_catalog,
)


def _file_fingerprint(info: os.stat_result) -> tuple[int, ...]:
    return (info.st_dev, info.st_ino, info.st_mode, info.st_nlink, info.st_size,
            info.st_mtime_ns, info.st_ctime_ns)


def _verify_source_map(data: Any, notebook_id: str) -> dict[str, Any]:
    if (not isinstance(data, dict) or data.get("notebook_id") != notebook_id
            or not isinstance(data.get("title"), str) or not isinstance(data.get("sources"), list)):
        raise ValueError("Unverified Notebook metadata.")
    seen: set[str] = set()
    for row in data["sources"]:
        if (not isinstance(row, dict) or not is_notebook_identity(row.get("source_id"))
                or row["source_id"] in seen or not isinstance(row.get("title"), str)
                or type(row.get("state")) is not int
                or (row.get("mime") is not None and not isinstance(row["mime"], str))):
            raise ValueError("Unverified Notebook source map.")
        seen.add(row["source_id"])
    return data


def _text_source_result(notebook_id: str, source: dict[str, Any], *, title: str,
                        exact_receipt: bool) -> DomainResult[NotebookRegisteredSourceChange]:
    state = source["state"]
    metadata_matches = (source["title"] == title and source.get("mime") in (None, NOTEBOOK_FILE_MIME)
                        and source.get("source_url") in (None, "")
                        and source.get("source_upload_reference") in (None, "")
                        and source.get("source_url_shape_valid", True) is True
                        and source.get("source_upload_shape_valid", True) is True)
    change = NotebookRegisteredSourceChange(
        notebook_id, source["source_id"], exact_receipt and metadata_matches,
        True if exact_receipt else None, source_state=state,
    )
    if not metadata_matches:
        return DomainResult.failure(
            DomainErrorCode.VERIFICATION_FAILED, "The observed source metadata differs from the text request.",
            data=change, verification_status="source_metadata_mismatch",
        )
    if not exact_receipt:
        if state not in {1, 2, 4}:
            return DomainResult.failure(DomainErrorCode.VERIFICATION_FAILED,
                                        "Matching metadata was observed, but its indexing state is not successful.",
                                        data=change, verification_status="source_observation_failed")
        # A uniquely matching new title is useful observation, but concurrent
        # creation cannot prove this operation registered that exact source.
        return DomainResult.success(
            change, operation_state=OperationState.ACCEPTED,
            verification_status="source_metadata_observed_without_receipt",
        )
    if state in {1, 4}:
        return DomainResult.success(change, operation_state=OperationState.ACCEPTED,
                                    verification_status="source_processing")
    if state == 2:
        return DomainResult.success(change, verification_status="source_text_metadata_verified")
    if state == 3:
        return DomainResult.failure(DomainErrorCode.UPSTREAM_REJECTED, "Gemini rejected indexing the Notebook source.",
                                    data=change, verification_status="source_ingestion_failed")
    return DomainResult.failure(DomainErrorCode.VERIFICATION_FAILED, "Gemini returned an unrecognized Notebook source state.",
                                data=change, verification_status="source_state_unrecognized")


@dataclass(frozen=True)
class NotebookAdminDependencies:
    client_provider: Callable[[], Any]
    client_initializer: Callable[[], Awaitable[Any]]
    request: Callable[..., Awaitable[Any]]
    list_projects: Callable[..., Awaitable[Any]]
    account_key_provider: Callable[[], str | None] = current_account_key
    upload_file: Callable[..., Awaitable[str]] = upload_source_file


def _read_source_file(file_path: str) -> bytes:
    if not isinstance(file_path, str):
        raise ValueError("Invalid Notebook source path.")
    valid, path = validate_local_file_path(file_path, allowed_extensions={".txt"}, max_bytes=NOTEBOOK_FILE_MAX_BYTES)
    if not valid:
        raise ValueError("Invalid Notebook source path.")
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    try:
        path_before = os.lstat(path)
        if not stat.S_ISREG(path_before.st_mode) or not 1 <= path_before.st_size <= NOTEBOOK_FILE_MAX_BYTES:
            raise ValueError("Invalid Notebook source file.")
        with os.fdopen(os.open(path, flags), "rb") as file:
            before = os.fstat(file.fileno())
            if _file_fingerprint(path_before) != _file_fingerprint(before):
                raise ValueError("Invalid Notebook source file.")
            content = file.read(before.st_size + 1)
            after = os.fstat(file.fileno())
            path_after = os.lstat(path)
        if (len(content) != before.st_size
                or _file_fingerprint(before) != _file_fingerprint(after)
                or _file_fingerprint(before) != _file_fingerprint(path_after)
                or b"\x00" in content or not content.decode("utf-8-sig").strip()):
            raise ValueError("Invalid Notebook source file.")
        return content
    except (OSError, UnicodeError):
        raise ValueError("Invalid Notebook source file.") from None


def _registered_source_result(notebook_id: str, source_id: str, source: dict[str, Any], *,
                              title: str, expected_location: str, file_source: bool) -> DomainResult[NotebookRegisteredSourceChange]:
    state = source.get("state")
    location_field = "source_upload_reference" if file_source else "source_url"
    shape_field = "source_upload_shape_valid" if file_source else "source_url_shape_valid"
    observed_location = source.get(location_field)
    observed_state = state if type(state) is int else None
    valid = (observed_state is not None and source.get(shape_field, True) is True
             and (observed_location is None or isinstance(observed_location, str)))
    location_verified = valid and observed_location == expected_location
    mime_matches = not file_source or all(source.get(key) in (None, NOTEBOOK_FILE_MIME)
                                          for key in ("mime", "source_upload_mime"))
    other_location = "source_url" if file_source else "source_upload_reference"
    other_shape = "source_url_shape_valid" if file_source else "source_upload_shape_valid"
    kind_matches = source.get(other_location) in (None, "") and source.get(other_shape, True) is True
    metadata_verified = (valid and source.get("title") == title and mime_matches and kind_matches
                         and (observed_location is None or location_verified))
    change: NotebookRegisteredSourceChange
    if file_source:
        change = NotebookFileSourceChange(notebook_id, source_id, metadata_verified, True,
                                         source_state=observed_state, upload_reference_verified=location_verified)
    else:
        change = NotebookURLSourceChange(notebook_id, source_id, metadata_verified, True,
                                         source_state=observed_state, url_verified=location_verified)
    if not valid:
        return DomainResult.failure(
            DomainErrorCode.UPSTREAM_CHANGED, "The Notebook source metadata could not be verified.",
            data=change, verification_status="source_metadata_unverified",
        )
    if not metadata_verified:
        return DomainResult.failure(
            DomainErrorCode.VERIFICATION_FAILED, "The added source metadata differs from the request.",
            data=change, verification_status="source_metadata_mismatch",
        )
    if state in {1, 4}:
        return DomainResult.success(change, operation_state=OperationState.ACCEPTED,
                                    verification_status="source_processing")
    if state == 2:
        if file_source:
            verification_status = "source_file_ready_verified" if location_verified else "source_file_reference_unobserved"
        else:
            verification_status = "source_url_ready_verified" if location_verified else "source_url_unobserved"
        return DomainResult.success(
            change, operation_state=OperationState.COMPLETED if location_verified else OperationState.ACCEPTED,
            verification_status=verification_status,
        )
    if state == 3:
        return DomainResult.failure(
            DomainErrorCode.UPSTREAM_REJECTED, "Gemini rejected indexing the Notebook source.",
            data=change, verification_status="source_ingestion_failed",
        )
    return DomainResult.failure(
        DomainErrorCode.VERIFICATION_FAILED, "Gemini returned an unrecognized Notebook source state.",
        data=change, verification_status="source_state_unrecognized",
    )


class NotebookAdminService:
    def __init__(self, dependencies: NotebookAdminDependencies) -> None:
        self.deps = dependencies

    async def run(self, action: str, *, notebook_id: str | None = None, source_id: str | None = None,
                  title: str | None = None, text: str | None = None, url: str | None = None,
                  file_path: str | None = None, limit: int = 20, offset: int = 0) -> DomainResult[Any]:
        file_content: bytes | None = None
        file_owner: str | None = None
        try:
            if type(limit) is not int or not 1 <= limit <= 100 or type(offset) is not int or not 0 <= offset <= 10000:
                raise ValueError
            if notebook_id is not None and not is_native_notebook_identity(notebook_id):
                raise ValueError
            if source_id is not None and not is_notebook_identity(source_id):
                raise ValueError
            if action != "add_source" and (url is not None or file_path is not None):
                raise ValueError
            if action == "create":
                if notebook_id is not None or source_id is not None or text is not None:
                    raise ValueError
                create_payload(title=title or "")
            elif action in {"get", "list_sources", "delete"}:
                get_payload(notebook_id=notebook_id or "")
                if source_id is not None or title is not None or text is not None:
                    raise ValueError
            elif action == "add_source":
                if source_id is not None or sum(value is not None for value in (text, url, file_path)) != 1:
                    raise ValueError
                if url is not None:
                    source_url_create_payload(notebook_id=notebook_id or "", title=title or "", url=url)
                elif file_path is not None:
                    get_payload(notebook_id=notebook_id or "")
                    if not isinstance(title, str) or not title.strip() or len(title) > 256:
                        raise ValueError
                    file_owner = self.deps.account_key_provider()
                    file_content = _read_source_file(file_path)
                else:
                    source_create_payload(notebook_id=notebook_id or "", title=title or "", text=text or "")
            elif action == "delete_source":
                get_payload(notebook_id=notebook_id or "")
                source_delete_payload(source_id=source_id or "")
                if title is not None or text is not None:
                    raise ValueError
            else:
                raise ValueError
        except ValueError:
            return DomainResult.failure(DomainErrorCode.INVALID_ARGUMENT, "Invalid Notebook request.")
        owner = self.deps.account_key_provider()
        if file_content is not None and owner != file_owner:
            return DomainResult.failure(DomainErrorCode.AUTH_REQUIRED, "Gemini account changed or is unavailable.",
                                        verification_status="account_mismatch")
        sent = False
        actual_id, actual_source = notebook_id, source_id
        change_type: type[NotebookChange] = NotebookChange
        if file_content is not None:
            change_type = NotebookFileSourceChange
        elif url is not None:
            change_type = NotebookURLSourceChange
        elif action == "add_source":
            change_type = NotebookRegisteredSourceChange

        def account_failure(status: str) -> DomainResult[Any]:
            return DomainResult.failure(DomainErrorCode.AUTH_REQUIRED, "Gemini account changed or is unavailable.",
                                        verification_status=status)

        def generic_rejection(result: Any) -> DomainResult[Any] | None:
            if result.status == "rejected":
                return DomainResult.failure(
                    DomainErrorCode.UPSTREAM_REJECTED, "Gemini rejected the Notebook mutation.",
                    data=change_type(actual_id, actual_source, False, None), verification_status="mutation_rejected",
                )
            if result.status not in {"success", "empty"}:
                raise ValueError("Unverified Notebook mutation receipt.")
            return None

        try:
            try:
                await await_before_deadline(self.deps.client_initializer(), timeout=30)
            except ClientAuthenticationRequired:
                return DomainResult.failure(DomainErrorCode.AUTH_REQUIRED, "Gemini authentication is required.",
                                            verification_status="authentication_required")
            except ClientRateLimited:
                if owner is not None and self.deps.account_key_provider() != owner:
                    return account_failure("account_mismatch")
                return DomainResult.failure(DomainErrorCode.RATE_LIMITED,
                                            "The upstream service temporarily limited requests.",
                                            retryable=True, verification_status="rate_limited")
            current = self.deps.account_key_provider()
            if not current or (owner and owner != current):
                return account_failure("account_mismatch")
            owner = current
            client = self.deps.client_provider()
            def fence() -> None:
                if self.deps.account_key_provider() != owner:
                    raise PermissionError("Gemini account changed or is unavailable.")
            fence()
            async def request(key: str, **kw: Any) -> Any:
                async def issue() -> Any:
                    fence()
                    return await self.deps.request(client, key, expected_account=owner, **kw)
                result = await await_before_deadline(issue(), timeout=35)
                fence()
                return result
            async def get(identifier: str) -> dict[str, Any]:
                result = await request("notebook_admin.get", notebook_id=identifier)
                if result.status != "success":
                    raise ValueError("Unverified Notebook metadata.")
                return _verify_source_map(result.value, identifier)
            async def projects() -> list[dict[str, Any]]:
                fence()
                with notebook_account_scope(owner, self.deps.account_key_provider):
                    rows, _diagnostic = await await_before_deadline(self.deps.list_projects(client), timeout=35)
                fence()
                return verify_project_catalog(rows)
            async def require_notebook(identifier: str) -> None:
                matches = [row for row in await projects() if row["id"] == identifier]
                if (len(matches) != 1 or type(matches[0].get("project_type")) is not int
                        or matches[0]["project_type"] != 2 or type(matches[0].get("project_subtype")) is not int
                        or matches[0]["project_subtype"] != 1):
                    raise ValueError
            existing_projects: set[str] = set()
            if action == "create":
                existing_projects = {row["id"] for row in await projects()}
            else:
                await require_notebook(notebook_id or "")
            if action in {"get", "list_sources"}:
                data = await get(notebook_id or "")
                sources = data["sources"]
                page = [{key: item.get(key) for key in ("source_id", "title", "state", "mime")}
                        for item in sources[offset:offset + limit]]
                end = offset + len(page)
                result = {"notebook_id": data["notebook_id"], "sources": page, "source_count": len(sources),
                          "offset": offset, "next_offset": end if end < len(sources) else None}
                if action == "get":
                    result["title"] = data["title"]
                return DomainResult.success(result, verification_status="fresh_read")
            before = await get(notebook_id or "") if action != "create" else None
            if action == "delete_source":
                assert before is not None
                if not any(x["source_id"] == source_id for x in before["sources"]):
                    raise ValueError
            upload_reference = None
            if file_content is not None:
                async def upload() -> str:
                    fence()
                    return await self.deps.upload_file(client, file_content, expected_account=owner)

                try:
                    upload_reference = await await_before_deadline(upload(), timeout=35)
                    fence()
                    source_file_create_payload(notebook_id=notebook_id or "", title=title or "",
                                               upload_reference=upload_reference)
                except Exception:
                    if self.deps.account_key_provider() != owner:
                        return account_failure("source_upload_unverified")
                    return DomainResult.failure(
                        DomainErrorCode.UPSTREAM_CHANGED, "Notebook file upload could not be verified.",
                        data=change_type(notebook_id, None, False, None), verification_status="source_upload_unverified",
                    )
            sent = True
            if action == "create":
                result = await request("notebook_admin.create", title=title or "")
                rejected = generic_rejection(result)
                if rejected is not None:
                    return rejected
                if result.status != "success" or not is_native_notebook_identity(result.value):
                    raise ValueError("Unverified Notebook creation receipt.")
                if result.value in existing_projects:
                    return DomainResult.failure(
                        DomainErrorCode.VERIFICATION_FAILED, "The creation receipt refers to an existing Notebook.",
                        data=NotebookChange(None, None, False, None), verification_status="notebook_identity_unverified",
                    )
                actual_id = result.value
                after = await get(actual_id)
                await require_notebook(actual_id)
                verified = after["title"] == title
            elif action == "add_source" and (url is not None or upload_reference is not None):
                assert before is not None and notebook_id is not None and title is not None
                if upload_reference is not None:
                    receipt = await request("notebook_admin.source_create_file", notebook_id=notebook_id,
                                            title=title, upload_reference=upload_reference)
                else:
                    receipt = await request("notebook_admin.source_create_url", notebook_id=notebook_id,
                                            title=title, url=url)
                if receipt.status == "rejected":
                    return DomainResult.failure(
                        DomainErrorCode.UPSTREAM_REJECTED, "Gemini rejected the Notebook source request.",
                        data=change_type(notebook_id, None, False, None),
                        verification_status="source_create_rejected",
                    )
                if receipt.status != "success" or not is_notebook_identity(receipt.value):
                    raise ValueError
                if any(item["source_id"] == receipt.value for item in before["sources"]):
                    return DomainResult.failure(
                        DomainErrorCode.VERIFICATION_FAILED, "The creation receipt refers to an existing Notebook source.",
                        data=change_type(notebook_id, None, False, None),
                        verification_status="source_identity_unverified",
                    )
                actual_source = receipt.value
                after = await get(notebook_id)
                exact = [item for item in after["sources"] if item["source_id"] == actual_source]
                if len(exact) != 1:
                    return DomainResult.failure(
                        DomainErrorCode.VERIFICATION_FAILED, "The new Notebook source could not be read back.",
                        data=change_type(notebook_id, actual_source, False, None),
                        verification_status="mutation_unverified",
                    )
                return _registered_source_result(notebook_id, actual_source, exact[0], title=title,
                                                 expected_location=upload_reference or url or "",
                                                 file_source=upload_reference is not None)
            elif action == "add_source":
                assert before is not None and notebook_id is not None and title is not None
                receipt = await request("notebook_admin.source_create", notebook_id=notebook_id, title=title, text=text)
                rejected = generic_rejection(receipt)
                if rejected is not None:
                    return rejected
                old = {x["source_id"] for x in before["sources"]}
                # Reuse the core's observed exact source-receipt parser. Do
                # not infer a new wire layout from an otherwise generic ack.
                parsed_receipt = parse_source_created(receipt.value, notebook_id=notebook_id)
                exact_receipt = parsed_receipt.status == "success" and is_notebook_identity(parsed_receipt.value)
                if exact_receipt:
                    if parsed_receipt.value in old:
                        return DomainResult.failure(
                            DomainErrorCode.VERIFICATION_FAILED, "The creation receipt refers to an existing Notebook source.",
                            data=change_type(notebook_id, None, False, None), verification_status="source_identity_unverified",
                        )
                    actual_source = parsed_receipt.value
                elif receipt.status == "success" and receipt.value not in (None, []):
                    # Nonempty but unrecognized receipts may refer to a
                    # different source/project. Do not attribute a title diff.
                    raise ValueError("Unverified text source receipt.")
                after = await get(notebook_id)
                new = [x for x in after["sources"] if x["source_id"] not in old
                       and (x["source_id"] == actual_source if exact_receipt else x["title"] == title)]
                if len(new) != 1:
                    return DomainResult.failure(
                        DomainErrorCode.VERIFICATION_FAILED, "The Notebook text source could not be read back.",
                        data=change_type(notebook_id, actual_source, False, None), verification_status="mutation_unverified",
                    )
                return _text_source_result(notebook_id, new[0], title=title, exact_receipt=exact_receipt)
            elif action == "delete_source":
                rejected = generic_rejection(await request("notebook_admin.source_delete", source_id=source_id))
                if rejected is not None:
                    return rejected
                after = await get(notebook_id or "")
                verified = all(x["source_id"] != source_id for x in after["sources"])
            else:
                rejected = generic_rejection(await request("notebook_admin.delete", notebook_id=notebook_id))
                if rejected is not None:
                    return rejected
                verified = all(x["id"] != notebook_id for x in await projects())
            change = NotebookChange(actual_id, actual_source, bool(verified), True if verified else None)
            if verified:
                return DomainResult.success(change, verification_status="independent_metadata_readback")
            return DomainResult.failure(DomainErrorCode.VERIFICATION_FAILED, "Notebook mutation could not be verified.",
                                        data=change, verification_status="mutation_unverified")
        except ClientRateLimited:
            if self.deps.account_key_provider() != owner:
                return account_failure("mutation_unverified" if sent else "read_unverified")
            safe_data = change_type(actual_id, actual_source, False, None) if sent and self.deps.account_key_provider() == owner else None
            return DomainResult.failure(DomainErrorCode.RATE_LIMITED,
                                        "The upstream service temporarily limited requests.",
                                        data=safe_data, retryable=True, verification_status="rate_limited")
        except Exception as error:
            if isinstance(error, PermissionError) or self.deps.account_key_provider() != owner:
                return account_failure("mutation_unverified" if sent else "read_unverified")
            if classify_exception(error).error_code == "RATE_LIMITED":
                safe_data = change_type(actual_id, actual_source, False, None) if sent and self.deps.account_key_provider() == owner else None
                return DomainResult.failure(DomainErrorCode.RATE_LIMITED,
                                            "The upstream service temporarily limited requests.",
                                            data=safe_data, retryable=True, verification_status="rate_limited")
            safe_data = change_type(actual_id, actual_source, False, None) if sent and self.deps.account_key_provider() == owner else None
            return DomainResult.failure(DomainErrorCode.UPSTREAM_CHANGED, "Notebook operation could not be verified.",
                                        data=safe_data, verification_status="mutation_unverified" if sent else "read_unverified")
