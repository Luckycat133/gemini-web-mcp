"""Shared management mutation services expose read-back verification."""

from __future__ import annotations

import asyncio
import json
import pytest
from types import SimpleNamespace

from src.services.gems import create_gem, delete_gem, update_gem
from src.services.notebooks import move_chat_to_notebook



@pytest.fixture(autouse=True)
def _synthetic_gem_account_and_catalog(monkeypatch):
    monkeypatch.setenv("GEMINI_PSID", "synthetic-test-account")
    async def read_catalog(client, **_kwargs):
        return await client.fetch_gems()
    monkeypatch.setattr("src.services.gems.read_custom_gems", read_catalog)
    monkeypatch.setattr("src.tools.manage.read_custom_gems", read_catalog)

def test_gem_mutations_report_verified_read_back():
    class Client:
        def __init__(self):
            self.gems = {}

        async def fetch_gems(self):
            return self.gems

        async def create_gem(self, name, prompt, description=""):
            gem = SimpleNamespace(id="gem-1", name=name, prompt=prompt, description=description or "")
            self.gems[gem.id] = gem
            return gem

        async def update_gem(self, gem, name, prompt, description=""):
            self.gems[gem] = SimpleNamespace(
                id=gem,
                name=name,
                prompt=prompt,
                description=description or "",
            )

        async def delete_gem(self, gem):
            self.gems.pop(gem, None)

    async def run():
        client = Client()
        created = await create_gem(
            client,
            name="Writer",
            description="Drafts",
            instructions="Write clearly",
        )
        assert created["verification_status"] == "verified"

        updated = await update_gem(
            client,
            gem_id="gem-1",
            name="Editor",
            description="Revises",
            instructions="Edit carefully",
        )
        assert updated["verification_status"] == "verified"
        assert updated["mismatched_fields"] == []

        deleted = await delete_gem(client, gem_id="gem-1")
        assert deleted["verification_status"] == "verified_deleted"

    asyncio.run(run())


def test_notebook_move_reports_verified_read_back():
    class Client:
        async def _batch_execute(self, payloads, *, source_path, close_on_error, current_retry=None):
            assert payloads[0].rpcid
            assert source_path == "/app"
            assert close_on_error is False
            return SimpleNamespace(status_code=200, text=json.dumps([[
                "wrb.fr", payloads[0].rpcid, json.dumps([None, ["chat-1", "Chat"]]), None, None, None,
            ]]))

    async def fetch_notebooks(_client, _locale):
        return ([{"id": "notebook-1", "title": "Work", "project_type": 2}], {})

    async def fetch_chats(_client, _notebook_id, _limit, _offset):
        return ([{"id": "chat-1", "title": "Chat"}], {"count": 1})

    async def run():
        result = await move_chat_to_notebook(
            Client(),
            chat_id="chat-1",
            notebook_id="notebook-1",
            fetch_notebooks=fetch_notebooks,
            fetch_chats=fetch_chats,

        )
        assert result["ok"] is True
        assert result["verification_status"] == "verified"
        assert result["verified_in_target_notebook"] is True

    asyncio.run(run())


def test_notebook_move_changed_rpc_shape_without_read_back_is_not_accepted():
    class Client:
        async def _batch_execute(self, payloads, *, source_path, close_on_error, current_retry=None):
            return SimpleNamespace(status_code=200, text=json.dumps([[
                "wrb.fr", payloads[0].rpcid, json.dumps([None, "unexpected"]), None, None, None,
            ]]))

    async def fetch_notebooks(_client, _locale):
        return ([{"id": "notebook-1", "title": "Work", "project_type": 2}], {})

    async def fetch_chats(_client, _notebook_id, _limit, _offset):
        return ([], {"count": 0})

    result = asyncio.run(move_chat_to_notebook(
        Client(),
        chat_id="chat-1",
        notebook_id="notebook-1",
        fetch_notebooks=fetch_notebooks,
        fetch_chats=fetch_chats,

    ))

    assert result["parser_status"] == "changed_shape"
    assert result["verified_in_target_notebook"] is False
    assert result["ok"] is False


def test_notebook_move_acceptance_without_read_back_is_not_success():
    class Client:
        async def _batch_execute(self, payloads, *, source_path, close_on_error, current_retry=None):
            return SimpleNamespace(status_code=200, text=json.dumps([[
                "wrb.fr", payloads[0].rpcid, json.dumps([None, ["chat-1", "Chat"]]), None, None, None,
            ]]))

    async def fetch_notebooks(_client, _locale):
        return ([{"id": "notebook-1", "title": "Work", "project_type": 2}], {})

    async def fetch_chats(_client, _notebook_id, _limit, _offset):
        return ([], {"count": 0})

    result = asyncio.run(move_chat_to_notebook(
        Client(),
        chat_id="chat-1",
        notebook_id="notebook-1",
        fetch_notebooks=fetch_notebooks,
        fetch_chats=fetch_chats,

    ))

    assert result["accepted"] is True
    assert result["ok"] is False
    assert result["verification_status"] == "read_back_not_observed"
