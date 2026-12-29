"""Same-origin Windows entry point. The shared ERP routes remain unchanged."""

from contextlib import asynccontextmanager
import hmac
import os
from pathlib import Path
import sys
import threading

from fastapi import Request
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
import uvicorn

SOURCE = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(SOURCE / "backend"))
from app.core.config import settings
from app.db.session import engine
from app.main import app

HOST = "127.0.0.1"
PORT = int(os.environ["KITCHENERP_NATIVE_PORT"])
ORIGIN = f"http://{HOST}:{PORT}"
RUN_ID = os.environ["KITCHENERP_NATIVE_RUN"]
STOP_FILE = Path(os.environ["KITCHENERP_NATIVE_STOP"])
DIST = SOURCE / "frontend" / "dist"

if settings.app_env != "windows_native" or settings.cors_origins != [ORIGIN]:
    raise SystemExit("Invalid Windows native runtime configuration.")


@asynccontextmanager
async def lifespan(_app):
    try:
        yield
    finally:
        engine.dispose()


app.router.lifespan_context = lifespan


@app.middleware("http")
async def protect_local_origin(request: Request, call_next):
    if request.headers.get("host") != f"{HOST}:{PORT}":
        return JSONResponse({"detail": "Invalid host"}, status_code=400)
    if request.method not in {"GET", "HEAD", "OPTIONS"}:
        if request.headers.get("origin") != ORIGIN or request.headers.get("sec-fetch-site") in {"cross-site", "same-site"}:
            return JSONResponse({"detail": "Invalid request origin"}, status_code=403)
    response = await call_next(request)
    response.headers["X-Content-Type-Options"] = "nosniff"
    if not request.url.path.startswith("/assets/"):
        response.headers["Cache-Control"] = "no-store"
    return response


@app.get("/_native/instance", include_in_schema=False)
def instance(request: Request):
    if not hmac.compare_digest(request.headers.get("x-instance", "").encode(), RUN_ID.encode()):
        return JSONResponse({"detail": "Not found"}, status_code=404)
    return {"instance": "windows-native"}


if (STOP_FILE.parent / "web-transfer").exists():
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from app.domains.data_backups.runtime import attach_backup_routes
    from backup_platform import WindowsPlatform

    attach_backup_routes(app, WindowsPlatform(STOP_FILE.parent), settings, engine)


app.mount("/assets", StaticFiles(directory=DIST / "assets"), name="native-assets")


@app.get("/{path:path}", include_in_schema=False)
def frontend(path: str):
    if path.split("/", 1)[0] in {"api", "assets", "_native"}:
        return JSONResponse({"detail": "Not found"}, status_code=404)
    return FileResponse(DIST / "index.html")


def main():
    server = uvicorn.Server(uvicorn.Config(
        app, host=HOST, port=PORT, loop="asyncio", http="h11",
        proxy_headers=False, timeout_graceful_shutdown=25, access_log=False,
    ))
    done = threading.Event()

    def watch_stop():
        while not done.wait(0.25):
            if STOP_FILE.is_file():
                server.should_exit = True
                return

    threading.Thread(target=watch_stop, daemon=True).start()
    try:
        server.run()
    finally:
        done.set()
    if not server.started:
        return 1
    STOP_FILE.with_suffix(".done").touch(exist_ok=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
