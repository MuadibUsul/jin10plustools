from __future__ import annotations

import hashlib
import json
import re
import time
import uuid
from typing import Annotated
from urllib.parse import unquote
from pydantic import BaseModel, Field

from fastapi import APIRouter, Header, HTTPException, Request, Response, status
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import FileResponse, StreamingResponse
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from app.config import get_settings
from app.db.models import Asset
from app.deps import CurrentUser, DbSession, Editor
from app.schemas import AssetExistsRequest, AssetExistsResponse
from app.services.storage import asset_path, delete_file, purge_expired_asset_uploads, read_bytes, write_atomic
from app.services.asset_upload import upload_lock

router = APIRouter(prefix="/api/assets", tags=["assets"])

_ALLOWED_MIME = {"image/jpeg", "image/png", "image/gif", "image/webp"}
_ASSET_ID_RE = re.compile(r"^[0-9a-f]{32}$")
_UPLOAD_ID_RE = re.compile(r"^(\d{10})-([0-9a-f]{32})$")
_ASSET_CHUNK_BYTES = 2 * 1024 * 1024


class AssetUploadComplete(BaseModel):
    source_url: str = Field(min_length=1, max_length=4096)
    mime: str
    size: int = Field(gt=0)
    sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    chunk_count: int = Field(gt=0, le=8)


def _upload_dir(team_id, upload_id: str):
    match = _UPLOAD_ID_RE.fullmatch(upload_id)
    if not match:
        raise HTTPException(404, "图片上传任务不存在")
    timestamp = match.group(1)
    return get_settings().storage_dir / ".asset-uploads" / timestamp / str(team_id) / upload_id


def _load_upload_manifest(team_id, upload_id: str) -> dict:
    folder = _upload_dir(team_id, upload_id)
    raw = read_bytes(folder / "manifest.json")
    if raw is None:
        raise HTTPException(404, "图片上传任务不存在或已过期")
    try:
        manifest = json.loads(raw)
    except (ValueError, UnicodeDecodeError):
        raise HTTPException(409, "图片上传任务数据损坏") from None
    if not isinstance(manifest, dict):
        raise HTTPException(409, "图片上传任务数据损坏")
    if manifest.get("team_id") != str(team_id) or manifest.get("upload_id") != upload_id:
        raise HTTPException(404, "图片上传任务不存在")
    return manifest


def _clear_upload(folder, *, max_chunks: int = 8) -> None:
    for index in range(max_chunks):
        try:
            delete_file(folder / f"{index:02d}.part")
        except Exception:
            pass
    try:
        delete_file(folder / "manifest.json")
    except Exception:
        pass


def _stream_bytes(data: bytes, chunk_size: int = 64 * 1024):
    for offset in range(0, len(data), chunk_size):
        yield data[offset:offset + chunk_size]


def _matches_image_magic(data: bytes, mime: str) -> bool:
    if mime == "image/jpeg":
        return data.startswith(b"\xff\xd8")
    if mime == "image/png":
        return data.startswith(b"\x89PNG\r\n\x1a\n")
    if mime == "image/gif":
        return data.startswith((b"GIF87a", b"GIF89a"))
    if mime == "image/webp":
        return len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP"
    return False


def _persist_asset(
    db: DbSession,
    *,
    team_id,
    user_id,
    asset_id: str,
    source_url: str,
    mime: str,
    raw: bytes,
) -> int:
    with upload_lock(db, team_id, asset_id):
        if db.get(Asset, (team_id, asset_id)) is not None:
            db.commit()
            return status.HTTP_200_OK
        path = asset_path(team_id, asset_id)
        write_atomic(path, raw)
        db.add(
            Asset(
                team_id=team_id,
                id=asset_id,
                source_url=source_url,
                mime=mime,
                size=len(raw),
                sha256=hashlib.sha256(raw).hexdigest(),
                path=str(path.relative_to(get_settings().storage_dir)),
                uploaded_by=user_id,
            )
        )
        try:
            db.commit()
        except IntegrityError:
            db.rollback()
            raise HTTPException(409, "图片保存冲突，请重新同步") from None
    return status.HTTP_201_CREATED


def expected_asset_id(source_url: str) -> str:
    """与插件 assetIdForUrl 一致：sha256(原图地址) 前 32 位"""
    return hashlib.sha256(source_url.encode()).hexdigest()[:32]


