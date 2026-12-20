
"""Create and restore standalone KitchenERP backups using the bundled PostgreSQL tools."""

import argparse
import base64
from contextlib import closing, contextmanager
from datetime import UTC, datetime
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import uuid
import zipfile

sys.path.insert(0, str(Path(__file__).resolve().parent))
from alembic.config import Config
from alembic.script import ScriptDirectory
from psycopg import sql

from portable_archive import (
    DUMP, FORMAT, MEDIA, ArchiveError, direct, file_info, media_info, require, require_space,
    scratch, sidecar, verify_archive, verify_checksum, walk_files, write_archive, write_checksum,
)
from portable_common import (
    APP, BACKEND, CLUSTER, CONFIG, DATA, DB, FRONTEND, IDENTITY, LOOPBACK, OWNER, PYTHON,
    ROOT, RUN_STATUS, PortableError, base_env, check_loopback, check_port_available, pg_tool, ports,
    read_json, require_package, restrict_to_current_windows_user, write_json,
)
from portable_db import (
    clean_shutdown, connect, prepare_database, prepare_identity, ready_connection,
    start_postgres, stop_postgres,
)
from portable_launcher import instance_lock

MEDIA_ROOT = DATA / "media"
PENDING = DATA / "restore-pending.json"
VERSION = CONFIG / "phase4-version.json"
BACKUPS = ROOT / "backups"


def private_directory(path):
    """Ensure durable files inherit access confined to the current account and SYSTEM."""
    require(direct(path) and path.is_dir() and path.resolve() == path, "Use a direct local folder")
    ps = r"""
$ErrorActionPreference = 'Stop'
$acl = Get-Acl -LiteralPath $env:KITCHENERP_CHECK_FOLDER
$owner = [System.Security.Principal.WindowsIdentity]::GetCurrent().User.Value
$rules = @($acl.GetAccessRules($true,$true,[System.Security.Principal.SecurityIdentifier]))
$allowed = @($owner,'S-1-5-18')
if ($rules.Count -lt 1 -or @($rules | Where-Object {
    $_.IdentityReference.Value -notin $allowed -or $_.AccessControlType -ne 'Allow'
}).Count) { exit 9 }
$mine = @($rules | Where-Object {
    $_.IdentityReference.Value -eq $owner -and
    ($_.InheritanceFlags -band [System.Security.AccessControl.InheritanceFlags]'ContainerInherit, ObjectInherit') -eq 3 -and
    ($_.FileSystemRights -band [System.Security.AccessControl.FileSystemRights]::FullControl) -eq 2032127
})
if (-not $mine.Count) { exit 9 }
"""
    powershell = Path(os.environ["SystemRoot"]) / "System32/WindowsPowerShell/v1.0/powershell.exe"
    env = base_env()
    env["KITCHENERP_CHECK_FOLDER"] = str(path)
    encoded = base64.b64encode(ps.encode("utf-16-le")).decode("ascii")
    completed = subprocess.run([powershell, "-NoProfile", "-NonInteractive", "-EncodedCommand", encoded],
                               env=env, stdin=subprocess.DEVNULL, capture_output=True, timeout=20)
    require(completed.returncode == 0, "Use an NTFS directory where only your Windows account and SYSTEM have access")


def prepare_private_directory(path):
    path.mkdir(exist_ok=True)
    require(direct(path) and path.is_dir(), "備份或還原資料夾指向其他位置。請保留原本檔案。")
    if not any(path.iterdir()):
        restrict_to_current_windows_user(path)
    private_directory(path)


def application_metadata():
    install = read_json(VERSION)
    conf = Config(str(BACKEND / "alembic.ini"))
    conf.set_main_option("script_location", str(BACKEND / "migrations").replace("%", "%%"))
    revision = ScriptDirectory.from_config(conf).get_current_head()
    require(bool(revision), "No bundled Alembic head")
    digest = hashlib.sha256()
    for tree in (BACKEND / "app", BACKEND / "migrations", FRONTEND):
        for path in sorted(walk_files(tree)):
            if path.suffix == ".pyc" or "__pycache__" in path.parts:
                continue
            digest.update(path.relative_to(APP).as_posix().encode("utf-8") + b"\0")
            digest.update(bytes.fromhex(file_info(path)["sha256"]))
    return {
        "application_version": install["application_version"], "source_commit": install["source_commit"],
        "alembic_revision": revision, "application_tree_sha256": digest.hexdigest(),
        "postgres_major": install["postgres_major"],
    }


