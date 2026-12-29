"""Database evidence adapted from the Portable backup implementation."""

import hashlib
import json
from pathlib import Path
from psycopg import sql
from .archive import MEDIA, require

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
        if table == "refresh_sessions":
            continue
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


def missing_image_references(connection, files):
    missing = set()
    for name, size in connection.execute("""
        SELECT image_filename, image_size_bytes
        FROM public.dish_production_profiles WHERE image_filename IS NOT NULL
    """).fetchall():
        require(name == Path(name).name and "/" not in name and chr(92) not in name and ":" not in name,
                "資料庫含有無效的圖片引用路徑。")
        entry = files.get(MEDIA + "dish-images/" + name)
        if entry is None:
            missing.add(name)
        else:
            require(entry["size"] == size, "接收端同名圖片的大小與資料庫記錄不符。")
    return sorted(missing)


def verify_image_references(connection, files, allowed_missing=()):
    actual = missing_image_references(connection, files)
    require(not set(actual) - set(allowed_missing), "資料庫引用了不存在的圖片。")
    return actual
