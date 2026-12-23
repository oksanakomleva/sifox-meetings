"""Upload of ready recordings from the web interface: rights, limits, quota."""
import asyncio
import uuid
from collections import namedtuple
from unittest.mock import AsyncMock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from api import uploads as uploads_api
from auth import deps
from services import recorder, uploads, web_uploads

MB = 1024 * 1024
GB = 1024 * MB
MP4 = b"\x00\x00\x00\x20ftypisom" + b"\x00" * 3000
OWNER, OTHER = 7, 8


class FakeModels:
    """The few queries used by the upload service, over a dict."""

    def __init__(self):
        self.rows, self.used, self.idle = {}, 0, []

    async def create_upload_meeting(self, url, title, start, user_id, status):
        mid = str(uuid.uuid4())
        self.rows[mid] = dict(id=mid, meeting_url=url, title=title, recorder_user_id=user_id,
                              status=status, error_message=None, audio_size=None)
        return mid

    async def get_meeting(self, mid):
        return self.rows.get(str(mid))

    async def update_meeting_status(self, mid, status, error=None):
        self.rows[mid].update(status=status, error_message=error)

    async def set_meeting_audio_size(self, mid, size):
        self.rows[mid]["audio_size"] = size

    async def touch_upload(self, mid):
        return mid in self.rows

    async def get_idle_upload_ids(self, user_id, url, minutes):
        return list(self.idle)

    async def delete_unfinished_upload(self, mid, user_id):
        row = self.rows.get(mid)
        if not row or row["recorder_user_id"] != user_id or row["status"] != "uploading":
            return False
        del self.rows[mid]
        return True

    async def count_all_active_upload_jobs(self):
        return sum(r["status"] in ("uploading", "transcribing", "analyzing") for r in self.rows.values())

    async def count_active_upload_jobs(self, user_id):
        return sum(r["recorder_user_id"] == user_id and r["status"] in ("uploading", "transcribing", "analyzing")
                   for r in self.rows.values())

    async def get_user_uploaded_audio_bytes(self, user_id):
        return self.used

    async def get_recent_uploads(self, user_id, url):
        return [r for r in self.rows.values()
                if r["recorder_user_id"] == user_id and r["status"] in ("transcribing", "error", "no_show")]


@pytest.fixture
def env(monkeypatch, tmp_path):
    db = FakeModels()
    monkeypatch.setattr(uploads, "models", db)
    monkeypatch.setattr(web_uploads, "models", db)
    monkeypatch.setattr(uploads.config, "AUDIO_DIR", str(tmp_path))
    monkeypatch.setattr(uploads.config, "USER_UPLOAD_QUOTA_GB", 5)
    usage = namedtuple("usage", "total used free")
    monkeypatch.setattr(web_uploads.shutil, "disk_usage", lambda _: usage(100 * GB, 0, 100 * GB))
    process = AsyncMock()
    monkeypatch.setattr(uploads, "_process_upload", process)
    user = {"user_id": OWNER, "is_admin": False, "is_active": True, "is_preview": False}
    app = FastAPI()
    app.include_router(uploads_api.router)
    app.dependency_overrides[deps.get_current_user] = lambda: user
    with TestClient(app) as client:
        yield client, user, db, tmp_path, process


def start(client, name="Встреча.mp4", size=len(MP4), title=None):
    return client.post("/api/uploads/start", json={"filename": name, "size_bytes": size, "title": title})


def test_ordinary_user_uploads_in_chunks(env):
    client, _, db, folder, process = env
    response = start(client)
    assert response.status_code == 201
    mid = response.json()["meeting_id"]
    assert db.rows[mid]["title"] == "Встреча" and db.rows[mid]["recorder_user_id"] == OWNER

    first, second = MP4[:2000], MP4[2000:]
    assert client.post(f"/api/uploads/{mid}/chunk?offset=0", content=first).json() == {"offset": 2000}
    # The response was lost and the browser sends the same chunk again.
    assert client.post(f"/api/uploads/{mid}/chunk?offset=0", content=first).json() == {"offset": 2000}
    assert client.get(f"/api/uploads/{mid}/status").json()["offset"] == 2000
    assert client.post(f"/api/uploads/{mid}/finish", json={"total_bytes": len(MP4)}).status_code == 409
    client.post(f"/api/uploads/{mid}/chunk?offset=2000", content=second)
    for _ in range(2):  # finishing twice is harmless
        assert client.post(f"/api/uploads/{mid}/finish", json={"total_bytes": len(MP4)}).status_code == 202

    process.assert_called_once_with(mid, folder / f"{mid}.mp4", discard_if_empty=True)
    assert (folder / f"{mid}.mp4").read_bytes() == MP4
    assert db.rows[mid]["audio_size"] == len(MP4)
    assert client.get("/api/uploads").json()["uploads"] == [
        {"id": mid, "title": "Встреча", "processing": True, "error": None}]


