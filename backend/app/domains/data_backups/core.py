"""Logical archive operations. Callers own quiescing and target isolation."""

from dataclasses import dataclass, field
from datetime import datetime, UTC
import os
from pathlib import Path
import re
import subprocess
from uuid import uuid4

import psycopg

from .archive import (
    DUMP, FORMAT, MEDIA, ArchiveError, direct, file_info, media_info, require, require_space,
    scratch, verify_archive, write_archive,
)
from .evidence import database_evidence, revision, verify_image_references

from .locale import locale_profile, verify_locale_catalog

MEDIA_PATTERN = re.compile(r"media/dish-images/[0-9a-f-]{36}\.(jpg|png|webp)")
REVISION = "20261118_0030"


@dataclass(frozen=True)
class Database:
    port: int
    name: str
    role: str
    password: str = field(repr=False)
    pg_bin: Path

    def connection(self):
        require(1 <= self.port <= 65535 and bool(self.password),
                "A verified PostgreSQL port and role password are required")
        return psycopg.connect(host="127.0.0.1", hostaddr="127.0.0.1", port=self.port,
                               dbname=self.name, user=self.role, password=self.password,
                               connect_timeout=3, autocommit=True, sslmode="disable")

    def run(self, tool, *args, connected=False):
        env = {key: value for key, value in os.environ.items() if not key.upper().startswith("PG")}
        options = []
        if connected:
            options = ["--host=127.0.0.1", f"--port={self.port}", f"--username={self.role}",
                       f"--dbname={self.name}", "--no-password"]
            env["PGPASSWORD"] = self.password
            env["PGCONNECT_TIMEOUT"] = "5"
        name = tool + (".exe" if os.name == "nt" else "")
        proc = subprocess.run([str(self.pg_bin / name), *options, *map(str, args)],
                              env=env, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                              stderr=subprocess.DEVNULL, timeout=300)
        if proc.returncode:
            raise ArchiveError(f"{tool} failed (exit {proc.returncode})")


def db_contract(connection, database):
    row = connection.execute("""
        SELECT current_setting('server_version_num')::int / 10000, current_database(), current_user,
               inet_server_port(), host(inet_server_addr()), current_setting('server_encoding'),
               (SELECT rolsuper OR rolcreatedb OR rolcreaterole OR rolreplication OR rolbypassrls
                FROM pg_roles WHERE rolname=current_user),
               datlocprovider, datcollate, datctype, datlocale, datcollversion
        FROM pg_database WHERE datname=current_database()
    """).fetchone()
    require(row is not None and row[:7] == (17, database.name, database.role, database.port,
                                            "127.0.0.1", "UTF8", False),
            "PostgreSQL identity, role or encoding is incompatible")
    extensions = connection.execute("SELECT extname, extversion FROM pg_extension ORDER BY extname COLLATE \"C\"").fetchall()
    return {"major": 17, "encoding": "UTF8", "locale": list(row[7:]), "extensions": [list(x) for x in extensions]}


def compatible(manifest, application, contract):
    require(manifest.get("alembic_revision") == REVISION and manifest.get("application") == application,
            "Application version or Alembic revision is incompatible")
    source = manifest.get("database_contract")
    require(isinstance(source, dict) and contract["major"] == source.get("major") == 17
            and contract["encoding"] == source.get("encoding") == "UTF8"
            and source.get("extensions") == contract["extensions"],
            "PostgreSQL 版本、編碼或擴充套件不相容。")
    locale_profile(source.get("locale"))
    locale_profile(contract["locale"])
    return source["locale"] != contract["locale"]


