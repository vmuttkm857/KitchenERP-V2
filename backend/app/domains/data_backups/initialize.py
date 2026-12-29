"""Initialize the owner-only shared backup state on an explicitly configured Ubuntu host."""

import os
from app.core.config import settings
from .archive import media_info, require
from .core import REVISION, db_contract
from .evidence import revision, verify_image_references
from .platform import UbuntuPlatform
from .runtime import process_lock
from .service import durable_json


def main():
    platform = UbuntuPlatform(settings)
    root = platform.state_root
    with process_lock(root / "service.lock"):
        if any((root / name).exists() for name in ("state.json", "config.json", "history", "generations", "inbox")):
            raise RuntimeError("The Ubuntu backup root is already initialized or needs recovery")
        platform.verify_cluster()
        with platform.database.connection() as db:
            require(db_contract(db, platform.database)["locale"][0] == "c",
                    "Ubuntu requires a verified libc database locale")
            require(revision(db) == [(REVISION,)], "Ubuntu schema revision mismatch")
            verify_image_references(db, media_info(platform.base_media))
            require(db.execute("SELECT 1 FROM public.users WHERE is_active AND role='admin' LIMIT 1").fetchone(),
                    "A current administrative account is required")
        for name in ("history", "inbox", "generations"):
            (root / name).mkdir(mode=0o700)
        durable_json(root / "config.json", {"label": os.environ.get("KITCHENERP_BACKUP_LABEL", "Ubuntu")})
        durable_json(root / "state.json", {
            "database": platform.database.name, "media": "base", "pending": None, "protected": None,
            "jwt_secret": settings.jwt_secret.get_secret_value(),
        })
        print("BACKUP_STATE_INITIALIZED=YES")


if __name__ == "__main__":
    try:
        main()
    except Exception as error:
        print(f"BACKUP_INITIALIZATION_FAILED={type(error).__name__}")
        raise SystemExit(1) from None
