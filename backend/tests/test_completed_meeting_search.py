"""Older completed meetings remain searchable without broadening user access."""

import asyncio
import importlib.util
import sys
import types
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from api import admin, meetings
from auth.deps import get_current_user, get_test_or_admin_user


@pytest.fixture
def client(monkeypatch):
    own = AsyncMock(return_value=[{"id": "old-1"}, {"id": "old-2"}, {"id": "old-3"}])
    all_meetings = AsyncMock(return_value=[{"id": "old-1"}, {"id": "old-2"}])
    own_dates = AsyncMock(return_value=[datetime(2026, 10, 2, tzinfo=timezone.utc)])
    admin_dates = AsyncMock(return_value=[datetime(2026, 10, 2, tzinfo=timezone.utc)])
    monkeypatch.setattr(meetings.models, "get_meetings_for_user", own, raising=False)
    monkeypatch.setattr(admin.models, "get_all_meetings", all_meetings, raising=False)
    monkeypatch.setattr(meetings.models, "get_completed_meeting_starts_for_user", own_dates, raising=False)
    monkeypatch.setattr(admin.models, "get_all_completed_meeting_starts", admin_dates, raising=False)
    app = FastAPI()
    app.include_router(meetings.router)
    app.include_router(admin.router)
    app.dependency_overrides[get_current_user] = lambda: {"user_id": 7, "email": "user@sifox.ru", "is_admin": False}
    app.dependency_overrides[get_test_or_admin_user] = lambda: {"user_id": 1, "is_admin": True}
    with TestClient(app) as test_client:
        yield test_client, own, all_meetings, own_dates, admin_dates


def test_user_search_reaches_database_and_pages_results(client):
    test_client, own, _, _, _ = client
    response = test_client.get(
        "/api/meetings?limit=2&offset=100&q=+Один+Uzum+&"
        "start_from=2026-10-01T20%3A00%3A00Z&start_to=2026-10-02T20%3A00%3A00Z"
    )
    assert response.status_code == 200
    assert [m["id"] for m in response.json()["meetings"]] == ["old-1", "old-2"]
    assert response.json()["has_more"] is True
    kwargs = own.call_args.kwargs
    assert own.call_args.args == (7,)
    assert kwargs["limit"] == 3 and kwargs["offset"] == 100
    assert kwargs["search"] == "Один Uzum"
    assert kwargs["start_from"].isoformat() == "2026-10-01T20:00:00+00:00"


def test_admin_completed_search_excludes_active_meetings(client):
    test_client, _, all_meetings, _, _ = client
    response = test_client.get("/api/admin/meetings?limit=2&q=Uzum&completed_only=true")
    assert response.status_code == 200
    assert response.json()["has_more"] is False
    assert all_meetings.call_args.kwargs["completed_only"] is True
    assert all_meetings.call_args.kwargs["search"] == "Uzum"


@pytest.mark.parametrize("path", ["/api/meetings/completed-dates", "/api/admin/meetings/completed-dates"])
def test_calendar_dates_are_scoped_and_range_limited(client, path):
    test_client, _, _, own_dates, admin_dates = client
    start = "2026-10-01T20%3A00%3A00Z"
    end = "2026-11-01T20%3A00%3A00Z"
    response = test_client.get(f"{path}?start_from={start}&start_to={end}")
    assert response.status_code == 200
    assert response.json()["dates"] == ["2026-10-02T00:00:00+00:00"]
    if path.startswith("/api/admin"):
        admin_dates.assert_awaited_once()
        own_dates.assert_not_awaited()
    else:
        own_dates.assert_awaited_once()
        assert own_dates.call_args.args[0] == 7
        admin_dates.assert_not_awaited()
    assert test_client.get(
        f"{path}?start_from={start}&start_to=2026-12-01T20%3A00%3A00Z"
    ).status_code == 400


@pytest.fixture
def real_models(monkeypatch):
    encryption = types.ModuleType("utils.encryption")
    encryption.encrypt = encryption.decrypt = lambda value: value
    monkeypatch.setitem(sys.modules, "utils.encryption", encryption)
    spec = importlib.util.spec_from_file_location(
        "completed_search_models_test", Path(__file__).parents[1] / "database" / "models.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    conn = MagicMock()
    conn.fetch = AsyncMock(return_value=[])
    pool = MagicMock()
    pool.acquire.return_value.__aenter__ = AsyncMock(return_value=conn)
    pool.acquire.return_value.__aexit__ = AsyncMock(return_value=False)
    monkeypatch.setattr(module, "get_pool", AsyncMock(return_value=pool))
    monkeypatch.setattr(module, "get_user_by_id", AsyncMock(return_value={"email": "user@sifox.ru"}))
    return module, conn


def test_user_search_and_calendar_use_identical_access_rules(real_models):
    module, conn = real_models
    start = datetime(2026, 10, 1, tzinfo=timezone.utc)
    end = datetime(2026, 11, 1, tzinfo=timezone.utc)
    asyncio.run(module.get_meetings_for_user(7, limit=101, search="Uzum", start_from=start, start_to=end))
    list_sql = conn.fetch.call_args.args[0]
    assert "m.status = 'done'" in list_sql
    assert "m.transcript" in list_sql
    assert "ORDER BY m.start_time DESC NULLS LAST, m.id DESC" in list_sql
    assert conn.fetch.call_args.args[1:] == (7, "user@sifox.ru", 101, 0, "Uzum", start, end)
    asyncio.run(module.get_completed_meeting_starts_for_user(7, start, end))
    date_sql = conn.fetch.call_args.args[0]
    for access_fragment in (
        "meeting_participants mp", "calendar_meeting_links cml",
        "meeting_access_grants g", "m.recorder_user_id = $1", "m.visible_to_all = TRUE",
    ):
        assert access_fragment in list_sql and access_fragment in date_sql


def test_admin_list_can_select_completed_before_paging(real_models):
    module, conn = real_models
    asyncio.run(module.get_all_meetings(limit=201, completed_only=True, search="Один Uzum"))
    sql = conn.fetch.call_args.args[0]
    assert "m.status IN ('done', 'error', 'no_show')" in sql
    assert "ORDER BY m.start_time DESC NULLS LAST, m.id DESC" in sql
    assert conn.fetch.call_args.args[1:] == (201, 0, "Один Uzum", None, None, True)
