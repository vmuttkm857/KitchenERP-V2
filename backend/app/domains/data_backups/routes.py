"""HTTP endpoints for the protected native backup preview."""

from typing import Annotated
from urllib.parse import urlsplit

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session
from starlette.concurrency import run_in_threadpool

from app.api.dependencies import get_db_session
from app.domains.auth.dependencies import require_admin
from app.domains.auth.passwords import verify_password
from app.domains.users.models import User
from .archive import ArchiveError, direct
from .service import IDENTIFIER, UPLOAD_LIMIT, TransferConflict, WebTransfer, fresh_id, read

Admin = Annotated[User, Depends(require_admin)]
DbSession = Annotated[Session, Depends(get_db_session)]


class Confirm(BaseModel):
    password: str = Field(min_length=1, max_length=1024)
    acknowledge_missing: bool = False


class GateMiddleware:
    def __init__(self, app, service):
        self.app = app
        self.service = service

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or not scope["path"].startswith("/api/"):
            return await self.app(scope, receive, send)
        if scope["path"].startswith("/api/v1/data-backups/") and scope["method"] not in {"GET", "HEAD", "OPTIONS"}:
            request = Request(scope)
            origin = request.headers.get("origin", "")
            if (origin not in self.service.settings.cors_origins
                    or urlsplit(origin).netloc != request.headers.get("host")
                    or urlsplit(origin).scheme != request.url.scheme
                    or request.headers.get("sec-fetch-site") in {"cross-site", "same-site"}):
                return await JSONResponse({"detail": "備份操作必須來自本網站。"}, status_code=403)(scope, receive, send)
        gate = self.service.gate
        status = gate.admit()
        if status:
            return await JSONResponse({"detail": "備份或還原維護中。"}, status_code=status)(scope, receive, send)
        try:
            await self.app(scope, receive, send)
        finally:
            gate.release()


def backup_router(service: WebTransfer):
    router = APIRouter(prefix="/api/v1/data-backups", tags=["data-backups"])

    def execute(action, actor, callback):
        try:
            return callback()
        except TransferConflict as error:
            service.audit(action + "_rejected", actor)
            raise HTTPException(409, str(error)) from None
        except ArchiveError as error:
            service.audit(action + "_rejected", actor)
            raise HTTPException(400, str(error)) from None
        except Exception:
            service.audit(action + "_failed", actor)
            raise HTTPException(503, "無法完成作業，請查看本機管理紀錄。") from None

    def identify(user, password, db):
        actor = str(user.id)
        if not verify_password(password, user.password_hash):
            service.audit("reauthentication_rejected", actor)
            raise HTTPException(403, "管理員密碼不正確。")
        db.rollback()
        return actor

    @router.get("/status")
    def status(_user: Admin):
        return {"enabled": True, "history": service.listing(),
                "missing_media": len(service.state.get("missing_media", []))}

    @router.post("/export")
    def export(auth: Confirm, user: Admin, db: DbSession, request: Request):
        if "handoff" in request.query_params:
            raise HTTPException(400, "移交功能已取消，請重新整理頁面後下載備份。")
        actor = identify(user, auth.password, db)
        return execute("export", actor, lambda: {"id": service.export(actor)})

    @router.get("/history/{item}/download")
    def download(item: str, user: Admin):
        def get():
            entry = service.item(item)
            return FileResponse(service.valid_item(entry), media_type="application/zip",
                                filename=f"KitchenERP-{item}.zip")
        return execute("download", str(user.id), get)

    @router.post("/upload", status_code=201)
    async def upload(request: Request, user: Admin):
        if request.headers.get("x-backup-source") == "peer":
            raise HTTPException(400, "移交功能已取消，請重新整理頁面後上傳備份。")
        if request.headers.get("content-type") != "application/octet-stream":
            raise HTTPException(415, "請上傳 KitchenERP ZIP 或 PostgreSQL BACKUP。")
        length = request.headers.get("content-length")
        if length and (not length.isascii() or not length.isdigit() or int(length) > UPLOAD_LIMIT):
            raise HTTPException(413, "備份超過上傳容量限制。")
        actor = str(user.id)
        item = fresh_id()
        path = service.inbox / (item + ".zip")
        total = 0
        finished = False
        try:
            with path.open("xb") as output:
                async for block in request.stream():
                    total += len(block)
                    if total > UPLOAD_LIMIT:
                        raise HTTPException(413, "備份超過上傳容量限制。")
                    output.write(block)
            result = await run_in_threadpool(execute, "upload", actor,
                                             lambda: service.inspect(path, item, actor))
            finished = True
            return result
        finally:
            if not finished:
                path.unlink(missing_ok=True)

    @router.post("/uploads/{item}/import")
    def apply_upload(item: str, auth: Confirm, user: Admin, db: DbSession):
        actor = identify(user, auth.password, db)

        def apply():
            if not IDENTIFIER.fullmatch(item):
                raise ArchiveError("找不到已驗證的上傳。")
            saved = read(service.inbox / (item + ".json"))
            path = service.inbox / (item + ".zip")
            if saved["actor"] != actor or not direct(path):
                raise ArchiveError("找不到已驗證的上傳。")
            result = service.restore(path, actor, expected_id=saved["booking"],
                                     confirmation=saved["sha"], expected_missing=saved.get("missing_media", []),
                                     acknowledge_missing=auth.acknowledge_missing)
            # Only this service's private upload spool is removed.
            path.unlink(missing_ok=True)
            (service.inbox / (item + ".json")).unlink(missing_ok=True)
            return result

        return execute("import", actor, apply)

    @router.post("/history/{item}/restore")
    def restore(item: str, auth: Confirm, user: Admin, db: DbSession):
        actor = identify(user, auth.password, db)
        def restore_point():
            entry = service.item(item)
            return service.restore(service.valid_item(entry), actor, expected_id=item,
                                   confirmation=entry["sha"], historical=True,
                                   acknowledge_missing=auth.acknowledge_missing)
        return execute("history_restore", actor, restore_point)

    return router