def backup(database, media_root, history, *, application, source, generation=None, allowed_missing=()):
    """Write an unsigned synthetic archive. The caller must hold the write barrier."""
    require(direct(history) and history.is_dir(), "Invalid private backup directory")
    backup_id = uuid4().hex
    final = history / (backup_id + ".zip")
    with scratch(history) as work:
        dump = work / DUMP
        archive = work / final.name
        with database.connection() as connection, connection.transaction():
            connection.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
            contract = db_contract(connection, database)
            locale_profile(contract["locale"])
            verify_locale_catalog(connection)
            require(revision(connection) == [(REVISION,)], "Backup requires the expected Alembic revision")
            files = media_info(media_root)
            require(all(MEDIA_PATTERN.fullmatch(name) for name in files), "Unknown attachment type or filename")
            missing = verify_image_references(connection, files, allowed_missing)
            size = connection.execute("SELECT pg_database_size(current_database())").fetchone()[0]
            require_space(history, 2 * (size + sum(item["size"] for item in files.values())))
            snapshot = connection.execute("SELECT pg_export_snapshot()").fetchone()[0]
            database.run("pg_dump", "--format=custom", "--no-owner", "--no-privileges", "--no-tablespaces",
                         "--exclude-table-data=public.refresh_sessions",
                         "--snapshot", snapshot, "--file", dump, connected=True)
            evidence = database_evidence(connection)
            files[DUMP] = file_info(dump)
            manifest = {
                "format": FORMAT, "backup_id": backup_id, "source": source,
                "created_at_utc": datetime.now(UTC).isoformat(), "application": application,
                "postgres_version": connection.execute("SHOW server_version").fetchone()[0],
                "alembic_revision": REVISION,
                "database_contract": contract, "database_evidence": evidence, "files": files,
            }
            if missing:
                manifest["missing_media"] = missing
            if generation is not None:
                manifest["generation"] = generation
            write_archive(archive, dump, media_root, manifest)
            require(media_info(media_root) == {name: item for name, item in files.items() if name.startswith(MEDIA)},
                    "Attachments changed while taking the backup")
        database.run("pg_restore", "--list", dump)
        database.run("pg_restore", "--no-owner", "--no-privileges", "--file", os.devnull, dump)
        require(verify_archive(archive) == manifest, "Cannot verify the finished ZIP")
        require(not final.exists(), "Backup ID collision")
        archive.rename(final)
    return final


def restore_synthetic(database, archive, staging, *, reference, application, expected_sha256, allow_incomplete_media=False):
    """Restore a complete ZIP into a fresh database using the receiver's schema."""
    from .custom_backup import inspect_custom, restore_custom
    require(re.fullmatch(r"kitchenerp_restore_[0-9a-f]{20}", database.name),
            "Synthetic restore requires a fresh dedicated restore database")
    require(direct(staging) and staging.is_dir() and not any(staging.iterdir()),
            "Restore requires an empty private staging directory")
    require(direct(archive) and archive.is_file() and file_info(archive)["sha256"] == expected_sha256,
            "ZIP differs from the locally generated test artifact")
    manifest = verify_archive(archive)
    omissions = manifest.get("missing_media", [])
    require(isinstance(omissions, list) and all(isinstance(name, str) for name in omissions)
            and (allow_incomplete_media or not omissions), "ZIP 備份缺少必要的圖片或附件。")
    require(all(name == DUMP or MEDIA_PATTERN.fullmatch(name) for name in manifest["files"]),
            "Unknown attachment type or filename")
    with database.connection() as connection:
        contract = db_contract(connection, database)
        locale_changed = compatible(manifest, application, contract)
        require(not connection.execute("SELECT 1 FROM pg_tables WHERE schemaname='public'").fetchall(),
                "Restore requires an empty schema")
    require(verify_archive(archive, staging) == manifest and file_info(archive)["sha256"] == expected_sha256,
            "Archive changed during staging")
    dump = staging / DUMP
    with scratch(staging) as work:
        inspected = inspect_custom(reference, dump, work)
        require(inspected.locale == locale_profile(manifest["database_contract"]["locale"]),
                "ZIP 清單與資料庫封存的來源排序規則不符。")
        restore_custom(database, dump, inspected, manifest["files"][DUMP]["sha256"],
                       locale_changed=locale_changed)
    media = staging / "media"
    media.mkdir(exist_ok=True)
    with database.connection() as connection, connection.transaction():
        require(revision(connection) == [(REVISION,)], "Restored revision differs")
        require(db_contract(connection, database) == contract, "Restored database settings differ")
        require(database_evidence(connection) == manifest["database_evidence"], "Restored data or constraints differ")
        require(not connection.execute("SELECT 1 FROM public.refresh_sessions LIMIT 1").fetchone(),
                "Login sessions were present in the restored database")
        require(media_info(media) == {k: v for k, v in manifest["files"].items() if k.startswith(MEDIA)},
                "Restored attachment checksums differ")
        require(verify_image_references(connection, manifest["files"], omissions) == omissions,
                "還原後的圖片缺漏與備份清單不符。")
    return manifest