def ensure_stopped(initialized):
    require(not RUN_STATUS.exists() and not (CLUSTER / "postmaster.pid").exists(),
            "Stop KitchenERP with the Stop command and wait for confirmed shutdown")
    if initialized:
        require(IDENTITY.is_file() and (CLUSTER / "PG_VERSION").is_file() and clean_shutdown(),
                "An initialized and cleanly stopped PostgreSQL cluster is required")
    else:
        require(not CLUSTER.exists() and not IDENTITY.exists() and not any(MEDIA_ROOT.iterdir()),
                "Restore target is not empty; no data was overwritten")


@contextmanager
def database_only(*, fresh=False):
    with instance_lock() as acquired:
        require(acquired, "The Portable instance is in use")
        require(PENDING.exists() == fresh, "Portable restore status is incomplete")
        ensure_stopped(initialized=not fresh)
        pg_port, _ = ports()
        check_port_available(pg_port)
        identity = prepare_identity()
        process = start_postgres(pg_port)
        try:
            with ready_connection(process, identity, lambda: None) as maintenance:
                if fresh:
                    prepare_database(maintenance, identity, pg_port)
                with closing(connect(identity, pg_port)) as connection:
                    require(connection.execute("SELECT current_database(), current_user").fetchone() == (DB, OWNER),
                            "Unexpected PostgreSQL application database")
                    yield connection, identity, pg_port
        finally:
            stop_postgres(process)


def pg_client(tool, options, *, identity=None, port=None):
    env = base_env()
    args = [pg_tool(tool), *options]
    if identity is not None:
        env["PGPASSWORD"] = identity["owner_password"]
        args[1:1] = ["--host", LOOPBACK, "--port", str(port), "--username", OWNER, "--no-password", "--dbname", DB]
    completed = subprocess.run(args, cwd=ROOT, env=env, stdin=subprocess.DEVNULL,
                               stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, check=False)
    if completed.returncode:
        # Tool diagnostics may contain SQL values. Report the stage and return code only.
        raise ArchiveError(f"{tool} failed (exit {completed.returncode}). Earlier backups and the source were retained.")


def revision(connection):
    return connection.execute("SELECT version_num FROM public.alembic_version").fetchall()


def database_evidence(connection):
    """Hashes of ordered table contents and of referential constraints."""
    connection.execute("SET LOCAL TIME ZONE 'UTC'")
    connection.execute("SET LOCAL DateStyle TO 'ISO, YMD'")
    names = connection.execute("""
        SELECT tablename FROM pg_catalog.pg_tables WHERE schemaname = 'public'
        ORDER BY tablename COLLATE "C"
    """).fetchall()
    tables = {}
    for (table,) in names:
        statement = sql.SQL("""
            COPY (SELECT to_jsonb(t)::text FROM {} AS t ORDER BY (to_jsonb(t)::text) COLLATE "C") TO STDOUT
        """).format(sql.Identifier("public", table))
        digest = hashlib.sha256()
        rows = 0
        with connection.cursor().copy(statement) as stream:
            for block in stream:
                data = bytes(block)
                digest.update(data)
                rows += data.count(b"\n")
        tables[table] = {"rows": rows, "sha256": digest.hexdigest()}
    relations = connection.execute("""
        SELECT c.relname, x.conname, pg_get_constraintdef(x.oid)
        FROM pg_constraint x JOIN pg_class c ON c.oid=x.conrelid
          JOIN pg_namespace n ON n.oid=c.relnamespace
        WHERE n.nspname = 'public' AND x.contype = 'f'
        ORDER BY c.relname COLLATE "C", x.conname COLLATE "C"
    """).fetchall()
    return {
        "tables": tables, "foreign_key_count": len(relations),
        "foreign_keys_sha256": hashlib.sha256(json.dumps(relations).encode()).hexdigest(),
    }


