
from contextlib import closing
import os
from pathlib import Path
import re
import secrets
import subprocess
import time
import uuid

import psycopg
from psycopg import sql

from portable_common import (
    BOOTSTRAP, CLUSTER, DB, IDENTITY, LOGS, LOOPBACK, OWNER, PRIVATE, ROOT,
    PortableError, base_env, pg_tool, read_json, secret_directory, write_json,
)


def run_pg_tool(tool, args, timeout):
    return subprocess.run(
        [pg_tool(tool), *args], cwd=ROOT, env=base_env(), timeout=timeout,
        creationflags=subprocess.CREATE_NO_WINDOW, check=False,
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
    )


def control_field(label):
    result = run_pg_tool("pg_controldata", ["-D", CLUSTER], 10)
    match = re.search(rb"^" + re.escape(label) + rb":\s*([^\r\n]+)", result.stdout, re.MULTILINE)
    if result.returncode or not match:
        raise PortableError("無法驗證資料庫控制檔。請保留資料並查看 logs。")
    return match[1].decode("ascii").strip()


def control_id():
    value = control_field(b"Database system identifier")
    if not value.isdecimal():
        raise PortableError("The Portable PostgreSQL system identifier is invalid.")
    return value


def clean_shutdown():
    return control_field(b"Database cluster state") == "shut down"


def prepare_identity():
    secret_directory()
    if IDENTITY.exists():
        identity = read_json(IDENTITY)
    else:
        if CLUSTER.exists():
            raise PortableError("已有資料庫，但找不到配對的憑證。請確認目前帳號可存取 data/private，或使用備份還原。")
        identity = {
            "instance_id": uuid.uuid4().hex,
            "cluster_id": None,
            "cluster_password": secrets.token_urlsafe(48),
            "owner_password": secrets.token_urlsafe(48),
            "jwt_secret": secrets.token_urlsafe(48),
        }
        write_json(IDENTITY, identity)
    if (not re.fullmatch(r"[0-9a-f]{32}", identity["instance_id"])
            or any(not re.fullmatch(r"[A-Za-z0-9_-]{48,128}", identity[key])
                   for key in ("cluster_password", "owner_password", "jwt_secret"))):
        raise PortableError("Portable credential metadata is invalid.")
    if identity["cluster_id"] is None:
        if CLUSTER.exists():
            raise PortableError("先前初始化中斷。已保留該資料庫，請查看 logs/postgresql-init.log。")
        init_cluster(identity)
    if (not CLUSTER.is_dir() or (CLUSTER / "PG_VERSION").read_text("ascii").strip() != "17"
            or identity["cluster_id"] != control_id()):
        raise PortableError("資料庫與本份 Portable 憑證不相符。已保留資料，請確認複製了完整的 data 或另行還原。")
    if (CLUSTER / "postmaster.pid").exists():
        raise PortableError("仍有資料庫執行標記。請先確認正常停止，再啟動或拔除裝置。")
    return identity


def init_cluster(identity):
    print("正在初始化此資料夾的 PostgreSQL 17 資料庫…", flush=True)
    # initdb needs a bootstrap password via a file. Keep it under the credential ACL.
    path = PRIVATE / ("initdb-" + uuid.uuid4().hex + ".pw")
    try:
        with path.open("x", encoding="ascii") as handle:
            handle.write(identity["cluster_password"] + "\n")
        with (LOGS / "postgresql-init.log").open("wb") as log:
            try:
                result = subprocess.run([pg_tool("initdb"),
                    "-D", CLUSTER, "-U", BOOTSTRAP, "--auth=scram-sha-256",
                    "--locale=C", "--encoding=UTF8", "--data-checksums", "--pwfile", path,
                    "--no-clean", "--no-instructions",
                ], cwd=ROOT, env=base_env(), timeout=240, creationflags=subprocess.CREATE_NO_WINDOW,
                    stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT, check=False)
            except subprocess.TimeoutExpired:
                raise PortableError("資料庫初始化逾時。已保留資料目錄，請查看 logs/postgresql-init.log。") from None
        if result.returncode:
            raise PortableError(f"資料庫初始化失敗（{result.returncode}）。已保留資料，請查看 logs/postgresql-init.log。")
    finally:
        path.unlink(missing_ok=True)
    identity["cluster_id"] = control_id()
    write_json(IDENTITY, identity)


def connect(identity, pg_port, *, maintenance=False):
    return psycopg.connect(
        host=LOOPBACK, port=pg_port,
        dbname="postgres" if maintenance else DB,
        user=BOOTSTRAP if maintenance else OWNER,
        password=identity["cluster_password" if maintenance else "owner_password"],
        connect_timeout=2, sslmode="disable", autocommit=True,
    )


def same_path(actual, expected):
    return os.path.normcase(str(Path(actual).resolve())) == os.path.normcase(str(expected.resolve()))


def owns_postmaster(process):
    if process.poll() is not None:
        return False
    try:
        first, directory, _, port, *_ = (CLUSTER / "postmaster.pid").read_bytes().splitlines()
        if int(first) != process.pid or int(port) != process.port:
            return False
        for encoding in ("utf-8", "mbcs"):
            try:
                if same_path(directory.decode(encoding), CLUSTER):
                    return True
            except (OSError, UnicodeError):
                continue
    except (OSError, ValueError):
        pass
    return False


