"""Notion credentials stay account-bound and never enter model requests."""
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest

from api import auth, user_settings as store
from api.routers import notion


@pytest.fixture
def signed_in(monkeypatch):
    monkeypatch.setenv("MODEL_CREDENTIAL_KEY", "test-seed")
    monkeypatch.setattr(auth, "USE_SUPABASE", True)
    monkeypatch.setattr(notion, "USE_SUPABASE", True)
    monkeypatch.setattr(notion, "NOTION_API_KEY", "server-only")
    # Only the verified principal selects an account, even in the SQLite harness.
    principal = {"sub": "first", "email": "fixture@example.test"}
    monkeypatch.setattr(auth, "verify_jwt_token_async", AsyncMock(return_value=principal))
    return principal


SESSION = {"Authorization": "Bearer fixture"}
PATH = "/api/notion/token"


@pytest.mark.asyncio
async def test_account_persistence_is_write_only_and_isolated(client, signed_in, monkeypatch):
    for method in ("PUT", "DELETE", "GET"):
        path = "/api/notion/pages" if method == "GET" else PATH
        assert (await client.request(method, path)).status_code == 401
    secret = "notion-synthetic-original"
    response = await client.put(PATH, headers=SESSION, json={"token": secret})
    assert response.json() == {"saved": True}
    stored = store._load_preferences("first")
    cipher = stored[store.NOTION_CIPHERTEXT]
    assert cipher and secret not in str(stored)
    read = await client.get(PATH, headers=SESSION)
    assert read.status_code == 404 and secret not in read.text
    assert (await client.put(PATH, headers=SESSION, json={"user_id": "other", "token": secret})).status_code == 400

    signed_in["sub"] = "second"
    assert not (await client.get("/api/settings", headers=SESSION)).json()["notion_key_saved"]
    assert (await client.get("/api/notion/pages", headers=SESSION)).json() == {"configured": False, "pages": []}
    assert (await client.post("/api/notion/export-markdown", headers=SESSION, json={
        "parent_page_id": "x", "title": "y", "markdown": "fixture",
    })).status_code == 400
    store._store_preferences("second", dict(stored))
    assert (await client.get("/api/notion/pages", headers=SESSION)).status_code == 422
    assert (await client.delete(PATH, headers=SESSION)).json() == {"saved": False}

    signed_in["sub"] = "first"
    public = await client.get("/api/settings", headers=SESSION)
    assert public.json()["notion_key_saved"] is True
    assert secret not in public.text and cipher not in public.text
    store.save_user_settings("first", {"llm_api_key": "model-only", store.NOTION_FIELD: "ignored"})
    assert store._load_preferences("first")[store.NOTION_CIPHERTEXT] == cipher
    assert secret not in str(store.get_user_settings("first"))
    assert store.load_notion_token("first") == secret
    monkeypatch.setenv("MODEL_CREDENTIAL_KEY", "different-seed")
    assert (await client.get("/api/notion/pages", headers=SESSION)).status_code == 422
    assert (await client.get("/api/settings", headers=SESSION)).json()["notion_key_saved"]
    monkeypatch.setenv("MODEL_CREDENTIAL_KEY", "test-seed")
    assert (await client.put(PATH, headers=SESSION, json={"token": "replacement"})).json() == {"saved": True}
    assert store.load_notion_token("first") == "replacement"
    for _ in range(2):
        assert (await client.delete(PATH, headers=SESSION)).json() == {"saved": False}
    assert store.NOTION_CIPHERTEXT not in store._load_preferences("first")
    assert store.get_user_settings("first")["llm_api_key"] == "model-only"


@pytest.mark.asyncio
async def test_draft_search_never_replaces_saved_export_credential(client, signed_in, monkeypatch):
    saved = "synthetic-saved"
    store.save_notion_token("first", saved)
    outgoing = AsyncMock(side_effect=[
        httpx.Response(401, json={"message": saved}),
        httpx.Response(200, json={"results": []}),
        httpx.Response(201, json={"id": "fixture", "url": ""}),
    ])
    monkeypatch.setattr(notion.httpx.AsyncClient, "post", outgoing)
    monkeypatch.setattr(notion.httpx.AsyncClient, "patch", AsyncMock(return_value=httpx.Response(200)))
    monkeypatch.setattr(notion, "_prepare_export_blocks", lambda *_: [{"type": "paragraph"}])
    rejected = await client.get("/api/notion/pages", headers={**SESSION, "X-Notion-Key": "draft"})
    assert rejected.status_code == 422 and saved not in rejected.text
    assert (await client.get("/api/notion/pages", headers=SESSION)).json() == {"pages": []}
    # Use request() so our mocked outgoing post does not intercept the ASGI client.
    response = await client.request("POST", "/api/notion/export-markdown", headers=SESSION, json={
        "parent_page_id": "page", "title": "test", "markdown": "fixture",
    })
    assert response.json()["page_id"] == "fixture"
    assert [call.kwargs["headers"]["Authorization"] for call in outgoing.await_args_list] == [
        "Bearer draft", "Bearer " + saved, "Bearer " + saved,
    ]
    assert store.load_notion_token("first") == saved


@pytest.mark.asyncio
async def test_invalid_writes_and_storage_errors_are_not_confirmed_or_echoed(client, signed_in, monkeypatch):
    store.save_notion_token("first", "original")
    for value in ("", " ", "invalid token", "invalid\nvalue", "x" * 4097, [], None):
        response = await client.put(PATH, headers=SESSION, json={"token": value})
        assert response.status_code == 400
        assert "invalid" not in response.text
    assert store.load_notion_token("first") == "original"
    # Simulate a database that acknowledges a command without applying the update.
    monkeypatch.setattr(store, "_store_preferences", lambda *_: None)
    for response in (await client.put(PATH, headers=SESSION, json={"token": "other-value"}),
                     await client.delete(PATH, headers=SESSION)):
        assert response.status_code == 503
        assert "other-value" not in response.text and "original" not in response.text
    monkeypatch.setattr(store, "_load_preferences", MagicMock(side_effect=RuntimeError("sensitive")))
    response = await client.get("/api/notion/pages", headers=SESSION)
    assert response.status_code == 503 and "sensitive" not in response.text


def test_supabase_preferences_keep_model_and_notion_fields_separate(monkeypatch):
    from api import supabase_client
    monkeypatch.setenv("MODEL_CREDENTIAL_KEY", "test-seed")
    monkeypatch.setattr(store, "USE_SUPABASE", True)
    table = MagicMock()
    db = MagicMock()
    db.table.return_value = table
    rows = {}
    table.select.return_value.eq.side_effect = lambda key, owner: SimpleNamespace(
        execute=lambda: SimpleNamespace(data=[rows[owner]] if owner in rows else []))
    table.upsert.side_effect = lambda row, on_conflict: SimpleNamespace(
        execute=lambda: rows.update({row[on_conflict]: row}))
    monkeypatch.setattr(supabase_client, "get_supabase_admin_client", lambda: db)
    store.save_user_settings("a", {"whisper_api_key": "transcription-original"})
    store.save_notion_token("a", "synthetic-secret")
    store.save_user_settings("a", {"whisper_model": "different"})
    assert "synthetic-secret" not in str(rows) and "transcription-original" not in str(rows)
    assert store.get_user_settings("a")["whisper_api_key"] == "transcription-original"
    assert store.load_notion_token("a") == "synthetic-secret"
    assert store.load_notion_token("b") == ""
    store.save_notion_token("a", None)
    assert store.load_notion_token("a") == ""
    db.table.assert_called_with("user_settings")