def verify_image_references(connection, files):
    for name, size in connection.execute("""
        SELECT image_filename, image_size_bytes
        FROM public.dish_production_profiles WHERE image_filename IS NOT NULL
    """).fetchall():
        require(name == Path(name).name and MEDIA + "dish-images/" + name in files,
                "A dish image referenced by PostgreSQL is missing")
        require(files[MEDIA + "dish-images/" + name]["size"] == size,
                "An image's stored size differs from its PostgreSQL reference")


def verify_archive_catalog(dump, expected):
    require(direct(dump) and dump.is_file(), "Missing PostgreSQL dump")
    pg_client("pg_restore", ["--list", dump])
    pg_client("pg_restore", ["--no-owner", "--no-privileges", "--file", "-", dump])
    require(file_info(dump) == expected, "PostgreSQL dump changed during verification")


def publish_directory(temporary, parent, name):
    final = parent / name
    require(direct(temporary) and temporary.resolve().is_relative_to(parent.resolve())
            and final.parent == parent and not final.exists(), "Backup destination is unavailable")
    temporary.rename(final)
    return final


def backup(copy_to=None):
    prepare_private_directory(BACKUPS)
    check_loopback()
    metadata = application_metadata()
    pg_port, api_port = ports()
    now = datetime.now(UTC)
    name = "KitchenERP-" + now.strftime("%Y%m%dT%H%M%SZ") + "-" + uuid.uuid4().hex[:8]
    print("STEP=stopped_database_backup", flush=True)
    with scratch(BACKUPS) as work:
        dump = work / DUMP
        delivery = work / "delivery"
        delivery.mkdir()
        archive = delivery / (name + ".zip")
        with database_only() as (connection, identity, port):
            connection.execute("BEGIN ISOLATION LEVEL REPEATABLE READ READ ONLY")
            require(revision(connection) == [(metadata["alembic_revision"],)], "Database Alembic revision differs from app head")
            server = connection.execute("SHOW server_version").fetchone()[0]
            db_size = connection.execute("SELECT pg_database_size(current_database())").fetchone()[0]
            files = media_info(MEDIA_ROOT)
            require_space(BACKUPS, 2 * (db_size + sum(entry["size"] for entry in files.values())))
            verify_image_references(connection, files)
            snapshot = connection.execute("SELECT pg_export_snapshot()").fetchone()[0]
            print("STEP=pg_dump_with_exported_snapshot", flush=True)
            pg_client("pg_dump", ["--format=custom", "--no-owner", "--no-privileges", "--no-tablespaces",
                                  "--snapshot", snapshot, "--file", dump], identity=identity, port=port)
            evidence = database_evidence(connection)
            connection.execute("ROLLBACK")
            files[DUMP] = file_info(dump)
            require(media_info(MEDIA_ROOT) == {key: value for key, value in files.items() if key.startswith(MEDIA)},
                    "Attachments changed during database backup")
            manifest = {
                "format": FORMAT, "backup_id": name, "created_at_utc": now.isoformat(),
                "application": metadata, "postgres_version": server,
                "portable_settings": {"postgres_port": pg_port, "backend_port": api_port},
                "database_bytes": db_size, "database_evidence": evidence, "files": files,
            }
            write_archive(archive, dump, MEDIA_ROOT, manifest)
        print("STEP=archive_catalog_and_full_read", flush=True)
        verify_archive_catalog(dump, files[DUMP])
        require(verify_archive(archive, checksum=False) == manifest, "Backup manifest changed")
        checksum = write_checksum(archive)
        final = publish_directory(delivery, BACKUPS, name) / archive.name
    append_audit({"event": "backup_verified", "archive": str(final), "sha256": checksum,
                  "alembic_revision": metadata["alembic_revision"], "time": now.isoformat()})
    print(f"BACKUP=PASS {final}", flush=True)
    print(f"SHA256={checksum}", flush=True)
    if copy_to is not None:
        copy_archive(final, copy_to)
    return final


def append_audit(entry):
    from portable_common import LOGS
    record = LOGS / "backup-restore.jsonl"
    require(not record.exists() or direct(record), "Backup log path is redirected")
    with record.open("a", encoding="utf-8") as handle:
        print(json.dumps(entry, ensure_ascii=False), file=handle)


