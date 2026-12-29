"""Restore data from a PostgreSQL custom archive into the locally trusted schema."""

from collections import Counter
from dataclasses import dataclass
import os
from pathlib import Path
import re

from .archive import file_info, require
from .core import REVISION, db_contract
from .evidence import revision
from .locale import locale_profile, verify_constraints, verify_locale_catalog, verify_portable_text

MAX_CATALOG = 8 * 1024 * 1024
SCHEMA_OPTIONS = ("--schema-only", "--no-owner", "--no-privileges", "--no-tablespaces",
                  "--no-comments", "--no-security-labels", "--no-publications", "--no-subscriptions")
RESTORE_OPTIONS = ("--single-transaction", "--exit-on-error", "--no-owner", "--no-privileges", "--no-tablespaces")
DATA_ENTRY = re.compile(r"^\d+;\s+\d+\s+\d+\s+(TABLE DATA|SEQUENCE SET) public ([a-z_][a-z0-9_]*) .+$")


@dataclass(frozen=True)
class CustomArchive:
    created: str | None
    version: str
    size: int
    manifest: Path
    schema: Path
    locale: str


def is_custom_archive(path):
    with path.open("rb") as handle:
        return handle.read(5) == b"PGDMP"


def bounded_text(path):
    require(path.stat().st_size <= MAX_CATALOG, "資料庫結構或目錄超過驗證限制。")
    return path.read_text("utf-8")


OBJECT_HEADER = re.compile(r"-- Name: (.*); Type: ([A-Z][A-Z ]*); Schema: (.*); Owner: .*")
RESTRICT = re.compile(r"\\(?:un)?restrict [A-Za-z0-9]+")
TYPE_LABEL = {
    "TABLE": "資料表",
    "TABLE ATTACH": "資料表掛接",
    "VIEW": "檢視表",
    "FK CONSTRAINT": "外鍵",
    "CONSTRAINT": "限制條件",
    "INDEX": "索引",
    "SEQUENCE": "序列",
    "SEQUENCE OWNED BY": "序列關聯",
    "DEFAULT": "預設值",
    "SCHEMA": "結構描述",
    "FUNCTION": "函式",
    "TRIGGER": "觸發器",
    "EXTENSION": "擴充套件",
}


def schema_objects(path):
    # Both files are rendered by the same local pg_restore. Compare each
    # object's SQL in order, independently of the archive's object order.
    objects = {}
    current = ("PREAMBLE", "", "")
    lines = []
    for line in bounded_text(path).splitlines():
        header = OBJECT_HEADER.fullmatch(line)
        if header:
            require(current not in objects, "BACKUP 結構目錄含重複物件。")
            objects[current] = tuple(lines)
            name, kind, schema = header.groups()
            current = (kind, schema, name)
            lines = []
        elif line.strip() and not line.startswith("--") and not RESTRICT.fullmatch(line):
            lines.append(line)
    require(current not in objects, "BACKUP 結構目錄含重複物件。")
    objects[current] = tuple(lines)
    return objects


SIMPLE_TABLE = re.compile(r"CREATE TABLE public\.([a-z_][a-z0-9_]*) \(")
COLUMN = re.compile(r"    ([a-z_][a-z0-9_]*) ([A-Za-z][^;]*)")
SIMPLE_INDEX = re.compile(
    r"CREATE INDEX [a-z_][a-z0-9_]* ON public\.([a-z_][a-z0-9_]*) USING btree "
    r"\([a-z_][a-z0-9_]*(?: (?:ASC|DESC))?(?: NULLS (?:FIRST|LAST))?"
    r"(?:, [a-z_][a-z0-9_]*(?: (?:ASC|DESC))?(?: NULLS (?:FIRST|LAST))?)*\);"
)


def ordered_columns(body):
    if len(body) < 3 or not SIMPLE_TABLE.fullmatch(body[0]) or body[-1] != ");":
        return None
    columns = {}
    checks = {}
    for i, line in enumerate(body[1:-1], start=1):
        if i < len(body) - 2:
            if not line.endswith(","):
                return None
            line = line[:-1]
        check = re.fullmatch(r"    CONSTRAINT ([a-z_][a-z0-9_]*) (CHECK \(.+\))", line)
        if check:
            if check[1] in checks:
                return None
            checks[check[1]] = check[2]
            continue
        match = COLUMN.fullmatch(line)
        if match is None or checks:
            return None
        name, definition = match.groups()
        if name in columns or re.search(r"\b(?:GENERATED|CHECK|REFERENCES|CONSTRAINT)\b", definition, re.I):
            return None
        columns[name] = definition
    return body[0], columns, checks