def test_another_user_cannot_touch_or_see_an_upload(env):
    client, user, db, folder, process = env
    mid = start(client).json()["meeting_id"]
    user["user_id"] = OTHER
    assert client.get(f"/api/uploads/{mid}/status").status_code == 403
    assert client.post(f"/api/uploads/{mid}/chunk?offset=0", content=MP4).status_code == 403
    # A wrong file must not let a stranger discard somebody else's upload either.
    assert client.post(f"/api/uploads/{mid}/chunk?offset=0", content=b"text" * 500).status_code == 403
    assert client.post(f"/api/uploads/{mid}/finish", json={"total_bytes": 5000}).status_code == 403
    assert client.post(f"/api/uploads/{mid}/cancel").status_code == 403
    assert mid in db.rows and (folder / f"{mid}.webm.part").exists()
    db.rows[mid]["status"] = "transcribing"
    assert client.get("/api/uploads").json() == {"uploads": []}
    process.assert_not_called()


def test_preview_is_read_only(env):
    client, user, db, _, _ = env
    mid = start(client).json()["meeting_id"]
    user["is_preview"] = True
    assert start(client).status_code == 403
    for method, path, kwargs in (
        ("GET", "status", {}), ("POST", "chunk?offset=0", {"content": MP4}),
        ("POST", "finish", {"json": {"total_bytes": 5000}}), ("POST", "cancel", {}),
    ):
        assert client.request(method, f"/api/uploads/{mid}/{path}", **kwargs).status_code == 403
    assert client.get("/api/uploads").status_code == 200
    assert list(db.rows) == [mid]


@pytest.mark.parametrize("session,status", [(None, 401), ({"user_id": 7, "is_active": False}, 403)])
def test_requires_an_active_account(env, monkeypatch, session, status):
    client, *_ = env
    client.app.dependency_overrides.clear()
    monkeypatch.setattr(deps.models, "get_session", AsyncMock(return_value=session), raising=False)
    client.cookies.set("session", "s")
    assert start(client).status_code == status
    assert client.get("/api/uploads").status_code == status


@pytest.mark.parametrize("name,size,status", [
    ("notes.pdf", 5000, 400), ("noextension", 5000, 400), ("a.mp3", 10, 400),
    ("a.mp4", 500 * MB + 1, 413),
])
def test_rejects_wrong_type_or_size_before_upload(env, name, size, status):
    client, _, db, _, _ = env
    assert start(client, name, size).status_code == status
    assert not db.rows


@pytest.mark.parametrize("content", [
    b"#EXTM3U\n#EXTINF:1,\nfile:///etc/passwd\n" * 50, b"%PDF-1.7" + b"x" * 3000,
    "текст".encode("utf-16") * 300, b"\xff\xd8\xff\xe0" + b"x" * 3000,
])
def test_disguised_file_is_rejected_on_the_first_chunk(env, content):
    client, _, db, folder, _ = env
    mid = start(client, "a.mp3", len(content)).json()["meeting_id"]
    response = client.post(f"/api/uploads/{mid}/chunk?offset=0", content=content)
    assert response.status_code == 400 and "не похож" in response.json()["detail"]
    assert not db.rows and not list(folder.iterdir())


@pytest.mark.parametrize("head,suffix", [
    (MP4, ".mp4"), (b"\x1a\x45\xdf\xa3abc", ".webm"), (b"OggS\0", ".ogg"), (b"ID3\x04", ".mp3"),
    (b"\xff\xfb\x90\x64", ".mp3"), (b"\0" * 20 + b"\xff\xf3\x40", ".mp3"),
    (b"RIFF\x10\0\0\0WAVEfmt ", ".wav"), (b"RIFF\x10\0\0\0AVI ", None), (b"", None), (b"\0" * 50, None),
])
def test_detects_format_by_content(head, suffix):
    assert web_uploads.detect_media_suffix(head) == suffix


def test_chunk_size_is_limited(env):
    client, *_ = env
    mid = start(client, size=20 * MB).json()["meeting_id"]
    body = MP4 + b"\0" * (8 * MB)
    assert client.post(f"/api/uploads/{mid}/chunk?offset=0", content=body).status_code == 413
    # No Content-Length: the limit applies to what is actually received.
    assert client.post(f"/api/uploads/{mid}/chunk?offset=0", content=iter([body])).status_code == 413


