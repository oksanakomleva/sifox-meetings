"""Upload of ready recordings (mp4/mp3/…) from the web interface, in chunks."""
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import Response
from pydantic import AwareDatetime, BaseModel, Field

from auth.deps import get_current_user
from services import uploads, web_uploads

router = APIRouter(prefix="/api/uploads", tags=["uploads"])

CurrentUser = Annotated[dict, Depends(get_current_user)]


async def get_uploader(user: CurrentUser) -> dict:
    # "View as user" is read-only: it must not create real recordings.
    if user.get("is_preview"):
        raise HTTPException(403, "В режиме просмотра нельзя загружать записи")
    return user


Uploader = Annotated[dict, Depends(get_uploader)]


class StartRequest(BaseModel):
    filename: str = Field(min_length=1, max_length=300)
    size_bytes: int = Field(ge=0)
    title: str | None = Field(default=None, max_length=300)
    # When the meeting took place, with a time zone; by default the upload time.
    started_at: AwareDatetime | None = None


class FinishRequest(BaseModel):
    total_bytes: int = Field(ge=0, le=uploads.MAX_UPLOAD_BYTES)


@router.get("")
async def recent_uploads(user: CurrentUser):
    """The caller's own uploads that are being processed or recently failed."""
    return {"uploads": await web_uploads.recent(user["user_id"])}


@router.post("/start", status_code=201)
async def start_upload(body: StartRequest, user: Uploader):
    return await web_uploads.start(
        user["user_id"], filename=body.filename, size_bytes=body.size_bytes, title=body.title,
        started_at=body.started_at,
    )


@router.get("/{meeting_id}/status")
async def upload_status(meeting_id: UUID, user: Uploader):
    return await uploads.get_chunked_upload_status(str(meeting_id), recorder_user_id=user["user_id"])


@router.post("/{meeting_id}/chunk")
async def upload_chunk(meeting_id: UUID, offset: int, request: Request, user: Uploader):
    chunk = await uploads.read_chunk_body(request)
    return {"offset": await web_uploads.append(
        str(meeting_id), user["user_id"], offset=offset, chunk=chunk,
    )}


@router.post("/{meeting_id}/finish", status_code=202)
async def finish_upload(meeting_id: UUID, body: FinishRequest, user: Uploader):
    await web_uploads.finish(str(meeting_id), user["user_id"], total_bytes=body.total_bytes)
    return {"meeting_id": str(meeting_id), "status": "processing"}


@router.post("/{meeting_id}/cancel", status_code=204)
async def cancel_upload(meeting_id: UUID, user: Uploader):
    await web_uploads.cancel(str(meeting_id), user["user_id"])
    return Response(status_code=204)