# PostgreSQL may deparse an array cast as one varchar[] -> text[] cast
# or as varchar -> text on every element. These are equivalent only for
# this literal-only form; preserve the literals, their order and all other SQL.
VARCHAR_LITERAL = r"'[A-Za-z0-9_ -]+'::character varying"
ARRAY_TEXT_CAST = re.compile(
    r"\(ARRAY\[(" + VARCHAR_LITERAL + r"(?:, " + VARCHAR_LITERAL + r")*)\]\)::text\[\]"
)


def normalize_array_casts(body):
    return tuple(ARRAY_TEXT_CAST.sub(
        lambda match: "ARRAY[" + ", ".join(
            f"({literal})::text" for literal in match[1].split(", ")
        ) + "]", line
    ) for line in body)


def equivalent_definition(kind, supplied, expected):
    if supplied == expected:
        return True
    if kind in {"TABLE", "INDEX", "CONSTRAINT"}:
        supplied = normalize_array_casts(supplied)
        expected = normalize_array_casts(expected)
        if supplied == expected:
            return True
    if kind == "TABLE":
        actual = ordered_columns(supplied)
        baseline = ordered_columns(expected)
        # pg_dump archives use COPY with an explicit column list. The local
        # table is created from trusted DDL, with its original column order.
        return actual is not None and actual == baseline
    if kind == "INDEX" and len(supplied) == len(expected) == 1:
        actual = SIMPLE_INDEX.fullmatch(supplied[0])
        baseline = SIMPLE_INDEX.fullmatch(expected[0])
        # An ordinary non-unique column index is not a data constraint.
        # Rebuild local indexes from trusted DDL; never apply the uploaded index.
        return actual is not None and baseline is not None and actual[1] == baseline[1]
    return False


def verify_schema(supplied_path, expected_path):
    supplied = schema_objects(supplied_path)
    expected = schema_objects(expected_path)
    missing = expected.keys() - supplied.keys()
    extra = supplied.keys() - expected.keys()
    changed = {key for key in expected.keys() & supplied.keys() if not equivalent_definition(key[0], supplied[key], expected[key])}
    if not (missing or extra or changed):
        return

    # Keep SQL, database identifiers and filenames out of errors and logs.
    def summarize(keys):
        kinds = Counter(TYPE_LABEL.get(key[0], "其他結構") for key in keys)
        return "、".join(f"{label} {count}" for label, count in sorted(kinds.items()))

    details = [
        f"{label}（{summarize(keys)}）"
        for label, keys in (("備份缺少", missing), ("備份多出", extra), ("定義不同", changed))
        if keys
    ]
    require(False, "BACKUP 的資料庫結構與目前版本不相容。" + "；".join(details) + "。")


DATABASE_DEFINITION = re.compile(
    r"""(?m)^CREATE DATABASE (?:"(?:[^"]|"")+"|[a-z_][a-z_0-9]*) """
    r"""WITH TEMPLATE = template0 ENCODING = 'UTF8' LOCALE_PROVIDER = libc """
    r"""(?:LOCALE = '(?P<locale>[a-zA-Z_.0-9-]+)'|"""
    r"""LC_COLLATE = '(?P<collate>[a-zA-Z_.0-9-]+)' LC_CTYPE = '(?P<ctype>[a-zA-Z_.0-9-]+)')"""
    r"""(?: COLLATION_VERSION = '(?P<version>[0-9.]+)')?;$"""
)


def archive_locale(source, archive, work):
    definition = work / "archive-database.sql"
    source.run("pg_restore", "--create", *SCHEMA_OPTIONS, "--file", definition, archive)
    database_header = schema_objects(definition)
    matches = [DATABASE_DEFINITION.fullmatch(line) for (kind, _, _), body in database_header.items()
               if kind == "DATABASE" for line in body]
    definitions = [match for match in matches if match]
    require(len(definitions) == 1, "BACKUP 缺少支援的 PostgreSQL 編碼或排序規則。")
    parts = definitions[0].groupdict()
    return locale_profile(["c", parts["locale"] or parts["collate"], parts["locale"] or parts["ctype"],
                           None, parts["version"]])


