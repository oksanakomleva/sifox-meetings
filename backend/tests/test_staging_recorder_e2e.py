from pathlib import Path
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from api import admin
from config import config
from services import staging_recorder_e2e as e2e


@pytest.fixture
def staging_client(monkeypatch):
    monkeypatch.setattr(config, "APP_ENV", "staging")
    monkeypatch.setattr(config, "STAGING_E2E_ROOM_URL", "https://telemost.yandex.ru/j/test-123")
    monkeypatch.setattr(config, "TEST_API_KEY", "only-for-tests")
    monkeypatch.setattr(e2e, "fixture_path", lambda: Path(__file__))
    app = FastAPI()
    app.include_router(admin.router)
    with TestClient(app) as client:
        yield client


URL = "/api/admin/test/recorder-e2e"
AUTH = {"X-Test-Api-Key": "only-for-tests"}


def test_requires_auth_and_does_not_take_caller_room(staging_client, monkeypatch):
    mid = uuid4()
    create = AsyncMock(return_value=({"id": mid, "status": "pending"}, False))
    monkeypatch.setattr(admin.models, "create_staging_recorder_e2e", create, raising=False)
    assert staging_client.post(URL).status_code == 401
    response = staging_client.post(URL, headers=AUTH, json={"room": "https://not-a-test.example"})
    assert response.status_code == 202
    assert response.json() == {"meeting_id": str(mid), "status": "pending", "reused": False}
    create.assert_awaited_once_with(config.STAGING_E2E_ROOM_URL)


@pytest.mark.parametrize("environment,room", [
    ("production", "https://telemost.yandex.ru/j/test-123"), ("staging", ""),
    ("staging", "https://zoom.us/j/123456789"), ("staging", "https://evil.example/j/test-123"),
])
def test_disabled_outside_configured_staging(staging_client, monkeypatch, environment, room):
    monkeypatch.setattr(config, "APP_ENV", environment)
    monkeypatch.setattr(config, "STAGING_E2E_ROOM_URL", room)
    create = AsyncMock()
    monkeypatch.setattr(admin.models, "create_staging_recorder_e2e", create, raising=False)
    assert staging_client.post(URL, headers=AUTH).status_code == 404
    create.assert_not_awaited()


def test_does_not_attach_to_an_ordinary_meeting(staging_client, monkeypatch):
    create = AsyncMock(return_value=(None, True))
    monkeypatch.setattr(admin.models, "create_staging_recorder_e2e", create, raising=False)
    assert staging_client.post(URL, headers=AUTH).status_code == 409


def test_status_exposes_checks_not_meeting_data(staging_client, monkeypatch):
    path = URL + "/" + str(uuid4())
    meeting = dict(meeting_url=config.STAGING_E2E_ROOM_URL, staging_recorder_e2e=False,
                   status="done", join_confirmed=True, join_attempts=2, audio_path="secret.wav",
                   audio_size=5000, transcript="private", summary="private")
    monkeypatch.setattr(admin.models, "get_meeting", AsyncMock(return_value=meeting), raising=False)
    assert staging_client.get(path, headers=AUTH).status_code == 404
    meeting["staging_recorder_e2e"] = True
    response = staging_client.get(path, headers=AUTH)
    assert response.status_code == 200
    assert response.json()["audio_saved"] and response.json()["transcript_saved"]
    assert response.json()["protocol_saved"] and response.json()["joined"]
    assert "secret" not in response.text and "private" not in response.text
