"""Synthetic regression evidence for native Skills and custom Gem lifecycle."""
import asyncio
import io
import json
import zipfile
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from gemini_web_core.domain.managed_skills import ManagedSkill
from gemini_web_core.infrastructure.rpc_contracts import get_contract
from src.services import gems, managed_skill_transport as transport
from src.services.managed_skills import ManagedSkillDependencies, ManagedSkillService, _skill_description_yaml


@pytest.fixture(autouse=True)
def synthetic_account(monkeypatch):
    monkeypatch.setenv("GEMINI_PSID", "synthetic-customizations-r15")


def skill(identity="skill", *, title="original-name", description="description",
          enabled=True, version="v1", instructions="original instructions", plain=True):
    return ManagedSkill(identity, title, description, enabled, version, instructions, plain)


def skill_service(read, *, upload=None, mutate=None, owner=lambda: "account", initialize=None, provider=lambda: object()):
    return ManagedSkillService(ManagedSkillDependencies(
        provider, initialize or AsyncMock(), read, owner, upload, mutate,
    ))


@pytest.mark.parametrize("rows", [
    (skill(), skill()),
    (skill(" "),),
    (skill("skill\nforeign"),),
    (skill(enabled=1),),
    (skill(version="\nforeign"),),
    (skill(title=None),),
])
def test_skill_catalog_cannot_return_invalid_or_ambiguous_identities(rows):
    result = asyncio.run(skill_service(AsyncMock(return_value=rows)).read())
    assert not result.ok and result.data is None


@pytest.mark.parametrize("identity", [" skill", "skill ", "skill\nforeign"])
def test_noncanonical_skill_target_is_rejected_before_initialization(identity):
    init, read, mutate = AsyncMock(), AsyncMock(return_value=skill(identity)), AsyncMock()
    service = skill_service(read, mutate=mutate, initialize=init)
    result = asyncio.run(service.read(skill_id=identity))
    assert not result.ok and result.error_code == "INVALID_ARGUMENT"
    result = asyncio.run(service.mutate("delete", skill_id=identity))
    assert not result.ok and result.error_code == "INVALID_ARGUMENT"
    assert init.await_count == read.await_count == mutate.await_count == 0


def test_skill_read_pagination_is_bounded_before_authentication():
    init, read = AsyncMock(), AsyncMock()
    result = asyncio.run(skill_service(read, initialize=init).read(offset=10001))
    assert not result.ok and result.error_code == "INVALID_ARGUMENT"
    assert init.await_count == read.await_count == 0


def test_metadata_only_skill_get_does_not_disclose_private_instruction_length():
    result = asyncio.run(skill_service(AsyncMock(return_value=skill(instructions="secret" * 100))).read(
        skill_id="skill", max_chars=1,
    ))
    assert result.ok and result.data.instructions is None
    assert not result.meta.details["instructions_truncated"]


def test_explicit_skill_instructions_require_observed_text():
    result = asyncio.run(skill_service(AsyncMock(return_value=skill(instructions=None))).read(
        skill_id="skill", include_instructions=True,
    ))
    assert not result.ok and result.data is None


def test_skill_read_switch_during_exception_is_account_failure():
    owner = ["a"]
    async def read(*_args, **_kwargs):
        owner[0] = "b"
        raise TimeoutError("private foreign text")
    result = asyncio.run(skill_service(read, owner=lambda: owner[0]).read())
    assert not result.ok and result.error_code == "AUTH_REQUIRED" and result.data is None
    assert "private foreign text" not in str(result.to_dict())


def test_skill_create_cannot_adopt_existing_receipt_identity():
    old = skill(title="new-name", description="new description", instructions="new instructions")
    async def read(_client, key, **kw):
        return (old,) if key.endswith("list") else old
    upload, mutate = AsyncMock(return_value="synthetic-handle"), AsyncMock(return_value="skill")
    result = asyncio.run(skill_service(read, upload=upload, mutate=mutate).mutate(
        "create", title="new-name", description="new description", instructions="new instructions",
    ))
    assert not result.ok and (result.data is None or result.data.skill_id is None)
    assert mutate.await_count == 0  # known name collision before uploading
    assert upload.await_count == 0


