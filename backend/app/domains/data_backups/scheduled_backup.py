"""Publish the existing Ubuntu scheduled archive format from the active database."""

import argparse
from dataclasses import replace
from datetime import datetime
import os
from pathlib import Path
import re
import subprocess
import sys
from tempfile import NamedTemporaryFile
from zoneinfo import ZoneInfo

from sqlalchemy.engine import make_url

from app.core.config import settings

from .archive import direct, file_info, require
from .core import Database, REVISION, db_contract
from .evidence import revision
from .platform import IDENTIFIER, TEMP_DATABASE
from .service import IDENTIFIER as GENERATION_ID, read
from .switch_lock import restore_switch_lock


def active_database(base, root):
    state = read(root / "state.json")
    require(isinstance(state, dict) and "pending" in state and state["pending"] is None,
            "Restore recovery is required")
    name, media = state["database"], state["media"]
    require(isinstance(name, str) and isinstance(media, str)
            and ((name == base.name and media == "base")
                 or (TEMP_DATABASE.fullmatch(name) and GENERATION_ID.fullmatch(media))),
            "Invalid database and attachment pointer")
    return replace(base, name=name)


def verify_database(database, cluster):
    with database.connection() as connection:
        db_contract(connection, database)
        identity = connection.execute("""
            SELECT system_identifier::text, pg_get_userbyid(datdba)
            FROM pg_control_system(), pg_database WHERE datname=current_database()
        """).fetchone()
        require(identity == (cluster, database.role), "Unexpected PostgreSQL cluster or database owner")
        require(revision(connection) == [(REVISION,)], "Unexpected Alembic revision")
        structure = connection.execute("""
            SELECT count(*) FROM pg_class JOIN pg_namespace ON pg_namespace.oid = relnamespace
            WHERE nspname = 'public' AND relkind = 'r' AND relname IN (
                'users', 'menus', 'dishes', 'dish_production_profiles',
                'ordering_adjustment_sheets', 'ordering_adjustment_reuse_reviews'
            )
        """).fetchone()
        require(structure == (6,), "Required database tables are missing")


def publish(database, cluster, final):
    verify_database(database, cluster)
    with NamedTemporaryFile(prefix=".kitchenerp-prod.", suffix=".partial",
                            dir=final.parent, delete=False) as work:
        partial = Path(work.name)
    try:
        database.run("pg_dump", "-Fc", "--file", partial, connected=True)
        toc = subprocess.check_output([str(database.pg_bin / "pg_restore"), "--list", str(partial)],
                                      stdin=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=60)
        name = re.search(rb"(?m)^;[ \t]+dbname:[ \t]+([a-z_0-9]+)[ \t\r]*$", toc)
        require(name is not None and name[1] == database.name.encode("ascii"),
                "Unexpected archive database")
        database.run("pg_restore", "--file=/dev/null", partial)
        checksum = file_info(partial)["sha256"]
        with partial.open("rb") as handle:
            os.fsync(handle.fileno())
        os.link(partial, final)
        print(f"{checksum}  {final}")
    finally:
        partial.unlink(missing_ok=True)


def run(args):
    require(os.name == "posix" and settings.app_env == "production", "Ubuntu backup only")
    require(args.output.is_absolute() and direct(args.output) and args.output.is_dir()
            and args.state_root.is_absolute() and re.fullmatch(r"[0-9]{10,24}", args.cluster_id),
            "Invalid scheduled backup configuration")
    url = make_url(settings.database_url)
    require(url.host == "127.0.0.1" and url.password and not url.query
            and IDENTIFIER.fullmatch(url.username or "") and IDENTIFIER.fullmatch(url.database or ""),
            "Invalid scheduled PostgreSQL connection")
    base = Database(url.port or 5432, url.database, url.username, url.password,
                    Path("/usr/lib/postgresql/17/bin"))
    filename = datetime.now(ZoneInfo("Asia/Taipei")).strftime("kitchenerp_prod_%Y-%m-%d_%H%M.backup")
    final = args.output / filename
    configured = os.environ.get("KITCHENERP_BACKUP_ROOT")
    if args.legacy:
        require(not configured and not os.path.lexists(args.state_root),
                "Legacy mode is forbidden once restore state is configured")
        publish(base, args.cluster_id, final)
    else:
        require(not configured or Path(configured) == args.state_root, "Restore state root mismatch")
        with restore_switch_lock(args.state_root, shared=True, timeout=30):
            publish(active_database(base, args.state_root), args.cluster_id, final)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--state-root", required=True, type=Path)
    parser.add_argument("--cluster-id", required=True)
    parser.add_argument("--legacy", action="store_true")
    try:
        os.umask(0o077)
        run(parser.parse_args())
    except Exception as error:
        print(f"SCHEDULED_BACKUP_FAILED={type(error).__name__}", file=sys.stderr)
        raise SystemExit(1) from None


if __name__ == "__main__":
    main()
