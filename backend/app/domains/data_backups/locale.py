"""Restrict logical transfers to the verified KitchenERP libc locales."""

from psycopg import sql

from .archive import require


def locale_profile(locale):
    require(isinstance(locale, list) and len(locale) == 5, "備份缺少 PostgreSQL 排序規則。")
    provider, collate, ctype, identifier, version = locale
    require(provider == "c" and identifier is None and isinstance(collate, str)
            and isinstance(ctype, str) and collate == ctype
            and (version is None or isinstance(version, str) and bool(version)),
            "不支援此 PostgreSQL 排序規則。")
    if collate == "C" and version is None:
        return "C"
    if collate in {"en_US.UTF-8", "en_US.utf8"}:
        return "en_US.UTF-8"
    require(False, "不支援此 PostgreSQL 排序規則。")


def verify_locale_catalog(connection):
    current = connection.execute("""
        SELECT datcollversion IS NOT DISTINCT FROM pg_database_collation_actual_version(oid)
        FROM pg_database WHERE datname = current_database()
    """).fetchone()
    require(current == (True,), "接收端 PostgreSQL 排序規則版本與系統不符。")
    unexpected = connection.execute("""
        WITH collations AS (
            SELECT a.attcollation AS oid
            FROM pg_attribute a JOIN pg_class r ON r.oid = a.attrelid
            JOIN pg_namespace n ON n.oid = r.relnamespace
            WHERE n.nspname = 'public' AND a.attnum > 0 AND NOT a.attisdropped
            UNION
            SELECT unnest(i.indcollation::oid[])
            FROM pg_index i JOIN pg_class r ON r.oid = i.indrelid
            JOIN pg_namespace n ON n.oid = r.relnamespace WHERE n.nspname = 'public'
        )
        SELECT 1 FROM collations JOIN pg_collation c USING (oid)
        JOIN pg_namespace n ON n.oid = c.collnamespace
        WHERE n.nspname <> 'pg_catalog' OR NOT c.collisdeterministic
           OR c.collname NOT IN ('default', 'C', 'POSIX')
        LIMIT 1
    """).fetchone()
    require(unexpected is None, "資料欄位或索引使用不支援的指定排序規則。")


def verify_constraints(connection):
    invalid = connection.execute("""
        SELECT 1 FROM pg_constraint c JOIN pg_namespace n ON n.oid = c.connamespace
        WHERE n.nspname = 'public' AND NOT c.convalidated
        UNION ALL
        SELECT 1 FROM pg_index i JOIN pg_class r ON r.oid = i.indrelid
        JOIN pg_namespace n ON n.oid = r.relnamespace
        WHERE n.nspname = 'public' AND NOT (i.indisvalid AND i.indisready AND i.indislive)
        LIMIT 1
    """).fetchone()
    require(invalid is None, "暫存資料庫包含未驗證的索引或約束。")


def verify_portable_text(connection):
    """Reject data whose case matching can change between C and en_US libc.

    The ERP uses default-collation lower() and ILIKE for lookups. ASCII case
    folds and uncased Unicode (including Han) work under both verified locales.
    Check all default-collation stored string fields conservatively, including
    fields a future query might compare. Explicit C/POSIX fields are unchanged.
    """
    columns = connection.execute("""
        SELECT r.relname, a.attname
        FROM pg_attribute a JOIN pg_class r ON r.oid = a.attrelid
        JOIN pg_namespace n ON n.oid = r.relnamespace
        WHERE n.nspname = 'public' AND r.relkind IN ('r', 'p')
          AND a.attnum > 0 AND NOT a.attisdropped
          AND a.attcollation = 'pg_catalog."default"'::regcollation
          AND a.atttypid IN ('text'::regtype, 'varchar'::regtype, 'bpchar'::regtype)
    """).fetchall()
    with connection.transaction():
        for relation, column in columns:
            field = sql.Identifier(column)
            statement = sql.SQL("""
                SELECT regexp_replace({field} COLLATE "C", '[\\x01-\\x7f]', '', 'g')
                FROM {relation}
                WHERE octet_length({field}) <> char_length({field})
            """).format(field=field, relation=sql.Identifier("public", relation))
            with connection.cursor(name="locale_transfer_values") as rows:
                rows.execute(statement)
                for (value,) in rows:
                    require(all(char.lower() == char.upper() for char in value),
                            "資料含有在兩端大小寫比對規則下可能不同的字元，無法安全還原。")