def test_skill_create_receipt_must_not_name_old_different_skill():
    old = skill("old", title="old-name")
    after = skill("old", title="new-name", description="new description", instructions="new instructions")
    async def read(_client, key, **kw):
        return (old,) if key.endswith("list") else after
    mutate = AsyncMock(return_value="old")
    result = asyncio.run(skill_service(read, upload=AsyncMock(return_value="handle"), mutate=mutate).mutate(
        "create", title="new-name", description="new description", instructions="new instructions",
    ))
    assert not result.ok and result.data.skill_id is None and result.data.changed is None
    assert mutate.await_count == 1


def test_skill_create_rechecks_name_collision_while_uploading():
    new = skill("concurrent", title="new-name")
    uploaded = False
    async def upload(*_args):
        nonlocal uploaded
        uploaded = True
        return "handle"
    async def read(_client, key, **kw):
        if key.endswith("list"):
            return (new,) if uploaded else ()
        return skill("created", title="new-name", description="new description", instructions="new instructions")
    mutate = AsyncMock(return_value="created")
    result = asyncio.run(skill_service(read, upload=upload, mutate=mutate).mutate(
        "create", title="new-name", description="new description", instructions="new instructions",
    ))
    assert not result.ok and mutate.await_count == 0


@pytest.mark.parametrize("field,value", [("enabled", False), ("plain", False)])
def test_skill_create_must_verify_enabled_state_and_uploaded_content_kind(field, value):
    after = skill("created", title="new-name", description="new description", instructions="new instructions", **{field: value})
    async def read(_client, key, **kw):
        return () if key.endswith("list") else after
    result = asyncio.run(skill_service(read, upload=AsyncMock(return_value="handle"), mutate=AsyncMock(return_value="created")).mutate(
        "create", title="new-name", description="new description", instructions="new instructions",
    ))
    assert not result.ok and result.data.changed is None


def test_skill_update_refuses_stale_content_after_upload():
    before, concurrent = skill(), skill(version="v2", instructions="concurrent private edit")
    uploaded = False
    async def upload(*_args):
        nonlocal uploaded
        uploaded = True
        return "handle"
    async def read(*_args, **_kwargs):
        return concurrent if uploaded else before
    mutate = AsyncMock(return_value="skill")
    result = asyncio.run(skill_service(read, upload=upload, mutate=mutate).mutate("update", skill_id="skill", title="new-name"))
    assert not result.ok and result.meta.verification_status == "stale_skill_preflight"
    assert mutate.await_count == 0


def test_skill_update_will_not_adopt_different_receipt():
    before = skill()
    after = skill(title="new-name")
    mutate = AsyncMock(return_value="other")
    async def read(*_args, **_kwargs):
        return after if mutate.await_count else before
    result = asyncio.run(skill_service(read, upload=AsyncMock(return_value="handle"), mutate=mutate).mutate(
        "update", skill_id="skill", title="new-name",
    ))
    assert not result.ok and result.data.changed is None and mutate.await_count == 1


def test_skill_update_requires_preserved_enable_state():
    before = skill(enabled=False)
    after = skill(title="new-name", enabled=True)
    mutate = AsyncMock(return_value="skill")
    async def read(*_args, **_kwargs):
        return after if mutate.await_count else before
    result = asyncio.run(skill_service(read, upload=AsyncMock(return_value="handle"), mutate=mutate).mutate(
        "update", skill_id="skill", title="new-name",
    ))
    assert not result.ok and result.data.changed is None


@pytest.mark.parametrize("action", ["update", "enable"])
def test_skill_noop_does_not_upload_or_write(action):
    original = skill()
    upload, mutate = AsyncMock(return_value="handle"), AsyncMock(return_value="skill")
    result = asyncio.run(skill_service(AsyncMock(return_value=original), upload=upload, mutate=mutate).mutate(
        action, skill_id="skill", **({"title": original.title} if action == "update" else {"enabled": True}),
    ))
    assert result.ok and result.data.verified and result.data.changed is False
    assert upload.await_count == mutate.await_count == 0


