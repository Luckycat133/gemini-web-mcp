"""Verified account-bound native Skill metadata and one-shot mutations."""

from __future__ import annotations

from dataclasses import dataclass, replace
import io
import json
import re
import unicodedata
import zipfile
from typing import Any, Awaitable, Callable

from gemini_web_core.client_manager import ClientAuthenticationRequired, ClientRateLimited
from ..domain import DomainErrorCode, DomainResult
from gemini_web_core.domain.results import classify_exception
from gemini_web_core.domain.managed_skills import ManagedSkill, ManagedSkillMutation, ManagedSkillPage
from gemini_web_core.infrastructure.account_identity import current_account_key
from gemini_web_core.services.deadlines import await_before_deadline
from .customization_evidence import CustomizationAccount, account_identity, is_customization_id
from .managed_skill_transport import SkillMutationRejected, is_skill_upload_handle, skill_rejection_message


def _valid_title(value: object) -> bool:
    return (isinstance(value, str) and 1 <= len(value) <= 64
            and re.fullmatch(r"[a-z0-9]+(?:-[a-z0-9]+)*", value) is not None)


def _valid_text(value: object, maximum: int) -> bool:
    return (isinstance(value, str) and bool(value.strip()) and len(value) <= maximum
            and all(unicodedata.category(c) not in {"Cc", "Cs"} or c in "\n\t" for c in value))


def _skill_description_yaml(description: str) -> str:
    """Preserve the exact string in YAML, including scalar-like text and breaks."""
    if (re.fullmatch(r"[A-Za-z][A-Za-z0-9 ._-]*", description)
            and description == description.strip()
            and description.casefold() not in {"true", "false", "yes", "no", "on", "off", "null", "y", "n"}):
        return description
    # JSON double-quoted strings are YAML-compatible and avoid block-scalar
    # chomp/folding or implicit bool/number/null interpretation.
    return json.dumps(description, ensure_ascii=False).replace("\u2028", "\\u2028").replace("\u2029", "\\u2029")


def _skill_archive(title: str, description: str, instructions: str) -> bytes:
    if not _valid_title(title) or not _valid_text(description, 800) or not _valid_text(instructions, 20000):
        raise ValueError("Skill content is not safely editable.")
    content = f"---\nname: {title}\ndescription: {_skill_description_yaml(description)}\n---\n{instructions}"
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("SKILL.md", content)
    return buffer.getvalue()


def _verified_skill(value: Any, identity: str | None = None) -> ManagedSkill:
    if (not isinstance(value, ManagedSkill) or not is_customization_id(value.skill_id)
            or (identity is not None and value.skill_id != identity)
            or not isinstance(value.title, str) or len(value.title) > 256
            or not isinstance(value.description, str) or len(value.description) > 800
            or (value.enabled is not None and type(value.enabled) is not bool)
            or (value.version_id is not None and not is_customization_id(value.version_id))
            or (value.instructions is not None and not isinstance(value.instructions, str))
            or type(value.plain_editable) is not bool):
        raise ValueError("Skill metadata could not be verified.")
    return value


def _verified_catalog(value: Any) -> tuple[ManagedSkill, ...]:
    if not isinstance(value, tuple):
        raise ValueError("Skill catalog could not be verified.")
    items = tuple(_verified_skill(item) for item in value)
    if len({item.skill_id for item in items}) != len(items):
        raise ValueError("Skill catalog identities are ambiguous.")
    return items


@dataclass(frozen=True)
class ManagedSkillDependencies:
    client_provider: Callable[[], Any]
    client_initializer: Callable[[], Awaitable[Any]]
    read: Callable[..., Awaitable[Any]]
    account_key_provider: Callable[[], str | None] = current_account_key
    upload: Callable[..., Awaitable[str]] | None = None
    mutate: Callable[..., Awaitable[Any]] | None = None


