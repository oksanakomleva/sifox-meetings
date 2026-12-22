import asyncio
from unittest.mock import AsyncMock

import pytest

from services import join_guard, recorder as r


def test_lock_identity_ignores_invitation_parameters():
    assert join_guard.room_key("https://telemost.yandex.ru/j/123/?a=b") == join_guard.room_key("https://telemost.yandex.ru/j/123")
    assert join_guard.room_key("https://us02.zoom.us/j/123?pwd=x") == join_guard.room_key("https://zoom.us/wc/join/123")
    assert join_guard.room_key("https://telemost.yandex.ru/j/234") != join_guard.room_key("https://telemost.yandex.ru/j/123")


@pytest.mark.parametrize("browser,confirmed,retry", [(False, False, True), (True, False, False), (True, True, False)])
def test_orphan_fails_closed_if_browser_may_exist(monkeypatch, browser, confirmed, retry):
    owner = AsyncMock()
    monkeypatch.setattr(join_guard, "try_own", AsyncMock(return_value=owner))
    monkeypatch.setattr(r.models, "get_meeting", AsyncMock(return_value=dict(
        meeting_url="room", status="joining", join_confirmed=confirmed, join_browser_started=browser
    )), raising=False)
    monkeypatch.setattr(r, "find_audio_on_disk", AsyncMock(return_value=None))
    fail = AsyncMock()
    monkeypatch.setattr(r.models, "finish_join_failure", fail, raising=False)
    asyncio.run(r._recover_unowned_join("123", "room"))
    assert fail.await_args.args[2] is retry
    owner.close.assert_awaited_once()


def test_other_worker_in_room_skips_recovery(monkeypatch):
    monkeypatch.setattr(join_guard, "try_own", AsyncMock(return_value=None))
    check = AsyncMock()
    monkeypatch.setattr(r.models, "get_meeting", check, raising=False)
    asyncio.run(r._recover_unowned_join("123", "room"))
    check.assert_not_awaited()


@pytest.mark.parametrize("exception,retry", [(TimeoutError(), True), (r.JoinFailure("Звонок завершён", False), False)])
def test_pipeline_preparation_exception_is_reported(monkeypatch, exception, retry):
    monkeypatch.setattr(r, "_record_pipeline", AsyncMock(side_effect=exception))
    monkeypatch.setattr(r.models, "get_meeting", AsyncMock(return_value={"join_browser_started": False}), raising=False)
    fail = AsyncMock()
    monkeypatch.setattr(r.models, "finish_join_failure", fail, raising=False)
    asyncio.run(r._owned_pipeline("123", AsyncMock()))
    assert fail.await_args.args[2] is retry
    assert fail.await_args.args[1].strip()