def test_skill_unknown_enable_state_does_not_invent_changed_true():
    read = AsyncMock(side_effect=[skill(enabled=None), skill(enabled=True)])
    result = asyncio.run(skill_service(read, mutate=AsyncMock(return_value=None)).mutate("enable", skill_id="skill", enabled=True))
    assert result.ok and result.data.verified and result.data.changed is None


@pytest.mark.parametrize("rows", [(skill("other"), skill("other")), (skill(" "),)])
def test_skill_delete_requires_valid_complete_post_delete_catalog(rows):
    read = AsyncMock(side_effect=[skill(), rows])
    result = asyncio.run(skill_service(read, mutate=AsyncMock(return_value=None)).mutate("delete", skill_id="skill"))
    assert not result.ok and result.data.changed is None and read.await_count == 2


def test_skill_rejection_callback_cannot_return_private_exception_message():
    async def read(_client, key, **kw):
        return skill() if key.endswith("get") else ()
    mutate = AsyncMock(side_effect=transport.SkillMutationRejected(1149, "private instruction marker"))
    result = asyncio.run(skill_service(read, mutate=mutate).mutate("delete", skill_id="skill"))
    assert not result.ok and result.error_code == "UPSTREAM_REJECTED"
    assert "private instruction marker" not in str(result.to_dict())


@pytest.mark.parametrize("description", ["true", "null", "yes", "123", "line one\nline two", "trail ", "line\n\n"])
def test_skill_description_yaml_preserves_exact_string(description):
    # The JSON double-quoted scalar is also a YAML string scalar. No
    # optional YAML dependency is needed to verify exact value preservation.
    assert json.loads(_skill_description_yaml(description)) == description


@pytest.mark.parametrize("value", [" ", "bad\x00value", "bad\rvalue"])
def test_skill_invalid_text_never_uploads(value):
    upload, mutate, init = AsyncMock(), AsyncMock(), AsyncMock()
    result = asyncio.run(skill_service(AsyncMock(), upload=upload, mutate=mutate, initialize=init).mutate(
        "create", title="new-name", description=value, instructions="instructions",
    ))
    assert not result.ok and result.error_code == "INVALID_ARGUMENT"
    assert upload.await_count == mutate.await_count == init.await_count == 0


def archive_bytes(name="SKILL.md", *, content="---\nname: fixture\ndescription: Synthetic\n---\nInstructions\n"):
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        archive.writestr(name, content)
    return buffer.getvalue()


def bootstrap(**flags):
    return "window.WIZ_global_data = " + json.dumps({"TSDtV": json.dumps({"flags": flags})}) + ";"


def upload_http(*, url="https://content-push.googleapis.com/session", handle="synthetic-upload"):
    return SimpleNamespace(
        get=AsyncMock(return_value=SimpleNamespace(status_code=200, text=bootstrap())),
        post=AsyncMock(side_effect=[SimpleNamespace(status_code=200, headers={"X-Goog-Upload-URL": url}),
                                    SimpleNamespace(status_code=200, text=handle)]),
    )


@pytest.mark.parametrize("content", [
    b"PK\x03\x04not-a-zip", archive_bytes("../SKILL.md"), archive_bytes("other.txt"), archive_bytes(content="x" * 140000),
])
def test_invalid_skill_archive_never_reaches_bootstrap(content):
    http = upload_http()
    with pytest.raises(transport.SkillTransportUnavailable):
        asyncio.run(transport.upload_skill(SimpleNamespace(client=http), content, "fixture.zip"))
    assert http.get.await_count == http.post.await_count == 0


def test_skill_upload_bootstrap_does_not_follow_redirects():
    http = upload_http()
    result = asyncio.run(transport.upload_skill(SimpleNamespace(client=http), archive_bytes(), "fixture.zip"))
    assert result == "synthetic-upload"
    assert http.get.await_args.kwargs["allow_redirects"] is False


