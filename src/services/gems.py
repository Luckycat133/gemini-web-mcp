"""Gem management with strict read-back verification for every mutation."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any, Callable

from gemini_web_core.infrastructure.account_identity import current_account_key
from gemini_web_core.client_manager import ClientRateLimited

from gemini_web_core.infrastructure.rpc_contracts import execute_contract, get_contract
from gemini_web_core.infrastructure.rpc_parsers import parse_contract_body, parse_rpc_envelope
from .customization_evidence import CustomizationAccount, current_customization_account, is_customization_id

_GEM_FIELDS = {"name": ("name",), "description": ("description",), "instructions": ("prompt", "instructions")}



class GemMutationNotVerified(RuntimeError):
    """A Gem mutation was accepted but its requested state was not observed."""

    def __init__(
        self,
        operation: str,
        *,
        gem_id: str = "",
        verification_status: str,
        mismatched_fields: list[str] | None = None,
    ) -> None:
        self.operation = operation
        self.gem_id = gem_id
        self.verification_status = verification_status
        self.mismatched_fields = tuple(mismatched_fields or ())

        if verification_status in {"preflight_unverified", "target_not_found"}:
            message = f"Gem 目标或目录未获验证，未提交变更；verification_status={verification_status}。请核对自建 Gem 列表。"
        elif verification_status == "existing_mutation_id":
            message = "Gem 创建回执指向已存在的 ID，不能确认新建；verification_status=existing_mutation_id。"
        elif operation == "create":
            mismatch = (
                f"mismatched_fields={','.join(self.mismatched_fields)}；"
                if self.mismatched_fields
                else ""
            )
            if gem_id:
                message = (
                    f"Gem 创建请求返回 ID {gem_id}，但读回验证未通过；"
                    f"{mismatch}verification_status={verification_status}。请重新列出 Gems 核对。"
                )
            else:
                message = (
                    "Gem 创建请求未返回可用 ID，无法确认已创建；"
                    f"verification_status={verification_status}。"
                )
        elif operation == "update":
            mismatch = (
                f" mismatched_fields={','.join(self.mismatched_fields)};"
                if self.mismatched_fields
                else ""
            )
            # Keep the historical phrase in quotes for old text-only callers
            # while explicitly stating that the success claim is unverified.
            message = (
                f"Gem {gem_id} 的“更新成功”状态未获读回验证;{mismatch} "
                f"verification_status={verification_status}。请重新读取该 Gem 核对。"
            )
        else:
            message = (
                f"Gem {gem_id} 删除请求未获已删除证据；"
                f"verification_status={verification_status}。请重新列出 Gems 核对。"
            )
        super().__init__(message)


class _GemMappingView(dict[str, Any]):
    """Preserve mapping behavior while supporting legacy attribute rendering."""

    def __getattr__(self, name: str) -> Any:
        try:
            return self[name]
        except KeyError as exc:
            raise AttributeError(name) from exc


def _as_legacy_view(gem: Any) -> Any:
    if isinstance(gem, _GemMappingView):
        return gem
    if isinstance(gem, Mapping):
        return _GemMappingView(gem)
    return gem


def iter_gem_values(gems: Any) -> list[Any]:
    if not gems:
        return []
    if hasattr(gems, "values"):
        values = list(gems.values())
    else:
        values = list(gems)
    return [_as_legacy_view(gem) for gem in values]


def gem_field(gem: Any, *names: str) -> tuple[bool, str]:
    for name in names:
        if isinstance(gem, Mapping) and name in gem and gem[name] is not None:
            return True, str(gem[name])
        if hasattr(gem, name):
            value = getattr(gem, name)
            if value is not None:
                return True, str(value)
    return False, ""


def find_gem_by_id(gems: Any, gem_id: str) -> Any:
    if gems is None:  # legacy in-process helper, not an authoritative catalog
        return None
    if not is_customization_id(gem_id):
        raise ValueError("Invalid Gem identity.")
    return _catalog_target(verify_gem_catalog(gems), gem_id)


def gem_to_dict(gem: Any) -> dict[str, str]:
    return {
        "id": gem_field(gem, "id", "gem_id")[1],
        "name": gem_field(gem, "name")[1],
        "description": gem_field(gem, "description")[1],
        "instructions": gem_field(gem, "prompt", "instructions")[1],
    }


def _strict_field(gem: Any, *names: str) -> tuple[bool, str]:
    observed: list[str] = []
    for name in names:
        value = gem.get(name) if isinstance(gem, Mapping) else getattr(gem, name, None)
        if value is not None:
            if not isinstance(value, str):
                return False, ""
            observed.append(value)
    if not observed or any(value != observed[0] for value in observed):
        return False, ""
    return True, observed[0]


def _gem_identity(gem: Any) -> str | None:
    found, identity = _strict_field(gem, "id", "gem_id")
    return identity if found and is_customization_id(identity) else None


def verify_gem_catalog(value: Any) -> list[Any]:
    """Reject ambiguous identities before selecting a target or proving absence."""
    if isinstance(value, Mapping):
        entries = list(value.items())
    elif isinstance(value, (list, tuple)):
        entries = [(None, item) for item in value]
    else:
        raise ValueError("Gem custom catalog changed")
    result: list[Any] = []
    seen: set[str] = set()
    for key, row in entries:
        identity = _gem_identity(row)
        if identity is None or identity in seen or (isinstance(value, Mapping) and key != identity):
            raise ValueError("Gem custom catalog identities are ambiguous.")
        # The native custom-only parser cannot return a predefined Gem. Refuse
        # a conflicting DTO even when a compatibility provider supplies it.
        predefined = row.get("predefined") if isinstance(row, Mapping) else getattr(row, "predefined", None)
        if predefined is not None and predefined is not False:
            raise ValueError("Gem custom catalog contains a non-custom identity.")
        for field in ("name", "description", "instructions", "prompt"):
            observed = row.get(field) if isinstance(row, Mapping) else getattr(row, field, None)
            if observed is not None and not isinstance(observed, str):
                raise ValueError("Gem custom catalog contains invalid metadata.")
        seen.add(identity)
        result.append(_as_legacy_view(row))
    return result


def _catalog_target(rows: list[Any], identity: str) -> Any:
    return next((row for row in rows if _gem_identity(row) == identity), None)


def _read_back_mismatches(observed: Any, expected: dict[str, str]) -> list[str]:
    return [field for field, value in expected.items()
            if _strict_field(observed, *_GEM_FIELDS[field]) != (True, value)]


async def read_custom_gems(client: Any, *, include_instructions_for: str | None = None) -> list[dict[str, Any]]:
    """Read one complete custom-only catalog, fenced to the original account."""
    if include_instructions_for is not None and not is_customization_id(include_instructions_for):
        raise ValueError("Invalid Gem identity.")
    account = current_customization_account(current_account_key)
    contract = get_contract("gems.custom_list")
    response = await account.invoke(execute_contract, client, contract.key,
                                    locale=getattr(client, "language", None) or "zh-CN",
                                    retry_count=0, timeout=30)
    envelope = parse_rpc_envelope(getattr(response, "text", "") or "", contract.rpc_id)
    if (getattr(response, "status_code", None) != 200 or not envelope.parsed
            or envelope.reject_code is not None or len(envelope.bodies) != 1):
        raise ValueError("Gem custom catalog unavailable")
    parsed = parse_contract_body(contract, envelope.bodies[0], include_instructions_for=include_instructions_for)
    if not parsed.ok or not isinstance(parsed.value, list):
        raise ValueError("Gem custom catalog changed")
    verify_gem_catalog(parsed.value)
    account.check()
    return parsed.value


async def _catalog(account: CustomizationAccount, client: Any, *, identity: str | None = None) -> list[Any]:
    value = await account.invoke(read_custom_gems, client, include_instructions_for=identity, timeout=35)
    return verify_gem_catalog(value)


async def _read_back(account: CustomizationAccount, client: Any, gem_id: str) -> tuple[Any, str, str]:
    try:
        rows = await _catalog(account, client, identity=gem_id)
    except PermissionError:
        raise
    except Exception as exc:
        account.check()
        return None, "read_back_error", type(exc).__name__
    gem = _catalog_target(rows, gem_id)
    return gem, "verified" if gem is not None else "read_back_not_observed", ""


async def _mutate(account: CustomizationAccount, callback: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
    from gemini_web_core.thinking_client import gem_mutation_scope

    async def issue() -> Any:
        account.check()
        # Use the core's existing mutation fence with the original owner; do
        # not let the SDK capture an account that appeared after preflight.
        with gem_mutation_scope(owner=account.owner, account_key_provider=account.provider):
            return await callback(*args, **kwargs)
    return await account.invoke(issue, timeout=45)


def _require_verified(
    operation: str,
    payload: dict[str, Any],
    *,
    expected_status: str,
) -> dict[str, Any]:
    status = str(payload.get("verification_status") or "not_attempted")
    mismatches = [str(item) for item in payload.get("mismatched_fields", [])]
    if payload.get("ok") and status == expected_status and not mismatches:
        return payload
    raise GemMutationNotVerified(
        operation,
        gem_id=str(payload.get("id") or ""),
        verification_status=status,
        mismatched_fields=mismatches,
    )


async def create_gem(
    client: Any,
    *,
    name: str,
    description: str | None,
    instructions: str,
    expected_account: str | None = None,
    account_key_provider: Callable[[], str | None] = current_account_key,
) -> dict[str, Any]:
    if not isinstance(name, str) or not name.strip():
        raise ValueError("Gem name must not be empty.")
    if not isinstance(instructions, str) or (description is not None and not isinstance(description, str)):
        raise ValueError("Invalid Gem content.")
    clean_name = name.strip()
    account = current_customization_account(account_key_provider, expected_account=expected_account)
    try:
        existing_ids = {_gem_identity(row) for row in await _catalog(account, client)}
    except (PermissionError, ClientRateLimited):
        raise
    except Exception as exc:
        account.check()
        raise GemMutationNotVerified("create", verification_status="preflight_unverified") from exc
    created = await _mutate(account, client.create_gem, name=clean_name, prompt=instructions, description=description or "")
    created_id = _gem_identity(created)
    if created_id is None:
        raise GemMutationNotVerified("create", verification_status="missing_mutation_id")
    if created_id in existing_ids:
        # A returned old identity must never be published as newly created.
        raise GemMutationNotVerified("create", verification_status="existing_mutation_id")
    observed, verification_status, verification_error = await _read_back(account, client, created_id)
    account.check()
    mismatches: list[str] = []
    if observed is not None:
        expected = {"name": clean_name, "description": description or "", "instructions": instructions}
        mismatches = _read_back_mismatches(observed, expected)
        if mismatches:
            verification_status = "read_back_mismatch"
    payload = {
        "ok": observed is not None, "id": created_id, "name": clean_name,
        "gem": gem_to_dict(observed) if observed is not None else None,
        "verification_status": verification_status, "verification_error": verification_error,
        "mismatched_fields": mismatches, "changed": True if observed is not None and not mismatches else None,
    }
    return _require_verified("create", payload, expected_status="verified")


async def update_gem(
    client: Any,
    *,
    gem_id: str,
    name: str | None,
    description: str | None,
    instructions: str | None,
    expected_account: str | None = None,
    account_key_provider: Callable[[], str | None] = current_account_key,
) -> dict[str, Any]:
    if not is_customization_id(gem_id):
        raise ValueError("Gem ID must be a canonical nonempty identity.")
    if name is not None and (not isinstance(name, str) or not name.strip()):
        raise ValueError("Gem name must not be blank when provided.")
    if any(value is not None and not isinstance(value, str) for value in (description, instructions)):
        raise ValueError("Invalid Gem content.")
    account = current_customization_account(account_key_provider, expected_account=expected_account)
    clean_name = name.strip() if name is not None else None
    # Even fully provided fields are not authority to mutate a target that was
    # not observed in this account's custom-only catalog.
    try:
        existing = _catalog_target(await _catalog(account, client, identity=gem_id), gem_id)
    except (PermissionError, ClientRateLimited):
        raise
    except Exception as exc:
        account.check()
        raise GemMutationNotVerified("update", gem_id=gem_id, verification_status="preflight_unverified") from exc
    if existing is None:
        return {"ok": False, "id": gem_id, "verification_status": "target_not_found", "missing_fields": [], "changed": False}

    expected: dict[str, str] = {}
    missing_fields: list[str] = []
    for field, provided in (("name", clean_name), ("description", description), ("instructions", instructions)):
        if provided is not None:
            expected[field] = provided
        else:
            found, observed = _strict_field(existing, *_GEM_FIELDS[field])
            if not found:
                missing_fields.append(field)
            else:
                expected[field] = observed
    if missing_fields:
        return {"ok": False, "id": gem_id, "verification_status": "existing_fields_unavailable",
                "missing_fields": missing_fields, "changed": False}
    if not _read_back_mismatches(existing, expected):
        account.check()
        return {"ok": True, "id": gem_id, "gem": gem_to_dict(existing), "changed": False,
                "verification_status": "verified_noop", "verification_error": "", "mismatched_fields": []}

    receipt = await _mutate(account, client.update_gem, gem=gem_id, name=expected["name"],
                            prompt=expected["instructions"], description=expected["description"])
    # Existing SDK versions can return a Gem object or no separate receipt.
    # When an identity *is* returned, it must match the requested target.
    if receipt is not None and _gem_identity(receipt) != gem_id:
        raise GemMutationNotVerified("update", gem_id=gem_id, verification_status="rpc_identity_mismatch")
    observed, verification_status, verification_error = await _read_back(account, client, gem_id)
    account.check()
    mismatches = _read_back_mismatches(observed, expected) if observed is not None else []
    if mismatches:
        verification_status = "read_back_mismatch"
    payload = {
        "ok": observed is not None, "id": gem_id,
        "gem": gem_to_dict(observed) if observed is not None else None,
        "verification_status": verification_status, "verification_error": verification_error,
        "mismatched_fields": mismatches, "changed": True if observed is not None and not mismatches else None,
    }
    return _require_verified("update", payload, expected_status="verified")


async def delete_gem(client: Any, *, gem_id: str, expected_account: str | None = None,
                     account_key_provider: Callable[[], str | None] = current_account_key) -> dict[str, Any]:
    if not is_customization_id(gem_id):
        raise ValueError("Gem ID must be a canonical nonempty identity.")
    account = current_customization_account(account_key_provider, expected_account=expected_account)
    try:
        existing = _catalog_target(await _catalog(account, client), gem_id)
    except (PermissionError, ClientRateLimited):
        raise
    except Exception as exc:
        account.check()
        raise GemMutationNotVerified("delete", gem_id=gem_id, verification_status="preflight_unverified") from exc
    if existing is None:
        raise GemMutationNotVerified("delete", gem_id=gem_id, verification_status="target_not_found")
    await _mutate(account, client.delete_gem, gem_id)
    try:
        rows = await _catalog(account, client)
        account.check()
    except PermissionError:
        raise
    except Exception:
        account.check()
        raise GemMutationNotVerified("delete", gem_id=gem_id, verification_status="read_back_error") from None
    still_present = _catalog_target(rows, gem_id) is not None
    payload = {
        "ok": not still_present, "id": gem_id,
        "verification_status": "still_present" if still_present else "verified_deleted",
        "verification_error": "", "changed": True if not still_present else None,
    }
    return _require_verified("delete", payload, expected_status="verified_deleted")


_iter_gem_values = iter_gem_values
_find_gem_by_id = find_gem_by_id
_gem_field = gem_field
