"""Calendar selection is self-service but scoped to its OAuth owner."""

import asyncio
import importlib.util
import sys
import types
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

from fastapi import FastAPI
from fastapi.testclient import TestClient

from api import meetings
from api import auth
from auth.deps import get_current_user


def test_user_lists_only_own_calendars(monkeypatch):
    get_calendars = AsyncMock(side_effect=[
        [{"id": 1, "name": "Managed"}],
        [{"id": 2, "name": "Available"}],
    ])
    monkeypatch.setattr(meetings.models, "get_calendars", get_calendars, raising=False)
    app = FastAPI()
    app.include_router(meetings.router)
    app.dependency_overrides[get_current_user] = lambda: {"user_id": 7, "is_admin": False}
    with TestClient(app) as client:
        response = client.get("/api/meetings/my-calendars")
    assert response.status_code == 200
    assert [item["id"] for item in response.json()["calendars"]] == [1, 2]
    assert get_calendars.await_args_list[0].kwargs == {"owner_user_id": 7}
    assert get_calendars.await_args_list[1].kwargs == {"owner_user_id": 7, "managed": False}


def test_user_cannot_enable_another_users_calendar(monkeypatch):
    update = AsyncMock(return_value=False)
    monkeypatch.setattr(meetings.models, "set_own_calendar_record_enabled", update, raising=False)
    app = FastAPI()
    app.include_router(meetings.router)
    app.dependency_overrides[get_current_user] = lambda: {"user_id": 7, "is_admin": False}
    with TestClient(app) as client:
        response = client.patch("/api/meetings/my-calendars/99", json={"record_enabled": True})
    assert response.status_code == 404
    update.assert_awaited_once_with(7, 99, True)


def test_calendar_update_sql_checks_owner(monkeypatch):
    encryption = types.ModuleType("utils.encryption")
    encryption.encrypt = encryption.decrypt = lambda value: value
    monkeypatch.setitem(sys.modules, "utils.encryption", encryption)
    spec = importlib.util.spec_from_file_location(
        "own_calendars_models_test", Path(__file__).parents[1] / "database" / "models.py"
    )
    models = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(models)
    conn = MagicMock()
    conn.fetchrow = AsyncMock(return_value=None)
    pool = MagicMock()
    pool.acquire.return_value.__aenter__ = AsyncMock(return_value=conn)
    pool.acquire.return_value.__aexit__ = AsyncMock(return_value=False)
    monkeypatch.setattr(models, "get_pool", AsyncMock(return_value=pool))
    assert asyncio.run(models.set_own_calendar_record_enabled(7, 99, True)) is False
    sql, user_id, calendar_id, enabled = conn.fetchrow.await_args.args
    assert "owner_user_id = $1" in sql
    assert (user_id, calendar_id, enabled) == (7, 99, True)


def test_ru_user_can_enable_own_calendar_without_administrator(monkeypatch):
    update = AsyncMock(return_value=True)
    monkeypatch.setattr(meetings.models, "set_own_calendar_record_enabled", update, raising=False)
    app = FastAPI()
    app.include_router(meetings.router)
    session = {"user_id": 7, "email": "person@sifox.ru", "is_admin": False}
    app.dependency_overrides[get_current_user] = lambda: session
    with TestClient(app) as client:
        assert client.patch("/api/meetings/my-calendars/42", json={"record_enabled": True}).status_code == 200
        session["is_preview"] = True
        assert client.patch("/api/meetings/my-calendars/42", json={"record_enabled": False}).status_code == 403
    update.assert_awaited_once_with(7, 42, True)


def test_ru_user_can_connect_verified_google_calendar_without_administrator(monkeypatch):
    session = AsyncMock(return_value={
        "user_id": 7, "email": "person@sifox.ru", "is_admin": False, "is_active": True,
    })
    monkeypatch.setattr(auth.models, "get_session", session, raising=False)
    monkeypatch.setattr(auth.google_oauth, "get_calendar_url", lambda *args, **kwargs: "https://accounts.google.com/test")
    monkeypatch.setattr(auth.models, "get_google_token", AsyncMock(return_value=None), raising=False)
    save = AsyncMock()
    auto_enable = AsyncMock()
    monkeypatch.setattr(auth.models, "save_google_token", save, raising=False)
    monkeypatch.setattr(auth.models, "auto_enable_primary_calendar", auto_enable, raising=False)
    from services import calendar_sync
    monkeypatch.setattr(calendar_sync, "sync_user_calendars", AsyncMock())
    monkeypatch.setattr(calendar_sync, "sync_user_events", AsyncMock())

    result = asyncio.run(auth.connect_calendar(session_token="web-session"))
    assert result.headers["location"] == "https://accounts.google.com/test"
    result = asyncio.run(auth._process_callback({
        "purpose": "calendar",
        "existing_user_id": 7,
        "user_info": {"sub": "account-id", "email": "test@gmail.com", "email_verified": True},
        "tokens": {"token": "access", "refresh_token": "refresh", "expiry": None},
    }, None, "web-session"))
    assert "calendar_connected=1&calendar_requires_selection=1" in result.headers["location"]
    save.assert_awaited_once()
    auto_enable.assert_not_awaited()
