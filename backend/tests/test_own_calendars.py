"""Calendar selection is self-service but scoped to its OAuth owner."""

import asyncio
import importlib.util
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

from fastapi import FastAPI
from fastapi.testclient import TestClient

from api import meetings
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