def test_skill_upload_stops_if_session_changes_after_bootstrap():
    original, foreign = upload_http(), upload_http()
    client = SimpleNamespace(client=original)
    async def get(*_args, **_kwargs):
        client.client = foreign
        return SimpleNamespace(status_code=200, text=bootstrap())
    original.get.side_effect = get
    with pytest.raises(transport.SkillTransportUnavailable):
        asyncio.run(transport.upload_skill(client, archive_bytes(), "fixture.zip"))
    assert original.post.await_count == foreign.post.await_count == 0


def test_skill_upload_stops_if_session_changes_after_resume_start():
    original, foreign = upload_http(), upload_http()
    client = SimpleNamespace(client=original)
    async def post(*_args, **_kwargs):
        client.client = foreign
        return SimpleNamespace(status_code=200, headers={"X-Goog-Upload-URL": "https://content-push.googleapis.com/session"})
    original.post.side_effect = post
    with pytest.raises(transport.SkillTransportUnavailable):
        asyncio.run(transport.upload_skill(client, archive_bytes(), "fixture.zip"))
    assert original.post.await_count == 1 and foreign.post.await_count == 0


@pytest.mark.parametrize("handle", [" synthetic-upload ", "synthetic\nprivate-handle"])
def test_skill_upload_refuses_noncanonical_handle(handle):
    http = upload_http(handle=handle)
    with pytest.raises(transport.SkillTransportUnavailable):
        asyncio.run(transport.upload_skill(SimpleNamespace(client=http), archive_bytes(), "fixture.zip"))
    assert http.post.await_count == 2


def test_skill_unknown_bard_rejection_does_not_echo_upstream_content():
    rpc = get_contract("managed_skills.save").rpc_id
    text = json.dumps([["wrb.fr", rpc, None, None, None,
                        [3, None, [["type.googleapis.com/assistant.boq.bard.application.BardErrorInfo",
                                    [1149, None, "private upstream text"]]]]]])
    error = transport._extract_skill_rejection(text, rpc)
    assert error is not None and error.bard_code == 1149
    assert "private upstream text" not in str(error)


def gem(identity="gem", *, name="Name", description="Description", prompt="Instructions"):
    return {"id": identity, "name": name, "description": description, "instructions": prompt}


def gem_response(*rows):
    rpc = get_contract("gems.custom_list").rpc_id
    return SimpleNamespace(status_code=200, text=json.dumps([["wrb.fr", rpc,
        json.dumps([None, None, list(rows)]), None, None, None]]))


@pytest.mark.parametrize("identity", [" gem", " ", "gem\nforeign"])
def test_custom_gem_catalog_rejects_noncanonical_identity(identity):
    client = SimpleNamespace(_batch_execute=AsyncMock(return_value=gem_response([identity, ["Name", "Description"], ["Instructions"]])))
    with pytest.raises(ValueError):
        asyncio.run(gems.read_custom_gems(client))


def test_custom_gem_catalog_direct_read_is_account_fenced(monkeypatch):
    async def execute(*_args, **_kwargs):
        monkeypatch.setenv("GEMINI_PSID", "different-synthetic-account")
        return gem_response(["gem", ["Foreign title", "Description"], ["Instructions"]])
    client = SimpleNamespace(_batch_execute=AsyncMock(side_effect=execute))
    with pytest.raises(PermissionError):
        asyncio.run(gems.read_custom_gems(client))


def test_gem_create_does_not_adopt_existing_identity(monkeypatch):
    old = gem()
    monkeypatch.setattr(gems, "read_custom_gems", AsyncMock(return_value=[old]))
    client = SimpleNamespace(create_gem=AsyncMock(return_value=old))
    with pytest.raises(gems.GemMutationNotVerified, match="existing_mutation_id"):
        asyncio.run(gems.create_gem(client, name="Name", description="Description", instructions="Instructions"))
    assert client.create_gem.await_count == 1


def test_gem_full_update_requires_exact_preflight_membership(monkeypatch):
    client = SimpleNamespace(update_gem=AsyncMock(return_value=None))
    async def read(*_args, **_kwargs):
        return [gem(name="New", description="New", prompt="New")] if client.update_gem.await_count else []
    monkeypatch.setattr(gems, "read_custom_gems", read)
    result = asyncio.run(gems.update_gem(client, gem_id="gem", name="New", description="New", instructions="New"))
    assert not result["ok"] and result["verification_status"] == "target_not_found"
    assert client.update_gem.await_count == 0


