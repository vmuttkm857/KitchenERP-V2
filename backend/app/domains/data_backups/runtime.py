"""Attach the same backup API to each platform and guard the single active process."""

from contextlib import asynccontextmanager, contextmanager
import os

from .archive import direct, require
from .routes import GateMiddleware, backup_router
from .service import WebTransfer


class TransferHandle:
    service = None

    def __getattr__(self, name):
        if self.service is None:
            raise RuntimeError("Backup service startup did not finish")
        return getattr(self.service, name)


@contextmanager
def process_lock(path):
    require(direct(path.parent) and path.parent.is_dir() and not path.is_symlink()
            and (not path.exists() or direct(path) and path.is_file()),
            "Invalid backup service lock path")
    with path.open("a+b") as lock:
        if os.name == "nt":
            import msvcrt
            lock.seek(0)
            msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield


def attach_backup_routes(app, platform, settings, engine):
    handle = TransferHandle()
    previous_lifespan = app.router.lifespan_context

    @asynccontextmanager
    async def lifespan(application):
        with process_lock(platform.state_root / "service.lock"):
            async with previous_lifespan(application) as previous_state:
                handle.service = WebTransfer(platform, settings, engine)
                try:
                    yield previous_state
                finally:
                    engine.dispose()
                    handle.service = None

    app.router.lifespan_context = lifespan
    app.include_router(backup_router(handle))
    app.add_middleware(GateMiddleware, service=handle)