@router.post("/exists", response_model=AssetExistsResponse)
def exists(body: AssetExistsRequest, db: DbSession, user: CurrentUser) -> AssetExistsResponse:
    """批量查询哪些图片服务端还没有，插件只上传缺失的"""
    ids = set(body.ids)
    have = set(db.scalars(select(Asset.id).where(Asset.team_id == user.team_id, Asset.id.in_(ids))))
    return AssetExistsResponse(missing=sorted(ids - have))


@router.post("/uploads/{asset_id}")
def begin_upload(
    asset_id: str,
    db: DbSession,
    user: Editor,
    content_type: Annotated[str, Header()],
    x_source_url: Annotated[str, Header()],
    x_asset_size: Annotated[int, Header(gt=0)],
):
    source_url = unquote(x_source_url)
    if not _ASSET_ID_RE.fullmatch(asset_id) or asset_id != expected_asset_id(source_url):
        raise HTTPException(400, "图片 ID 与原图地址不匹配")
    mime = content_type.split(";")[0].strip().lower()
    if mime not in _ALLOWED_MIME:
        raise HTTPException(415, f"不支持的图片类型 {mime}")
    if x_asset_size > get_settings().max_asset_bytes:
        raise HTTPException(413, "图片过大")
    if db.get(Asset, (user.team_id, asset_id)) is not None:
        return {"exists": True}

    purge_expired_asset_uploads()
    timestamp = int(time.time())
    upload_id = f"{timestamp}-{uuid.uuid4().hex}"
    folder = _upload_dir(user.team_id, upload_id)
    manifest = {
        "upload_id": upload_id,
        "team_id": str(user.team_id),
        "asset_id": asset_id,
        "source_url": source_url,
        "mime": mime,
        "created_at": timestamp,
    }
    write_atomic(folder / "manifest.json", json.dumps(manifest, separators=(",", ":")).encode())
    return {"exists": False, "upload_id": upload_id, "chunk_size": _ASSET_CHUNK_BYTES}


@router.put("/uploads/{upload_id}/{chunk_index:int}", status_code=204)
async def upload_chunk(upload_id: str, chunk_index: int, request: Request, user: Editor):
    if not _UPLOAD_ID_RE.fullmatch(upload_id) or not 0 <= chunk_index < 8:
        raise HTTPException(404, "图片上传任务不存在")
    folder = _upload_dir(user.team_id, upload_id)
    _load_upload_manifest(user.team_id, upload_id)
    data = bytearray()
    async for chunk in request.stream():
        data.extend(chunk)
        if len(data) > _ASSET_CHUNK_BYTES:
            raise HTTPException(413, "图片分块过大，请更新采集插件后重试")
    if not data:
        raise HTTPException(400, "图片分块内容为空")
    write_atomic(folder / f"{chunk_index:02d}.part", bytes(data))
    return Response(status_code=204)


@router.post("/uploads/{upload_id}/complete")
def complete_upload(upload_id: str, body: AssetUploadComplete, db: DbSession, user: Editor):
    folder = _upload_dir(user.team_id, upload_id)
    manifest = _load_upload_manifest(user.team_id, upload_id)
    asset_id = manifest["asset_id"]
    if body.source_url != manifest["source_url"] or body.mime != manifest["mime"]:
        raise HTTPException(409, "图片上传信息与初始化请求不一致")
    limit = get_settings().max_asset_bytes
    if body.size > limit:
        raise HTTPException(413, "图片过大")
    expected_chunks = (body.size + _ASSET_CHUNK_BYTES - 1) // _ASSET_CHUNK_BYTES
    if body.chunk_count != expected_chunks:
        raise HTTPException(400, "图片分块数量不正确")
    if db.get(Asset, (user.team_id, asset_id)) is not None:
        _clear_upload(folder)
        return Response(status_code=200)

    content = bytearray()
    try:
        for index in range(body.chunk_count):
            chunk = read_bytes(folder / f"{index:02d}.part")
            if chunk is None:
                raise HTTPException(409, "图片分块缺失，请重新同步素材")
            expected_size = min(_ASSET_CHUNK_BYTES, body.size - index * _ASSET_CHUNK_BYTES)
            if len(chunk) != expected_size:
                raise HTTPException(409, "图片分块大小不正确，请重新同步素材")
            content.extend(chunk)
        raw = bytes(content)
        if len(raw) != body.size or hashlib.sha256(raw).hexdigest() != body.sha256:
            raise HTTPException(409, "图片校验失败，请重新同步素材")
        if not _matches_image_magic(raw, body.mime):
            raise HTTPException(415, "图片文件内容与声明类型不符")
        if asset_id != expected_asset_id(body.source_url):
            raise HTTPException(400, "图片 ID 与原图地址不匹配")
        code = _persist_asset(
            db, team_id=user.team_id, user_id=user.id, asset_id=asset_id,
            source_url=body.source_url, mime=body.mime, raw=raw,
        )
        return Response(status_code=code)
    except HTTPException as exc:
        if exc.status_code in (400, 409, 413, 415):
            _clear_upload(folder)
        raise
    finally:
        content.clear()
        if db.get(Asset, (user.team_id, asset_id)) is not None:
            _clear_upload(folder)