def test_gem_delete_does_not_claim_success_for_preexisting_absence(monkeypatch):
    client = SimpleNamespace(delete_gem=AsyncMock())
    monkeypatch.setattr(gems, "read_custom_gems", AsyncMock(return_value=[]))
    with pytest.raises(gems.GemMutationNotVerified, match="target_not_found"):
        asyncio.run(gems.delete_gem(client, gem_id="gem"))
    assert client.delete_gem.await_count == 0


@pytest.mark.parametrize("rows", [
    [gem("other"), gem("other")], [{"id": " ", "name": "Other"}],
    {"wrong-map-key": gem("other")},
])
def test_gem_delete_never_claims_absence_from_malformed_catalog(monkeypatch, rows):
    client = SimpleNamespace(delete_gem=AsyncMock(return_value=None))
    async def read(*_args, **_kwargs):
        return rows if client.delete_gem.await_count else [gem()]
    monkeypatch.setattr(gems, "read_custom_gems", read)
    with pytest.raises(gems.GemMutationNotVerified, match="read_back_error"):
        asyncio.run(gems.delete_gem(client, gem_id="gem"))
    assert client.delete_gem.await_count == 1


def test_gem_missing_empty_readback_field_is_not_verified_empty(monkeypatch):
    observed = gem(name="New", description="", prompt="")
    observed.pop("description")
    client = SimpleNamespace(update_gem=AsyncMock(return_value=None))
    async def read(*_args, **_kwargs):
        return [observed] if client.update_gem.await_count else [gem()]
    monkeypatch.setattr(gems, "read_custom_gems", read)
    with pytest.raises(gems.GemMutationNotVerified, match="read_back_mismatch"):
        asyncio.run(gems.update_gem(client, gem_id="gem", name="New", description="", instructions=""))


def test_gem_partial_update_cannot_clear_unobserved_description(monkeypatch):
    before = gem()
    del before["description"]
    client = SimpleNamespace(update_gem=AsyncMock(return_value=None))
    async def read(*_args, **_kwargs):
        return [gem(name="New", description="")] if client.update_gem.await_count else [before]
    monkeypatch.setattr(gems, "read_custom_gems", read)
    result = asyncio.run(gems.update_gem(client, gem_id="gem", name="New", description=None, instructions=None))
    assert not result["ok"] and "description" in result["missing_fields"]
    assert client.update_gem.await_count == 0


def test_gem_same_content_noop_does_not_dispatch(monkeypatch):
    monkeypatch.setattr(gems, "read_custom_gems", AsyncMock(return_value=[gem()]))
    client = SimpleNamespace(update_gem=AsyncMock())
    result = asyncio.run(gems.update_gem(client, gem_id="gem", name="Name", description="Description", instructions="Instructions"))
    assert result["ok"] and result["changed"] is False and client.update_gem.await_count == 0


def call_gem(**kwargs):
    from src.adapters.mcp_sdk import MCPServer
    from src.tools import manage
    server = MCPServer("synthetic-gem")
    manage.register_manage_tools(server, layers=["all"])
    async def run():
        return (await server.call_tool("gemini_manage_gems", kwargs)).content
    return asyncio.run(run())


def test_gem_adapter_acquires_client_after_initialization(monkeypatch):
    from src.tools import manage
    stale, fresh = object(), object()
    active = [stale]
    seen = []
    async def initialize():
        active[0] = fresh
    async def read(client):
        seen.append(client)
        return [gem()]
    monkeypatch.setattr(manage, "initialize_client", initialize)
    monkeypatch.setattr(manage, "get_gemini_client", lambda: active[0])
    monkeypatch.setattr(manage, "read_custom_gems", read)
    result = call_gem(action="list")
    assert "Name" in result[0].text and seen == [fresh]


