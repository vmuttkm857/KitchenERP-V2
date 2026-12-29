"""Synthetic pg_dump -Fc acceptance in the existing Windows preview cluster."""

from dataclasses import replace
import hashlib
import json
from pathlib import Path
import re
import secrets
import sys

from psycopg import sql

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parents[1] / "backend"))
from app.domains.data_backups.core import Database
from manage import OWNER, Instance
from native_acceptance import API, WEB_PORT
from web_backup_acceptance import command, login, upload

PREFIX = "/data-backups"


def fixture(instance):
    instance.load()
    state = json.loads((instance.root / "web-transfer/state.json").read_text("utf-8"))
    active = state["database"]
    assert re.fullmatch(r"kitchenerp_windows|kitchenerp_restore_[a-f0-9]{20}", active)
    folder = instance.root / ("custom-acceptance-" + secrets.token_hex(5))
    folder.mkdir()
    target = "kitchenerp_fixture_" + secrets.token_hex(10)
    instance.pg_start()
    try:
        instance.verify_cluster()
        with instance.connect() as admin:
            admin.execute(sql.SQL("CREATE DATABASE {} WITH TEMPLATE {} OWNER {}").format(
                sql.Identifier(target), sql.Identifier(active), sql.Identifier(OWNER)))
        db = Database(instance.data["pg_port"], target, OWNER, instance.data["owner_password"],
                      Path(instance.data["pg_bin"]))
        marker = "BACKUP合成-" + secrets.token_hex(5)
        with db.connection() as connection:
            identity = connection.execute("SELECT id FROM public.dish_categories ORDER BY id LIMIT 1").fetchone()[0]
            connection.execute("UPDATE public.dish_categories SET name=%s WHERE id=%s", (marker, identity))
            dish = connection.execute(
                "SELECT dish_id FROM public.dish_production_profiles WHERE image_filename IS NOT NULL LIMIT 1").fetchone()[0]
            if "--reordered-schema" in sys.argv:
                # Reorder a nullable column and another non-unique index in this clone only.
                connection.execute("ALTER TABLE public.dish_production_profiles ADD COLUMN notes_order_probe text")
                connection.execute("UPDATE public.dish_production_profiles SET notes_order_probe=notes")
                connection.execute("ALTER TABLE public.dish_production_profiles DROP COLUMN notes")
                connection.execute("ALTER TABLE public.dish_production_profiles RENAME COLUMN notes_order_probe TO notes")
                connection.execute("DROP INDEX public.ix_dish_production_profiles_dish_id")
                connection.execute("CREATE INDEX ix_dish_production_profiles_dish_id ON public.dish_production_profiles (dish_id DESC)")
        good = folder / "kitchenerp_synthetic_2026-12-29_1830.backup"
        missing = folder / "kitchenerp_synthetic_missing.backup"
        incompatible = folder / "kitchenerp_synthetic_wrong_revision.backup"
        db.run("pg_dump", "-Fc", "-f", good, connected=True)
        with db.connection() as connection:
            connection.execute("UPDATE public.dish_production_profiles SET image_filename=%s WHERE dish_id=%s",
                               ("9b49ef30-e6fb-42c6-8d24-8a1a452bf780.png", dish))
        db.run("pg_dump", "-Fc", "-f", missing, connected=True)
        with db.connection() as connection:
            connection.execute("UPDATE public.alembic_version SET version_num='incompatible'")
        db.run("pg_dump", "-Fc", "-f", incompatible, connected=True)
        return good, missing, incompatible, identity, dish, marker
    finally:
        with instance.connect() as admin:
            admin.execute(sql.SQL("DROP DATABASE IF EXISTS {}").format(sql.Identifier(target)))
        instance.pg_stop()