def test_total_size_is_limited_whatever_was_declared(env, monkeypatch):
    client, *_ = env
    mid = start(client).json()["meeting_id"]
    monkeypatch.setattr(uploads, "MAX_UPLOAD_BYTES", 4000)
    assert client.post(f"/api/uploads/{mid}/chunk?offset=0", content=MP4).status_code == 200
    assert client.post(f"/api/uploads/{mid}/chunk?offset={len(MP4)}", content=b"x" * 2000).status_code == 413


@pytest.mark.parametrize("used,size,status", [
    (5 * GB, 5000, 413), (5 * GB - 100 * MB, 101 * MB, 413), (5 * GB - 100 * MB, 100 * MB, 201),
])
def test_quota_includes_the_new_file(env, used, size, status):
    client, _, db, _, _ = env
    db.used = used
    assert start(client, size=size).status_code == status


def test_parallel_upload_limit(env):
    client, user, *_ = env
    assert [start(client).status_code for _ in range(4)] == [201, 201, 201, 429]
    user["user_id"] = OTHER
    assert start(client).status_code == 201


def test_abandoned_uploads_do_not_block_new_ones(env):
    client, _, db, folder, _ = env
    old = [start(client).json()["meeting_id"] for _ in range(3)]
    db.idle = old
    assert start(client).status_code == 201
    assert not set(old) & set(db.rows)
    assert len(list(folder.iterdir())) == 1


def test_keeps_disk_space_for_live_recordings(env, monkeypatch):
    client, _, db, _, _ = env
    usage = namedtuple("usage", "total used free")
    monkeypatch.setattr(web_uploads.shutil, "disk_usage", lambda _: usage(GB, 0, 550 * MB))
    assert start(client, size=100 * MB).status_code == 507
    assert not db.rows


def test_cancel_removes_everything(env):
    client, _, db, folder, _ = env
    mid = start(client).json()["meeting_id"]
    assert client.post(f"/api/uploads/{mid}/cancel").status_code == 204
    assert not db.rows and not list(folder.iterdir())
    assert client.post(f"/api/uploads/{mid}/chunk?offset=0", content=MP4).status_code == 404


def test_cancel_during_a_chunk_leaves_no_file(env, monkeypatch):
    client, _, db, folder, _ = env
    mid = start(client).json()["meeting_id"]
    monkeypatch.setattr(db, "touch_upload", AsyncMock(return_value=False))
    assert client.post(f"/api/uploads/{mid}/chunk?offset=0", content=MP4).status_code == 404
    assert not list(folder.iterdir())


def test_failures_are_explained_without_internals(env):
    client, _, db, _, _ = env
    for status in ("error", "no_show"):
        mid = start(client).json()["meeting_id"]
        db.rows[mid].update(status=status, error_message="ffmpeg exited 1: /audio/x.mp4")
    failed, silent = client.get("/api/uploads").json()["uploads"]
    assert "Не удалось обработать" in failed["error"] and "/audio" not in failed["error"]
    assert "распознать речь" in silent["error"] and not silent["processing"]


@pytest.mark.parametrize("discard", [True, False])
def test_only_a_web_upload_without_speech_is_discarded(monkeypatch, discard):
    db = FakeModels()
    db.rows["m"] = {"status": "transcribing"}
    finalize = AsyncMock()
    monkeypatch.setattr(uploads, "models", db)
    monkeypatch.setattr(recorder, "transcribe_and_analyze", AsyncMock(side_effect=recorder.EmptyRecordingError("x")))
    monkeypatch.setattr(recorder, "_finalize_no_show", finalize)
    asyncio.run(uploads._process_upload("m", None, discard_if_empty=discard))
    assert finalize.await_count == int(discard)
    assert db.rows["m"]["status"] == ("transcribing" if discard else "error")


def test_admin_multipart_upload_still_works(env):
    from api import admin
    client, _, db, folder, process = env
    client.app.include_router(admin.router)
    client.app.dependency_overrides[deps.get_test_or_admin_user] = lambda: {"user_id": 1, "is_admin": True}
    response = client.post("/api/admin/recordings/upload", files={"file": ("call.mp3", b"ID3" + b"x" * 3000)})
    assert response.status_code == 202
    mid = response.json()["meeting_id"]
    assert db.rows[mid]["recorder_user_id"] == 1 and (folder / f"{mid}.mp3").exists()
    process.assert_called_once()


def test_ordinary_user_cannot_use_the_admin_endpoint(env, monkeypatch):
    from api import admin
    client, *_ = env
    client.app.include_router(admin.router)
    monkeypatch.setattr(deps.models, "get_session", AsyncMock(
        return_value={"user_id": 7, "is_active": True, "is_admin": False}), raising=False)
    client.cookies.set("session", "s")
    response = client.post("/api/admin/recordings/upload", files={"file": ("call.mp3", b"ID3" + b"x" * 3000)})
    assert response.status_code == 403