def test_skill_archive_preserves_exact_instruction_body(monkeypatch):
    body = "first line\nlast line\n\n"
    mutate = AsyncMock(return_value="created")
    async def read(_client, key, **_kwargs):
        return () if key.endswith("list") else skill("created", title="new-name", instructions=body)
    async def upload(_client, content, _filename):
        with zipfile.ZipFile(io.BytesIO(content)) as archive:
            text = archive.read("SKILL.md").decode("utf-8")
            assert text.split("\n---\n", 1)[1] == body
        return "handle"
    result = asyncio.run(skill_service(read, upload=upload, mutate=mutate).mutate(
        "create", title="new-name", description="description", instructions=body,
    ))
    assert result.ok and result.data.verified and mutate.await_count == 1


def test_failed_account_identity_provider_never_leaks_its_exception():
    def provider():
        raise RuntimeError("private credential marker")
    initialize, read = AsyncMock(), AsyncMock()
    result = asyncio.run(skill_service(read, owner=provider, initialize=initialize).read())
    assert not result.ok and result.error_code == "AUTH_REQUIRED"
    assert "private credential marker" not in str(result.to_dict())
    assert read.await_count == 0


def test_skill_upload_refuses_handle_from_replaced_session_after_finalize():
    original, foreign = upload_http(), upload_http()
    client = SimpleNamespace(client=original)
    async def post(*_args, **_kwargs):
        if original.post.await_count == 1:
            return SimpleNamespace(status_code=200, headers={"X-Goog-Upload-URL": "https://content-push.googleapis.com/session"})
        client.client = foreign
        return SimpleNamespace(status_code=200, text="private-handle")
    original.post.side_effect = post
    with pytest.raises(transport.SkillTransportUnavailable):
        asyncio.run(transport.upload_skill(client, archive_bytes(), "fixture.zip"))
    assert original.post.await_count == 2 and foreign.post.await_count == 0


def test_gem_generic_sdk_error_does_not_prove_editor_migration(monkeypatch):
    from gemini_webapi.exceptions import APIError
    from src.tools import manage
    client = SimpleNamespace(create_gem=AsyncMock(side_effect=APIError("private temporary failure")))
    monkeypatch.setattr(manage, "initialize_client", AsyncMock())
    monkeypatch.setattr(manage, "get_gemini_client", lambda: client)
    monkeypatch.setattr(gems, "read_custom_gems", AsyncMock(return_value=[]))
    result = call_gem(action="create", name="Synthetic")
    assert "private temporary failure" not in result[0].text
    assert "未验证" in result[0].text and "账号已将" not in result[0].text
    assert client.create_gem.await_count == 1


def test_gem_compatibility_lookup_refuses_ambiguous_mapping_or_duplicate_identity():
    for catalog in ({"other": gem()}, [gem(), gem()]):
        with pytest.raises(ValueError):
            gems.find_gem_by_id(catalog, "gem")


def test_gem_metadata_read_never_exposes_malformed_private_field(monkeypatch):
    from src.tools import manage
    client = SimpleNamespace()
    monkeypatch.setattr(manage, "initialize_client", AsyncMock())
    monkeypatch.setattr(manage, "get_gemini_client", lambda: client)
    monkeypatch.setattr(manage, "read_custom_gems", AsyncMock(return_value=[{**gem(), "name": {"private": "secret-marker"}}]))
    result = call_gem(action="list")
    assert "secret-marker" not in result[0].text and "未验证" in result[0].text


@pytest.mark.parametrize("action", ["create", "update", "delete"])
def test_gem_preflight_rate_limit_does_not_dispatch_or_lose_classification(monkeypatch, action):
    from gemini_web_core.client_manager import ClientRateLimited
    client = SimpleNamespace(create_gem=AsyncMock(), update_gem=AsyncMock(), delete_gem=AsyncMock())
    monkeypatch.setattr(gems, "read_custom_gems", AsyncMock(side_effect=ClientRateLimited()))
    kwargs = ({"name": "Synthetic", "description": "", "instructions": ""} if action == "create"
              else {"gem_id": "gem", "name": "New", "description": "", "instructions": ""} if action == "update"
              else {"gem_id": "gem"})
    with pytest.raises(ClientRateLimited):
        asyncio.run(getattr(gems, action + "_gem")(client, **kwargs))
    assert client.create_gem.await_count == client.update_gem.await_count == client.delete_gem.await_count == 0