def copy_archive(archive, destination):
    private_directory(destination)
    expected = verify_checksum(archive)
    verify_archive(archive, checksum=False)
    require_space(destination, archive.stat().st_size)
    require(not (destination / archive.stem).exists(), "External target exists; no overwrite")
    with scratch(destination) as work:
        delivery = work / "delivery"
        delivery.mkdir()
        copied = delivery / archive.name
        shutil.copy2(archive, copied)
        shutil.copy2(sidecar(archive), sidecar(copied))
        require(verify_checksum(copied) == expected, "Copied backup checksum differs")
        final = publish_directory(delivery, destination, archive.stem) / copied.name
    print(f"BACKUP_COPY=PASS {final}", flush=True)


def choose_ports():
    # Hold both ephemeral binds until selected. Each launcher checks availability again.
    import socket
    source = ports()
    with socket.socket() as database, socket.socket() as browser:
        for sock in (database, browser):
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
            sock.bind((LOOPBACK, 0))
        result = database.getsockname()[1], browser.getsockname()[1]
    require(not set(result) & {5432, *source}, "Could not reserve distinct restore ports")
    return result


def restore(archive):
    manifest = verify_archive(archive)
    require(manifest.get("application") == application_metadata(),
            "Backup belongs to a different application or migration version")
    require(type(manifest.get("database_bytes")) is int and manifest["database_bytes"] > 0,
            "Database size metadata is invalid")
    check_loopback()
    parent = ROOT / "restores"
    prepare_private_directory(parent)
    pg_port, api_port = choose_ports()
    clone_bytes = sum(path.stat().st_size for directory in (APP, ROOT / "runtime", CONFIG)
                      for path in walk_files(directory))
    require_space(parent, clone_bytes + manifest["database_bytes"] * 2 + archive.stat().st_size * 2)
    target = parent / ("KitchenERP-Restored-" + datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ") + "-" + uuid.uuid4().hex[:8])
    target.mkdir()
    print("STEP=prepare_independent_restore", flush=True)
    try:
        (target / "data").mkdir()
        write_json(target / "data" / PENDING.name, {
            "archive_sha256": verify_checksum(archive),
            "backup_id": manifest["backup_id"],
        })
        for directory in ("app", "config", "runtime"):
            shutil.copytree(ROOT / directory, target / directory, ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
        for path in ROOT.glob("*.cmd"):
            require(direct(path), "Redirected launch command")
            shutil.copy2(path, target / path.name)
        for filename in ("README.md", "PHASE4-BACKUP.md", "ACCEPTANCE-REPORT.md"):
            if not (ROOT / filename).exists():
                continue
            shutil.copy2(ROOT / filename, target / filename)
        (target / "logs").mkdir()
        (target / "backups").mkdir()
        write_json(target / "config" / "portable.json", {"postgres_port": pg_port, "backend_port": api_port})
        result = subprocess.run([target / "runtime/python/python.exe", "-I", "-B", "-X", "utf8", "-u",
                                 target / "app/portable_backup.py", "_apply", archive], cwd=target, check=False)
        require(result.returncode == 0, "Restore was not verified. The incomplete copy has a startup block")
    except BaseException:
        print(f"INCOMPLETE_RESTORE_RETAINED={target}", flush=True)
        raise
    print(f"RESTORE=PASS {target}", flush=True)
    print(f"RESTORE_PORTS={pg_port},{api_port}", flush=True)
    return target


def apply_restore(archive):
    require(PENDING.is_file() and ROOT.name.startswith("KitchenERP-Restored-"),
            "Internal restore requires a new staged copy")
    private_directory(ROOT)
    require(read_json(PENDING)["archive_sha256"] == verify_checksum(archive), "Archive identity changed")
    with scratch(DATA) as work:
        manifest = verify_archive(archive, work, checksum=False)
        require(manifest.get("application") == application_metadata(), "Incompatible version or Alembic revision")
        verify_archive_catalog(work / DUMP, manifest["files"][DUMP])
        with database_only(fresh=True) as (connection, identity, port):
            require(not connection.execute("SELECT 1 FROM pg_tables WHERE schemaname='public'").fetchall(),
                    "Restore requires a database with no business tables")
            print("STEP=pg_restore_transaction", flush=True)
            pg_client("pg_restore", ["--single-transaction", "--exit-on-error", "--no-owner",
                                     "--no-privileges", "--no-tablespaces", work / DUMP],
                      identity=identity, port=port)
            connection.execute("BEGIN ISOLATION LEVEL REPEATABLE READ READ ONLY")
            require(revision(connection) == [(manifest["application"]["alembic_revision"],)],
                    "Restored Alembic revision differs")
            require(database_evidence(connection) == manifest["database_evidence"],
                    "Restored table content or foreign keys differ from the backup")
            if (work / "media").exists():
                shutil.copytree(work / "media", MEDIA_ROOT, dirs_exist_ok=True, copy_function=copy_media)
            require(media_info(MEDIA_ROOT) == {k: v for k, v in manifest["files"].items() if k.startswith(MEDIA)},
                    "Restored attachments differ from the backup")
            verify_image_references(connection, manifest["files"])
            connection.execute("ROLLBACK")
    receipt = {
        "event": "restore_verified", "backup_id": manifest["backup_id"], "source_archive_sha256": verify_checksum(archive),
        "alembic_revision": manifest["application"]["alembic_revision"],
        "database_evidence": manifest["database_evidence"],
        "media_count": sum(key.startswith(MEDIA) for key in manifest["files"]),
        "time": datetime.now(UTC).isoformat(), "checkpoint": "shut down",
    }
    write_json(ROOT / "restore-verification.json", receipt)
    append_audit(receipt)
    PENDING.unlink()
    print("RESTORE_HASHES=PASS database contents, foreign keys and attachments", flush=True)


def copy_media(src, dst):
    # Exclusive creation prevents replacement even inside the new restore target.
    with open(src, "rb") as incoming, open(dst, "xb") as outgoing:
        shutil.copyfileobj(incoming, outgoing)
        outgoing.flush()
        os.fsync(outgoing.fileno())
    return dst


def enter_path(prompt):
    value = input(prompt).strip().strip('"')
    require(bool(value), "A backup ZIP path is required")
    return Path(value).expanduser().resolve()


def main():
    parser = argparse.ArgumentParser(description="KitchenERP Portable backup and isolated restore")
    modes = parser.add_subparsers(dest="mode", required=True)
    modes.add_parser("backup").add_argument("--copy-to", type=Path)
    for mode in ("verify", "restore", "_apply"):
        modes.add_parser(mode).add_argument("archive", nargs="?", type=Path)
    copy = modes.add_parser("copy")
    copy.add_argument("archive", type=Path)
    copy.add_argument("destination", type=Path)
    args = parser.parse_args()
    require_package(starting=True)
    if args.mode == "backup":
        backup(args.copy_to.resolve() if args.copy_to else None)
    elif args.mode == "copy":
        copy_archive(args.archive.resolve(), args.destination.resolve())
    else:
        archive = args.archive.resolve() if args.archive is not None else enter_path("請輸入備份 ZIP 的路徑：")
        if args.mode == "verify":
            manifest = verify_archive(archive)
            print(f"BACKUP_VERIFY=PASS {manifest['backup_id']}")
        elif args.mode == "restore":
            restore(archive)
        else:
            apply_restore(archive)


if __name__ == "__main__":
    try:
        main()
    except (ArchiveError, PortableError) as error:
        print(f"PHASE4_ERROR={error}", file=sys.stderr)
        sys.exit(1)
    except (EOFError, KeyboardInterrupt):
        print("PHASE4_ERROR=cancelled; keep any incomplete restore for inspection", file=sys.stderr)
        sys.exit(1)
    except (OSError, ValueError, KeyError, zipfile.BadZipFile, subprocess.SubprocessError) as error:
        print(f"PHASE4_ERROR={type(error).__name__} winerror={getattr(error, 'winerror', None)}", file=sys.stderr)
        sys.exit(1)
    except Exception as error:
        print(f"PHASE4_ERROR={type(error).__name__}", file=sys.stderr)
        sys.exit(1)
