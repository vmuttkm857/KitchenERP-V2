"""Local PostgreSQL provisioning shared by the Windows and Ubuntu entry points."""

import os
from pathlib import Path
import re

import psycopg
from psycopg import sql
from psycopg.conninfo import conninfo_to_dict
from sqlalchemy.engine import make_url

from .archive import direct, require
from .core import Database

TEMP_DATABASE = re.compile(r"kitchenerp_restore_[0-9a-f]{20}")
IDENTIFIER = re.compile(r"[a-z_][a-z0-9_]{0,62}")


class LocalPlatform:
    def create_database(self, name):
        require(TEMP_DATABASE.fullmatch(name), "Invalid staging database name")
        self.verify_cluster()
        with self.admin() as admin:
            locale = admin.execute("""
                SELECT pg_encoding_to_char(encoding), datlocprovider, datcollate, datctype
                FROM pg_database WHERE datname=%s
            """, (self.database.name,)).fetchone()
            require(locale is not None and locale[:2] == ("UTF8", "c"),
                    "The local backup adapter requires a verified UTF-8 libc database locale")
            admin.execute(sql.SQL("""
                CREATE DATABASE {} OWNER {} TEMPLATE template0
                ENCODING 'UTF8' LOCALE_PROVIDER libc LC_COLLATE {} LC_CTYPE {}
            """).format(sql.Identifier(name), sql.Identifier(self.database.role),
                        sql.Literal(locale[2]), sql.Literal(locale[3])))
            admin.execute(sql.SQL("REVOKE ALL ON DATABASE {} FROM PUBLIC").format(sql.Identifier(name)))

    def drop_preview_database(self, name):
        require(TEMP_DATABASE.fullmatch(name), "Invalid staging database name")
        self.verify_cluster()
        with self.admin() as admin:
            owner = admin.execute("SELECT pg_get_userbyid(datdba) FROM pg_database WHERE datname=%s",
                                  (name,)).fetchone()
            require(owner == (self.database.role,), "Unexpected staging database owner")
            admin.execute(sql.SQL("DROP DATABASE {}").format(sql.Identifier(name)))


class UbuntuPlatform(LocalPlatform):
    def __init__(self, settings, environ=None):
        env = os.environ if environ is None else environ
        require(settings.app_env == "production" and os.name == "posix",
                "Ubuntu backup configuration only applies to production on POSIX")
        require(not any(name.upper().startswith("PG") for name in env),
                "Remove inherited libpq environment settings from the backend service")
        try:
            url = make_url(settings.database_url)
            admin = conninfo_to_dict(env["KITCHENERP_BACKUP_ADMIN_DSN"])
            base_port = url.port or 5432
            pg_bin = Path(env["KITCHENERP_BACKUP_PG_BIN"])
            state_root = Path(env["KITCHENERP_BACKUP_ROOT"])
            cluster_id = env["KITCHENERP_BACKUP_CLUSTER_ID"]
            require(url.host == "127.0.0.1" and url.password and not url.query
                    and IDENTIFIER.fullmatch(url.username or "") and IDENTIFIER.fullmatch(url.database or ""),
                    "The Ubuntu backup database must use an explicit local role, database and password")
            require(set(admin) == {"host", "port", "user", "dbname", "password"}
                    and admin["host"] == "127.0.0.1" and int(admin["port"]) == base_port
                    and admin["dbname"] == "postgres" and admin["user"] != url.username
                    and IDENTIFIER.fullmatch(admin["user"]) and admin["password"],
                    "A separate local PostgreSQL provisioning role is required")
            require(re.fullmatch(r"[0-9]{10,24}", cluster_id), "A PostgreSQL system identifier is required")
        except Exception:
            # URL and DSN parser exceptions can embed credentials.
            raise RuntimeError("Invalid Ubuntu backup connection configuration.") from None

        self.database = Database(base_port, url.database, url.username, url.password, pg_bin)
        self.state_root = state_root
        self.base_media = Path(settings.media_root)
        self._admin = admin
        self.cluster_id = cluster_id
        require(all(path.is_absolute() for path in (state_root, self.base_media, pg_bin)),
                "Use absolute paths for Ubuntu backup configuration")
        require(direct(state_root) and state_root.is_dir()
                and state_root.stat().st_uid == os.geteuid() and not state_root.stat().st_mode & 0o077,
                "The Ubuntu backup root must be owned by the service and restricted to mode 0700")
        require(all((pg_bin / name).is_file() for name in ("pg_dump", "pg_restore")),
                "Install matching PostgreSQL 17 client tools")

    def admin(self):
        return psycopg.connect(**self._admin, hostaddr="127.0.0.1", connect_timeout=3,
                               autocommit=True, sslmode="disable")

    def verify_cluster(self):
        with self.admin() as connection:
            actual = connection.execute("""
                SELECT system_identifier::text, host(inet_server_addr()), inet_server_port(),
                       current_database(), current_user,
                       current_setting('server_version_num')::int / 10000
                FROM pg_control_system()
            """).fetchone()
            require(actual == (self.cluster_id, "127.0.0.1", self.database.port,
                              "postgres", self._admin["user"], 17), "Ubuntu PostgreSQL cluster identity changed")
            role = connection.execute("""
                SELECT rolcreatedb AND NOT (rolsuper OR rolreplication OR rolcreaterole OR rolbypassrls),
                       pg_has_role(current_user, %s, 'SET'), pg_has_role(current_user, 'pg_read_all_stats', 'USAGE')
                FROM pg_roles WHERE rolname=current_user
            """, (self.database.role,)).fetchone()
            require(role == (True, True, True), "Unsafe or incomplete Ubuntu PostgreSQL provisioning role")