@router.put("/{asset_id}", status_code=status.HTTP_201_CREATED)
async def upload(
    asset_id: str,
    request: Request,
    db: DbSession,
    user: Editor,
    content_type: Annotated[str, Header()],
    x_source_url: Annotated[str, Header()],
) -> Response:
    """上传图片原始字节（幂等：已存在则直接返回 200）"""
    source_url = unquote(x_source_url)
    if not _ASSET_ID_RE.fullmatch(asset_id) or asset_id != expected_asset_id(source_url):
        raise HTTPException(status.HTTP_400_BAD_REQUEST, detail="图片 ID 与原图地址不匹配")
    mime = content_type.split(";")[0].strip().lower()
    if mime not in _ALLOWED_MIME:
        raise HTTPException(status.HTTP_415_UNSUPPORTED_MEDIA_TYPE, detail=f"不支持的图片类型 {mime}")

    exists_already = await run_in_threadpool(db.get, Asset, (user.team_id, asset_id))
    if exists_already is not None:
        return Response(status_code=status.HTTP_200_OK)

    limit = get_settings().max_asset_bytes
    if get_settings().storage_backend == "supabase":
        # Keep compatibility with old extensions, but leave headroom below the
        # Vercel Hobby 4.5 MB invocation cap. New extensions use chunked uploads.
        limit = min(limit, 4_000_000)
    data = bytearray()
    async for chunk in request.stream():
        data.extend(chunk)
        if len(data) > limit:
            detail = "图片过大，请更新采集插件后重试" if get_settings().storage_backend == "supabase" else "图片过大"
            raise HTTPException(status.HTTP_413_CONTENT_TOO_LARGE, detail=detail)
    if not data:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, detail="图片内容为空")
    raw = bytes(data)
    if not _matches_image_magic(raw, mime):
        raise HTTPException(status.HTTP_415_UNSUPPORTED_MEDIA_TYPE, detail="图片文件内容与声明类型不符")

    code = await run_in_threadpool(
        _persist_asset,
        db,
        team_id=user.team_id,
        user_id=user.id,
        asset_id=asset_id,
        source_url=source_url,
        mime=mime,
        raw=raw,
    )
    return Response(status_code=code)


@router.get("/{asset_id}")
def download(asset_id: str, db: DbSession, user: CurrentUser):
    if not _ASSET_ID_RE.fullmatch(asset_id):
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="图片不存在")
    asset = db.get(Asset, (user.team_id, asset_id))
    if asset is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="图片不存在")
    root = get_settings().storage_dir.resolve()
    path = asset_path(user.team_id, asset_id).resolve()
    if not path.is_relative_to(root):
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="图片不存在")
    if get_settings().storage_backend == 'supabase':
        data = read_bytes(path)
        if data is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, detail="图片不存在")
        return StreamingResponse(_stream_bytes(data), media_type=asset.mime, headers={
            "Cache-Control": "private, max-age=31536000, immutable",
            "X-Content-Type-Options": "nosniff",
        })
    if not path.is_file():
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="图片不存在")
    return FileResponse(
        path,
        media_type=asset.mime,
        headers={
            "Cache-Control": "private, max-age=31536000, immutable",
            "X-Content-Type-Options": "nosniff",
        },
    )