def inspect_custom(source, archive, work):
    require(is_custom_archive(archive), "不是 PostgreSQL 自訂格式 BACKUP。")
    toc = work / "archive.toc"
    source.run("pg_restore", "--list", "--file", toc, archive)
    catalog = bounded_text(toc)
    version = re.search(r"(?m)^;\s+Dumped from database version:\s*(17\.\d+)(?:\s.*)?$", catalog)
    require(version is not None, "此 BACKUP 必須來自 PostgreSQL 17。")
    timestamp = re.search(r"(?m)^;\s+Archive created at (\d{4}-\d\d-\d\d \d\d:\d\d:\d\d)(?:\s|$)", catalog)
    locale = archive_locale(source, archive, work)
    with source.connection() as connection:
        locale_profile(db_contract(connection, source)["locale"])
        verify_locale_catalog(connection)
        require(revision(connection) == [(REVISION,)], "目前資料庫版本不支援 BACKUP 還原。")
        tables = {row[0] for row in connection.execute(
            "SELECT tablename FROM pg_tables WHERE schemaname='public'")}
        sequences = {row[0] for row in connection.execute(
            "SELECT sequencename FROM pg_sequences WHERE schemaname='public'")}
    trusted = work / "trusted-schema.dump"
    source.run("pg_dump", "--format=custom", *SCHEMA_OPTIONS, "--file", trusted, connected=True)
    expected_sql = work / "trusted.sql"
    supplied_sql = work / "supplied.sql"
    source.run("pg_restore", *SCHEMA_OPTIONS, "--file", expected_sql, trusted)
    source.run("pg_restore", *SCHEMA_OPTIONS, "--file", supplied_sql, archive)
    verify_schema(supplied_sql, expected_sql)

    selected = []
    seen = {"TABLE DATA": set(), "SEQUENCE SET": set()}
    for line in catalog.splitlines():
        if not line or line.startswith(";"):
            continue
        match = DATA_ENTRY.fullmatch(line)
        if match is None:
            require(not re.search(r"\s(TABLE DATA|SEQUENCE SET|BLOB DATA|LARGE OBJECT DATA)\s", line),
                    "BACKUP 含有無法驗證的資料項目。")
            continue
        kind, name = match.groups()
        require(name not in seen[kind], "BACKUP 目錄含重複的資料項目。")
        seen[kind].add(name)
        if not (kind == "TABLE DATA" and name == "refresh_sessions"):
            selected.append(line)
    require(seen["TABLE DATA"] - {"refresh_sessions"} == tables - {"refresh_sessions"}
            and seen["SEQUENCE SET"] == sequences, "BACKUP 的資料表或序號清單不完整。")
    data_list = work / "allowed-data.toc"
    data_list.write_text("\n".join(selected) + "\n", encoding="utf-8")
    # Read the full custom archive, including session data we do not restore.
    # None of the SQL rendered from the uploaded archive is executed here.
    source.run("pg_restore", "--no-owner", "--no-privileges", "--file", os.devnull, archive)
    return CustomArchive(timestamp[1] if timestamp else None, version[1], archive.stat().st_size, data_list, trusted, locale)


def restore_custom(database, archive, inspected, expected_sha256, *, locale_changed=False):
    require(re.fullmatch(r"kitchenerp_restore_[0-9a-f]{20}", database.name)
            and file_info(archive)["sha256"] == expected_sha256, "BACKUP 檔案已變更或暫存目標無效。")
    with database.connection() as connection:
        contract = db_contract(connection, database)
        require(not connection.execute("SELECT 1 FROM pg_tables WHERE schemaname='public'").fetchone(),
                "BACKUP 只能還原至空白暫存資料庫。")

    # Trusted DDL is separately generated from the local KitchenERP schema.
    database.run("pg_restore", "--section=pre-data", *RESTORE_OPTIONS, inspected.schema, connected=True)
    database.run("pg_restore", "--data-only", "--use-list", inspected.manifest, *RESTORE_OPTIONS, archive, connected=True)
    database.run("pg_restore", "--section=post-data", *RESTORE_OPTIONS, inspected.schema, connected=True)
    with database.connection() as connection:
        verify_locale_catalog(connection)
        verify_constraints(connection)
        if locale_changed or inspected.locale != locale_profile(contract["locale"]):
            verify_portable_text(connection)
        require(db_contract(connection, database) == contract and revision(connection) == [(REVISION,)],
                "BACKUP 的 PostgreSQL 或 Alembic 版本與目前版本不相容。")
        require(connection.execute("SELECT 1 FROM public.users WHERE is_active AND role='admin' LIMIT 1").fetchone(),
                "BACKUP 缺少可使用的管理員帳號。")
        require(not connection.execute("SELECT 1 FROM public.refresh_sessions LIMIT 1").fetchone(),
                "BACKUP 還原後仍含舊登入工作階段。")
