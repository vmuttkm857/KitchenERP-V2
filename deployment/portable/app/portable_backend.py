
"""Run the unmodified ERP routes under a same-origin Portable web server."""

from contextlib import asynccontextmanager
import hmac
from pathlib import Path
import sys
import threading

sys.path.insert(0, str(Path(__file__).resolve().parent))
from portable_common import BACKEND, FRONTEND, LOOPBACK, PortableError, origin, ports

sys.path.insert(0, str(BACKEND))

from fastapi import Request
from starlette.middleware.trustedhost import TrustedHostMiddleware
from starlette.responses import FileResponse, JSONResponse
from starlette.staticfiles import StaticFiles
import uvicorn

from app.core.config import settings
from app.db.session import engine
from app.main import app

COOKIE_MUTATIONS = {"/api/v1/auth/login", "/api/v1/auth/refresh", "/api/v1/auth/logout"}
API_PORT = ports()[1]
EXPECTED_ORIGIN = origin(API_PORT)

if settings.app_env != "portable" or settings.cors_origins != [EXPECTED_ORIGIN]:
    raise PortableError("Portable backend environment does not match the configured loopback origin.")


@asynccontextmanager
async def lifespan(_app):
    try:
        yield
    finally:
        engine.dispose()


app.router.lifespan_context = lifespan
app.add_middleware(TrustedHostMiddleware, allowed_hosts=[LOOPBACK])


@app.middleware("http")
async def protect_portable_origin(request: Request, call_next):
    if request.headers.get("host") != f"{LOOPBACK}:{API_PORT}":
        return JSONResponse({"detail": "Invalid Portable host"}, status_code=400)
    if request.method not in {"GET", "HEAD", "OPTIONS"}:
        if request.headers.get("origin") != EXPECTED_ORIGIN or request.headers.get("sec-fetch-site") in {
            "cross-site", "same-site"
        }:
            return JSONResponse({"detail": "Invalid Portable request origin"}, status_code=403)
    response = await call_next(request)
    response.headers["X-Content-Type-Options"] = "nosniff"
    if request.url.path in COOKIE_MUTATIONS or not request.url.path.startswith("/assets/"):
        response.headers.setdefault("Cache-Control", "no-store")
    return response


# The launcher checks this nonce before it opens a browser or accepts a readiness response.
@app.get("/_portable/instance", include_in_schema=False)
def instance(request: Request):
    if not hmac.compare_digest(request.headers.get("x-portable-nonce", "").encode("utf-8"), nonce):
        return JSONResponse({"detail": "Not found"}, status_code=404)
    return {"instance": "portable"}


app.mount("/assets", StaticFiles(directory=FRONTEND / "assets"), name="portable-assets")


@app.get("/{path:path}", include_in_schema=False)
def frontend(path: str):
    if path.split("/", 1)[0] in {"api", "assets", "_portable"}:
        return JSONResponse({"detail": "Not found"}, status_code=404)
    return FileResponse(FRONTEND / "index.html")


if __name__ == "__main__":
    # The parent writes the nonce over private stdin. A later byte or EOF asks Uvicorn to drain.
    nonce = sys.stdin.buffer.readline(128).strip()
    if len(nonce) != 64:
        raise SystemExit("Start the backend using the Portable launcher.")
    server = uvicorn.Server(uvicorn.Config(
        app, host=LOOPBACK, port=API_PORT, loop="asyncio", http="h11",
        proxy_headers=False, timeout_graceful_shutdown=25, access_log=False,
    ))

    def wait_for_launcher():
        sys.stdin.buffer.read(1)
        server.should_exit = True

    threading.Thread(target=wait_for_launcher, daemon=True).start()
    server.run()