class ManagedSkillService:
    def __init__(self, dependencies: ManagedSkillDependencies) -> None:
        self._deps = dependencies

    @staticmethod
    def _account_failure(status: str = "account_mismatch") -> DomainResult[Any]:
        return DomainResult.failure(DomainErrorCode.AUTH_REQUIRED, "Gemini account changed or is unavailable.",
                                    verification_status=status)

    @staticmethod
    def _rate_limited(*, data: ManagedSkillMutation | None = None, dispatched: bool = False) -> DomainResult[Any]:
        return DomainResult.failure(DomainErrorCode.RATE_LIMITED, "The upstream service temporarily limited requests.",
                                    data=data, retryable=not dispatched, verification_status="rate_limited")

    async def _prepare_client(self) -> tuple[CustomizationAccount, Any] | DomainResult[Any]:
        previous = account_identity(self._deps.account_key_provider)
        try:
            await await_before_deadline(self._deps.client_initializer(), timeout=30)
        except Exception as error:
            if previous is not None and account_identity(self._deps.account_key_provider) != previous:
                return self._account_failure()
            if isinstance(error, ClientAuthenticationRequired):
                return self._account_failure("authentication_required")
            if isinstance(error, ClientRateLimited) or classify_exception(error).error_code == "RATE_LIMITED":
                return self._rate_limited()
            return DomainResult.failure(DomainErrorCode.UPSTREAM_CHANGED, "Skill client could not be initialized.",
                                        verification_status="preflight_unverified")
        owner = account_identity(self._deps.account_key_provider)
        if not owner or (previous is not None and owner != previous):
            return self._account_failure()
        account = CustomizationAccount(owner, self._deps.account_key_provider)
        try:
            account.check()
            client = self._deps.client_provider()
            account.check()
        except Exception:
            if account_identity(self._deps.account_key_provider) != owner:
                return self._account_failure()
            return DomainResult.failure(DomainErrorCode.UPSTREAM_CHANGED, "Skill client is unavailable.",
                                        verification_status="preflight_unverified")
        return account, client

    async def _get(self, account: CustomizationAccount, client: Any, skill_id: str, *,
                   include_instructions: bool) -> ManagedSkill:
        value = await account.invoke(self._deps.read, client, "managed_skills.get", skill_id=skill_id,
                                     include_instructions=include_instructions, timeout=35)
        return _verified_skill(value, skill_id)

    async def _catalog(self, account: CustomizationAccount, client: Any) -> tuple[ManagedSkill, ...]:
        value = await account.invoke(self._deps.read, client, "managed_skills.list", skill_id=None,
                                     include_instructions=False, timeout=35)
        return _verified_catalog(value)

    async def read(self, *, skill_id: str | None = None, include_instructions: bool = False,
                   limit: int = 20, offset: int = 0, max_chars: int = 4000) -> DomainResult[Any]:
        if (type(include_instructions) is not bool or type(limit) is not int or not 1 <= limit <= 100
                or type(offset) is not int or not 0 <= offset <= 10000
                or type(max_chars) is not int or not 1 <= max_chars <= 20000
                or (skill_id is not None and not is_customization_id(skill_id))
                or (include_instructions and skill_id is None)):
            return DomainResult.failure(DomainErrorCode.INVALID_ARGUMENT, "Invalid Skill read arguments.")
        session = await self._prepare_client()
        if isinstance(session, DomainResult):
            return session
        account, client = session
        try:
            if skill_id is not None:
                value = await self._get(account, client, skill_id, include_instructions=include_instructions)
                text = value.instructions if include_instructions else None
                if include_instructions and text is None:
                    return DomainResult.failure(DomainErrorCode.VERIFICATION_FAILED, "Skill instructions were not observed.",
                                                verification_status="instructions_unobserved")
                truncated = text is not None and len(text) > max_chars
                value = replace(value, instructions=text[:max_chars] if text is not None else None)
                account.check()
                return DomainResult.success(value, verification_status="fresh_read", details={"instructions_truncated": truncated})
            records = await self._catalog(account, client)
            items = tuple(replace(item, instructions=None) for item in records[offset:offset + limit])
            end = offset + len(items)
            account.check()
            return DomainResult.success(ManagedSkillPage(items, len(records), offset, end if end < len(records) else None),
                                        verification_status="fresh_read")
        except Exception as error:
            if isinstance(error, PermissionError) or account_identity(self._deps.account_key_provider) != account.owner:
                return self._account_failure()
            if isinstance(error, ClientRateLimited) or classify_exception(error).error_code == "RATE_LIMITED":
                return self._rate_limited()
            return DomainResult.failure(DomainErrorCode.UPSTREAM_CHANGED, "Skill metadata could not be verified.",
                                        verification_status="read_unverified")

    async def mutate(self, action: str, *, skill_id: str | None = None, title: str | None = None,
                     description: str | None = None, instructions: str | None = None,
                     enabled: bool | None = None) -> DomainResult[Any]:
        if (action not in {"create", "update", "enable", "delete"}
                or (action == "create" and skill_id is not None)
                or (action != "create" and not is_customization_id(skill_id))
                or (action == "enable" and type(enabled) is not bool)
                or (action != "enable" and enabled is not None)
                or (action in {"enable", "delete"} and any(x is not None for x in (title, description, instructions)))
                or (title is not None and not _valid_title(title))
                or (description is not None and not _valid_text(description, 800))
                or (instructions is not None and not _valid_text(instructions, 20000))
                or (action == "create" and any(x is None for x in (title, description, instructions)))
                or (action == "update" and all(x is None for x in (title, description, instructions)))):
            return DomainResult.failure(DomainErrorCode.INVALID_ARGUMENT, "Invalid Skill mutation arguments.")
        if self._deps.mutate is None or (action in {"create", "update"} and self._deps.upload is None):
            return DomainResult.failure(DomainErrorCode.CAPABILITY_UNAVAILABLE, "Skill mutation transport is unavailable.")
        session = await self._prepare_client()
        if isinstance(session, DomainResult):
            return session
        account, client = session
        dispatched = False
        returned_id = skill_id
        before: ManagedSkill | None = None
        try:
            existing_ids: set[str] = set()
            if action == "create":
                catalog = await self._catalog(account, client)
                existing_ids.update(item.skill_id for item in catalog)
                if any(item.title == title for item in catalog):
                    return DomainResult.failure(DomainErrorCode.VERIFICATION_FAILED, "A Skill with this name already exists.",
                                                verification_status="skill_name_conflict")
            else:
                assert skill_id is not None
                before = await self._get(account, client, skill_id, include_instructions=action == "update")
            if action == "update":
                assert before is not None
                if not before.plain_editable or before.instructions is None or before.enabled is None:
                    return DomainResult.failure(DomainErrorCode.CAPABILITY_UNAVAILABLE,
                                                "This Skill has unverified attached content or state and cannot be safely updated.")
                title = title if title is not None else before.title
                description = description if description is not None else before.description
                instructions = instructions if instructions is not None else before.instructions
                if not _valid_title(title) or not _valid_text(description, 800) or not _valid_text(instructions, 20000):
                    return DomainResult.failure(DomainErrorCode.CAPABILITY_UNAVAILABLE, "Existing Skill content cannot be safely edited.")
                if (title, description, instructions) == (before.title, before.description, before.instructions):
                    account.check()
                    return DomainResult.success(ManagedSkillMutation(skill_id, action, True, False),
                                                verification_status="verified_noop")
            elif action == "enable" and before is not None and before.enabled is enabled:
                account.check()
                return DomainResult.success(ManagedSkillMutation(skill_id, action, True, False),
                                            verification_status="verified_noop")

            uploaded: str | None = None
            if action in {"create", "update"}:
                assert self._deps.upload is not None
                assert title is not None and description is not None and instructions is not None
                content = _skill_archive(title, description, instructions)
                uploaded = await account.invoke(self._deps.upload, client, content, f"{title}.zip", timeout=65)
                if not is_skill_upload_handle(uploaded):
                    raise ValueError("Skill upload identity could not be verified.")
                # The archive upload is asynchronous. Refresh the observed
                # identity/state immediately before the exact mutation.
                if action == "create":
                    catalog = await self._catalog(account, client)
                    existing_ids.update(item.skill_id for item in catalog)
                    if any(item.title == title for item in catalog):
                        return DomainResult.failure(DomainErrorCode.VERIFICATION_FAILED, "A Skill with this name now exists.",
                                                    verification_status="skill_name_conflict")
                else:
                    assert skill_id is not None and before is not None
                    fresh = await self._get(account, client, skill_id, include_instructions=True)
                    if fresh != before:
                        return DomainResult.failure(DomainErrorCode.VERIFICATION_FAILED, "The Skill changed before the update.",
                                                    verification_status="stale_skill_preflight")

            dispatched = True
            result = await account.invoke(self._deps.mutate, client, action, skill_id=skill_id, upload_handle=uploaded,
                                          enabled=enabled if action == "enable" else (before.enabled if before else True),
                                          timeout=30)
            if action in {"create", "update"}:
                if not is_customization_id(result) or (action == "update" and result != skill_id):
                    raise ValueError("Skill mutation receipt was not verified.")
                if action == "create":
                    if result in existing_ids:
                        return DomainResult.failure(DomainErrorCode.VERIFICATION_FAILED, "The receipt names an existing Skill.",
                                                    data=ManagedSkillMutation(None, action, False, None),
                                                    verification_status="existing_mutation_id")
                    returned_id = result
            elif result is not None:
                raise ValueError("Unexpected Skill mutation receipt.")

            if action == "delete":
                after_catalog = await self._catalog(account, client)
                verified = all(item.skill_id != skill_id for item in after_catalog)
            else:
                assert returned_id is not None
                after = await self._get(account, client, returned_id, include_instructions=action in {"create", "update"})
                if action in {"create", "update"}:
                    verified = (after.title == title and after.description == description and after.instructions == instructions
                                and after.enabled is (before.enabled if before else True) and after.plain_editable)
                else:
                    assert before is not None
                    verified = (after.enabled is enabled and after.title == before.title and after.description == before.description)
            account.check()
            changed = True if verified and not (action == "enable" and before is not None and before.enabled is None) else None
            data = ManagedSkillMutation(returned_id, action, bool(verified), changed)
            if verified:
                return DomainResult.success(data, verification_status="independent_readback")
            return DomainResult.failure(DomainErrorCode.VERIFICATION_FAILED, "Skill mutation could not be verified.",
                                        data=data, verification_status="mutation_unverified")
        except Exception as error:
            if isinstance(error, PermissionError) or account_identity(self._deps.account_key_provider) != account.owner:
                return self._account_failure("mutation_unverified" if dispatched else "account_mismatch")
            failure_data = ManagedSkillMutation(returned_id, action, False, None) if dispatched else None
            if isinstance(error, ClientRateLimited) or classify_exception(error).error_code == "RATE_LIMITED":
                return self._rate_limited(data=failure_data, dispatched=dispatched)
            if isinstance(error, SkillMutationRejected):
                return DomainResult.failure(DomainErrorCode.UPSTREAM_REJECTED, skill_rejection_message(error.bard_code),
                                            data=failure_data, verification_status="mutation_rejected")
            return DomainResult.failure(DomainErrorCode.UPSTREAM_CHANGED, "Skill mutation outcome is unavailable.",
                                        data=failure_data, verification_status="mutation_unverified" if dispatched else "preflight_unverified")