def main(root):
    instance = Instance(root)
    account = json.loads((root / "preview-login.json").read_text("utf-8"))
    confirm = {"password": account["password"]}
    if json.loads((root / "web-transfer/state.json").read_text("utf-8")).get("missing_media"):
        runtime = API(WEB_PORT)
        login(runtime, account)
        safe = next(entry for entry in runtime.call(PREFIX + "/status")["history"]
                    if entry["kind"] == "pre_import" and not entry["missing_media"])
        runtime.call(PREFIX + f"/history/{safe['id']}/restore", "POST", confirm)
    command(instance, "stop")
    good, missing, incompatible, identity, dish, marker = fixture(instance)
    command(instance, "start", "--no-browser")
    api = API(instance.data["web_port"])
    login(api, account)
    target = f"/categories/dish/{identity}"
    image = f"/api/v1/dishes/{dish}/production-profile/image"
    before = api.call(target)["name"]
    original_image = hashlib.sha256(api.fetch(image)).hexdigest()
    status, data = upload(api, incompatible.read_bytes())
    assert status in {400, 409}, (status, data)
    status, data = upload(api, b"PGDMP" + b"\0" * 200)
    assert status == 400, (status, data)
    status, data = upload(api, b"SELECT 1;")
    assert status == 400, (status, data)
    status, preview = upload(api, good.read_bytes())
    assert status == 201, (status, preview)
    assert preview["format"] == "backup" and preview["revision"] and preview["postgres_version"].startswith("17.")
    assert preview["created"] and preview["size"] == good.stat().st_size and preview["missing_media"] == 0
    result = api.call(PREFIX + f"/uploads/{preview['id']}/import", "POST", confirm)
    assert result["restart_login"] and result["missing_media"] == 0 and api.code("/auth/me", "GET") == 401
    login(api, account)
    assert api.call(target)["name"] == marker
    assert hashlib.sha256(api.fetch(image)).hexdigest() == original_image
    pre = next(entry for entry in api.call(PREFIX + "/status")["history"] if entry["kind"] == "pre_import")
    safety = api.fetch(f"/api/v1{PREFIX}/history/{pre['id']}/download")
    assert safety.startswith(b"PK")
    print("CUSTOM_BACKUP_METADATA_CHINESE_DATA_MEDIA_AND_PRE_IMPORT_ZIP=PASS", flush=True)

    status, preview = upload(api, missing.read_bytes())
    assert status == 201 and preview["missing_media"] == 1, (status, preview)
    route = PREFIX + f"/uploads/{preview['id']}/import"
    assert api.code(route, "POST", confirm) == 400
    assert api.call(target)["name"] == marker
    result = api.call(route, "POST", confirm | {"acknowledge_missing": True})
    assert result["missing_media"] == 1
    login(api, account)
    assert api.call(PREFIX + "/status")["missing_media"] == 1
    assert api.send(image, "GET")[0] in {404, 422}
    state = json.loads((root / "web-transfer/state.json").read_text("utf-8"))
    preserved_path = root / "web-transfer" / "generations" / state["media"] / "media" / "dish-images"
    assert original_image in {hashlib.sha256(p.read_bytes()).hexdigest() for p in preserved_path.iterdir() if p.is_file()}
    assert api.code(PREFIX + "/export", "POST", confirm) == 400
    api.call(PREFIX + f"/history/{pre['id']}/restore", "POST", confirm)
    login(api, account)
    assert api.call(PREFIX + "/status")["missing_media"] == 0
    assert api.call(target)["name"] == before
    assert hashlib.sha256(api.fetch(image)).hexdigest() == original_image
    print("MISSING_IMAGE_ACKNOWLEDGMENT_RETAINS_FILES_AND_HISTORY_RECOVERS_ORIGINAL=PASS", flush=True)
    print("MALFORMED_SQL_AND_INCOMPATIBLE_CUSTOM_ARCHIVE_REJECTED=PASS", flush=True)
    state = root / "latest-custom-fixture.txt"
    state.write_text(str(good), encoding="utf-8")


if __name__ == "__main__":
    main(Path(sys.argv[1]).absolute())