def start_postgres(pg_port):
    with (LOGS / "postgresql.log").open("ab", buffering=0) as handle:
        process = subprocess.Popen([
            pg_tool("postgres"), "-D", CLUSTER, "-h", LOOPBACK, "-p", str(pg_port),
            "-c", "fsync=on", "-c", "full_page_writes=on", "-c", "synchronous_commit=on",
            "-c", "logging_collector=off",
        ], cwd=ROOT, env=base_env(), stdout=handle, stderr=subprocess.STDOUT,
            stdin=subprocess.DEVNULL, creationflags=subprocess.CREATE_NO_WINDOW)
    process.port = pg_port
    return process


def verify_cluster(connection, identity, port):
    actual = connection.execute("""
        SELECT system_identifier::text, current_setting('data_directory'),
            inet_server_addr()::text, inet_server_port(), current_setting('server_version_num')::int,
            current_database(), current_user, current_setting('fsync'),
            current_setting('full_page_writes'), current_setting('synchronous_commit')
        FROM pg_control_system()
    """).fetchone()
    if (actual[0] != identity["cluster_id"] or not same_path(actual[1], CLUSTER)
            or actual[2] not in (LOOPBACK, LOOPBACK + "/32") or actual[3] != port
            or actual[4] // 10000 != 17
            or actual[5:] != ("postgres", BOOTSTRAP, "on", "on", "on")):
        raise PortableError("Live PostgreSQL identity or durability checks failed.")


def ready_connection(process, identity, interrupted):
    deadline = time.monotonic() + 50
    while time.monotonic() < deadline:
        interrupted()
        if process.poll() is not None:
            raise PortableError("資料庫未能啟動。請查看 logs/postgresql.log。")
        if owns_postmaster(process):
            try:
                connection = connect(identity, process.port, maintenance=True)
            except psycopg.OperationalError as exc:
                # Keep connection diagnostics out of general logs, including DSNs and credentials.
                message = str(exc)
                if "10013" in message:
                    raise PortableError("Windows 拒絕資料庫使用本機回環連線（10013）。") from None
            else:
                try:
                    verify_cluster(connection, identity, process.port)
                    return connection
                except BaseException:
                    connection.close()
                    raise
        time.sleep(0.3)
    raise PortableError("資料庫未在期限內就緒。請查看 logs/postgresql.log。")


def prepare_database(connection, identity, pg_port):
    role = connection.execute(
        "SELECT rolsuper, rolcreatedb, rolcreaterole, rolreplication, rolbypassrls, rolcanlogin "
        "FROM pg_roles WHERE rolname = %s", (OWNER,)
    ).fetchone()
    if role is None:
        # Send a SCRAM verifier for creation, never the cleartext credential in SQL or logs.
        verifier = connection.pgconn.encrypt_password(
            identity["owner_password"].encode("ascii"), OWNER.encode("ascii"), b"scram-sha-256"
        ).decode("ascii")
        connection.execute("SET log_min_error_statement TO panic")
        connection.execute(sql.SQL("CREATE ROLE {} LOGIN PASSWORD {}").format(
            sql.Identifier(OWNER), sql.Literal(verifier)
        ))
    elif role != (False, False, False, False, False, True):
        raise PortableError("Unexpected privileges on the Portable database role.")
    owner = connection.execute(
        "SELECT pg_get_userbyid(datdba) FROM pg_database WHERE datname = %s", (DB,)
    ).fetchone()
    if owner is None:
        connection.execute(sql.SQL("CREATE DATABASE {} OWNER {}").format(sql.Identifier(DB), sql.Identifier(OWNER)))
    elif owner != (OWNER,):
        raise PortableError("Unexpected owner of the Portable database.")
    connection.execute(sql.SQL("REVOKE CONNECT, TEMPORARY ON DATABASE {} FROM PUBLIC").format(sql.Identifier(DB)))
    with closing(connect(identity, pg_port)) as app_connection:
        if app_connection.execute("SELECT current_database(), current_user").fetchone() != (DB, OWNER):
            raise PortableError("Application database identity checks failed.")


def stop_postgres(process):
    if process.poll() is not None:
        if (CLUSTER / "postmaster.pid").exists() or not clean_shutdown():
            raise PortableError("無法確認資料庫結束時已寫入。請保持裝置連接並查看 logs。")
        return
    # An interrupt can arrive immediately after spawn, before postgres writes postmaster.pid.
    deadline = time.monotonic() + 15
    while process.poll() is None and not owns_postmaster(process) and time.monotonic() < deadline:
        time.sleep(0.2)
    if process.poll() is not None:
        return stop_postgres(process)
    if not owns_postmaster(process):
        raise PortableError("無法確認資料庫程序屬於此資料夾，尚未送出停止命令。請保持裝置連接。")
    result = run_pg_tool("pg_ctl", ["-D", CLUSTER, "stop", "-m", "fast", "-w", "-t", "45"], 55)
    (LOGS / "postgresql-stop.log").write_bytes(result.stdout)
    if result.returncode:
        raise PortableError("資料庫未確認正常停止。請保持裝置連接並查看 logs/postgresql-stop.log。")
    if (process.wait(timeout=20) != 0 or (CLUSTER / "postmaster.pid").exists()
            or not clean_shutdown()):
        raise PortableError("無法確認資料庫的停止檢查點。請保持裝置連接。")
