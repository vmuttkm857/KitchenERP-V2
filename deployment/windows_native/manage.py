"""Provision and control a private Windows PostgreSQL 17 cluster and the ERP."""

import argparse
from contextlib import contextmanager
import csv
import getpass
import json
import msvcrt
import os
from pathlib import Path
import re
import secrets
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
import webbrowser

import psycopg
from psycopg import sql
from sqlalchemy.engine import URL

SOURCE = Path(__file__).resolve().parents[2]
BACKEND = SOURCE / "backend"
HOST = "127.0.0.1"
BOOTSTRAP = "kitchenerp_windows_bootstrap"
OWNER = "kitchenerp_windows_owner"
DATABASE = "kitchenerp_windows"
DEV_PORT = 5432
HTTP = urllib.request.build_opener(urllib.request.ProxyHandler({}))
DEFAULT_HOME = Path(os.environ.get("KITCHENERP_WINDOWS_INSTANCE") or Path(os.environ["LOCALAPPDATA"]) / "KitchenERP-V2" / "native")


class NativeError(RuntimeError):
    pass


def expect(condition, message):
    if not condition:
        raise NativeError(message)


def clean_env():
    return {name: value for name, value in os.environ.items()
            if not name.upper().startswith(("PG", "KITCHENERP_NATIVE_"))}


def available(port):
    try:
        with socket.socket() as sock:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
            sock.bind((HOST, port))
        return True
    except OSError:
        return False


def write_json(path, data):
    temporary = path.with_name(path.name + "." + secrets.token_hex(6) + ".partial")
    with temporary.open("x", encoding="utf-8") as output:
        json.dump(data, output)
        output.flush()
        os.fsync(output.fileno())
    os.replace(temporary, path)


def private_acl(path):
    whoami = subprocess.check_output(["whoami.exe", "/user", "/fo", "csv", "/nh"], text=True, timeout=10)
    sid = next(csv.reader(whoami.splitlines()))[1]
    expect(re.fullmatch(r"S-1-[0-9-]+", sid), "Cannot determine the Windows user SID.")
    result = subprocess.run(
        ["icacls.exe", str(path), "/inheritance:r", "/grant:r",
         f"*{sid}:(OI)(CI)F", "*S-1-5-18:(OI)(CI)F", "*S-1-5-32-544:(OI)(CI)F"],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=15,
    )
    expect(result.returncode == 0, "Cannot secure the instance directory.")


def direct(path):
    return path.exists() and not path.is_symlink() and not path.is_junction()


@contextmanager
def exclusive(path):
    with path.open("a+b") as lock:
        lock.seek(0)
        try:
            msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
        except OSError:
            raise NativeError("Another KitchenERP management command is running.") from None
        try:
            yield
        finally:
            lock.seek(0)
            msvcrt.locking(lock.fileno(), msvcrt.LK_UNLCK, 1)


class Instance:
    def __init__(self, path):
        self.root = path.absolute()
        self.config = self.root / "instance.json"
        self.cluster = self.root / "postgresql"
        self.logs = self.root / "logs"
        self.run_file = self.root / "run.json"
        self.data = {}

    def tool(self, name):
        return Path(self.data["pg_bin"]) / (name + ".exe")

    def run_pg(self, name, *args, log, timeout=65):
        with (self.logs / log).open("ab") as output:
            return subprocess.run(
                [str(self.tool(name)), *map(str, args)], cwd=self.root, env=clean_env(),
                stdin=subprocess.DEVNULL, stdout=output, stderr=subprocess.STDOUT,
                creationflags=subprocess.CREATE_NO_WINDOW, timeout=timeout,
            ).returncode

    @property
    def origin(self):
        return f"http://{HOST}:{self.data['web_port']}"

    def app_env(self):
        env = clean_env()
        for name in ("TEST_DATABASE_URL", "REFRESH_COOKIE_SECURE"):
            env.pop(name, None)
        env.update(
            APP_ENV="windows_native", DB_ECHO="false",
            DATABASE_URL=URL.create("postgresql+psycopg", OWNER, self.data["owner_password"],
                                    HOST, self.data["pg_port"], DATABASE).render_as_string(hide_password=False),
            CORS_ORIGINS=json.dumps([self.origin]), MEDIA_ROOT=str(self.root / "media"),
            JWT_SECRET=self.data["jwt_secret"], JWT_ALGORITHM="HS256",
            REFRESH_COOKIE_NAME="kitchenerp_native_" + self.data["instance_id"],
            REFRESH_COOKIE_SAMESITE="strict", REFRESH_COOKIE_SECURE="false",
        )
        return env

    def control_id(self):
        output = subprocess.check_output(
            [str(self.tool("pg_controldata")), str(self.cluster)],
            env={**clean_env(), "LC_ALL": "C"}, stderr=subprocess.DEVNULL,
            creationflags=subprocess.CREATE_NO_WINDOW, timeout=10,
        )
        match = re.search(rb"(?m)^Database system identifier:\s*(\d+)", output)
        expect(match is not None, "Cannot read the dedicated PostgreSQL cluster identity.")
        return match[1].decode("ascii")

    def load(self):
        expect(all(direct(path) for path in (self.root, self.cluster, self.logs, self.config,
                                           self.root / "media", self.root / "backups")),
               "Instance directory is incomplete or redirected.")
        self.data = json.loads(self.config.read_text(encoding="utf-8"))
        self.verify_ports()
        expect(self.data["ready"] and self.control_id() == self.data["cluster_id"],
               "The dedicated cluster was not initialized or its identity changed.")

    def verify_ports(self):
        pg_port, web_port = self.data["pg_port"], self.data["web_port"]
        expect(all(type(port) is int and 1024 <= port <= 65535 and port != DEV_PORT
                   for port in (pg_port, web_port)) and pg_port != web_port, "Invalid isolated ports.")

    def connect(self, owner=False):
        params = dict(host=HOST, hostaddr=HOST, port=self.data["pg_port"], connect_timeout=3,
                      sslmode="disable", autocommit=True,
                      dbname=DATABASE if owner else "postgres", user=OWNER if owner else BOOTSTRAP,
                      password=self.data["owner_password"] if owner else self.data["cluster_password"])
        return psycopg.connect(**params)

    def verify_cluster(self):
        with self.connect() as connection:
            identity, directory, address, port, major, database, role, encoding, fsync, pages, commit = connection.execute("""
                SELECT system_identifier::text, current_setting('data_directory'),
                    host(inet_server_addr()), inet_server_port(), current_setting('server_version_num')::int / 10000,
                    current_database(), current_user, current_setting('server_encoding'),
                    current_setting('fsync'), current_setting('full_page_writes'), current_setting('synchronous_commit')
                FROM pg_control_system()
            """).fetchone()
        expect(identity == self.data["cluster_id"] and Path(directory).resolve() == self.cluster.resolve()
               and (address, port, major, database, role, encoding, fsync, pages, commit)
               == (HOST, self.data["pg_port"], 17, "postgres", BOOTSTRAP, "UTF8", "on", "on", "on"),
               "Live PostgreSQL identity or durability verification failed.")

    def verify_owner(self):
        with self.connect(owner=True) as connection:
            actual = connection.execute("""
                SELECT current_database(), current_user, inet_server_port(), host(inet_server_addr()),
                       shobj_description((SELECT oid FROM pg_database WHERE datname=current_database()), 'pg_database'),
                       (SELECT rolsuper OR rolcreatedb OR rolcreaterole OR rolreplication OR rolbypassrls
                        FROM pg_roles WHERE rolname=current_user)
            """).fetchone()
        expect(actual == (DATABASE, OWNER, self.data["pg_port"], HOST, self.data["instance_id"], False),
               "Application role or database does not belong to this instance.")

    def pg_status(self):
        return self.run_pg("pg_ctl", "status", "-D", self.cluster, log="pg-control.log")

    def pg_start(self):
        if self.pg_status() == 0:
            self.verify_cluster()
            return
        port = self.data["pg_port"]
        expect(available(port), "The PostgreSQL port is already occupied.")
        expect(self.control_id() == self.data["cluster_id"], "Cluster identity changed.")
        result = self.run_pg("pg_ctl", "start", "-D", self.cluster, "-l", self.logs / "postgresql.log",
                             "-w", "-t", 40, log="pg-control.log")
        expect(result == 0, "PostgreSQL did not start. See logs/pg-control.log and logs/postgresql.log.")
        self.verify_cluster()

    def pg_stop(self):
        if self.pg_status() != 0:
            expect(available(self.data["pg_port"]), "Cannot confirm that the local database port is stopped.")
            return
        self.verify_cluster()
        expect(self.run_pg("pg_ctl", "stop", "-D", self.cluster, "-m", "fast",
                           "-w", "-t", 40, log="pg-control.log") == 0
               and self.pg_status() == 3 and available(self.data["pg_port"]),
               "PostgreSQL did not confirm a clean stop.")

    def setup(self, args):
        expect(not self.root.exists(), "Initialization needs a new, unused instance directory.")
        self.data = dict(pg_bin=str(args.pg_bin.resolve()), pg_port=args.pg_port, web_port=args.web_port,
                         instance_id=secrets.token_hex(16), cluster_password=secrets.token_urlsafe(48),
                         owner_password=secrets.token_urlsafe(48), jwt_secret=secrets.token_urlsafe(48), ready=False)
        self.verify_ports()
        expect(available(args.pg_port) and available(args.web_port), "Both dedicated ports must be free.")
        for tool in ("pg_ctl", "initdb", "pg_controldata", "pg_dump", "pg_restore"):
            expect(self.tool(tool).is_file(), "PostgreSQL 17 client or server tools are missing.")
        version = subprocess.check_output([str(self.tool("initdb")), "--version"], env=clean_env(), timeout=10)
        expect(re.search(rb"\bPostgreSQL\) 17\.", version), "Use installed PostgreSQL 17 binaries.")
        account = json.load(sys.stdin) if args.admin_json_stdin else {
            "username": input("KitchenERP administrator username: ").strip(),
            "password": getpass.getpass("KitchenERP administrator password: "),
        }
        if not args.admin_json_stdin:
            expect(account["password"] == getpass.getpass("Confirm administrator password: "), "Passwords differ.")
        expect(set(account) == {"username", "password"}, "Invalid administrator input.")
        self.root.mkdir(parents=True)
        private_acl(self.root)
        for name in ("logs", "media", "backups"):
            (self.root / name).mkdir()
        write_json(self.config, self.data)
        password_file = self.root / "initdb-password"
        try:
            with password_file.open("x", encoding="ascii") as output:
                output.write(self.data["cluster_password"] + "\n")
            result = self.run_pg("initdb", "-D", self.cluster, "-U", BOOTSTRAP, "--auth=scram-sha-256",
                                 "--locale=C", "--encoding=UTF8", "--data-checksums", "--pwfile", password_file,
                                 log="postgresql-init.log", timeout=150)
        finally:
            password_file.unlink(missing_ok=True)
        expect(result == 0, "Cluster initialization failed. See logs/postgresql-init.log.")
        with (self.cluster / "postgresql.conf").open("a", encoding="ascii") as conf:
            conf.write(f"\nlisten_addresses = '{HOST}'\nport = {args.pg_port}\n")
        self.data["cluster_id"] = self.control_id()
        write_json(self.config, self.data)
        self.pg_start()
        try:
            with self.connect() as connection:
                verifier = connection.pgconn.encrypt_password(
                    self.data["owner_password"].encode(), OWNER.encode(), b"scram-sha-256"
                ).decode()
                connection.execute(sql.SQL("CREATE ROLE {} LOGIN PASSWORD {}").format(
                    sql.Identifier(OWNER), sql.Literal(verifier)))
                connection.execute(sql.SQL("CREATE DATABASE {} OWNER {} TEMPLATE template0").format(
                    sql.Identifier(DATABASE), sql.Identifier(OWNER)))
                connection.execute(sql.SQL("REVOKE ALL ON DATABASE {} FROM PUBLIC").format(sql.Identifier(DATABASE)))
                connection.execute(sql.SQL("COMMENT ON DATABASE {} IS {}").format(
                    sql.Identifier(DATABASE), sql.Literal(self.data["instance_id"])))
            self.verify_owner()
            setup = """
import json, sys
from alembic import command
from alembic.config import Config
from app.db.session import SessionLocal, engine
from app.domains.users.schemas import CreateUserCommand
from app.domains.users.service import UserService
try:
    account = CreateUserCommand(**json.load(sys.stdin), display_name="KitchenERP 管理員", role="admin")
    command.upgrade(Config("alembic.ini"), "head")
    with SessionLocal() as session:
        UserService(session).create_user(account)
except Exception as error:
    print(type(error).__name__, file=sys.stderr)
    raise SystemExit(1) from None
finally:
    engine.dispose()
"""
            with (self.logs / "setup.log").open("wb") as log:
                result = subprocess.run([sys.executable, "-B", "-X", "utf8", "-c", setup],
                                        cwd=BACKEND, env=self.app_env(), timeout=120,
                                        input=json.dumps(account).encode(), stdout=log, stderr=subprocess.STDOUT)
            expect(result.returncode == 0, "Schema or administrator initialization failed. See protected setup.log.")
        finally:
            self.pg_stop()
        transfer = self.root / "web-transfer"
        transfer.mkdir()
        for folder in ("history", "inbox", "generations"):
            (transfer / folder).mkdir()
        write_json(transfer / "state.json", {
            "database": DATABASE, "media": "base", "jwt_secret": secrets.token_urlsafe(48),
            "pending": None, "protected": None,
        })
        write_json(transfer / "config.json", {
            "label": os.environ.get("COMPUTERNAME", "KitchenERP"),
        })
        self.data["ready"] = True
        write_json(self.config, self.data)
        print("DATABASE_INITIALIZED=PASS")

    def request(self, path, token=None):
        headers = {"X-Instance": token} if token else {}
        try:
            with HTTP.open(urllib.request.Request(self.origin + path, headers=headers), timeout=2) as response:
                return response.status == 200
        except (OSError, urllib.error.URLError):
            return False

    def run_id(self):
        if not self.run_file.exists():
            return None
        expect(direct(self.run_file), "Invalid runtime control file.")
        token = json.loads(self.run_file.read_text("utf-8"))["run_id"]
        expect(re.fullmatch("[a-f0-9]{64}", token), "Invalid runtime control identity.")
        return token

    def stop_signal(self, token):
        return self.root / ("stop-" + token)

    def start(self, no_browser):
        token = self.run_id()
        if token and self.request("/_native/instance", token):
            expect(self.request("/api/v1/ready"), "The existing instance is not ready.")
            print("ALREADY_RUNNING " + self.origin)
        else:
            expect(available(self.data["web_port"]), "The HTTP port is already occupied.")
            expect((SOURCE / "frontend" / "dist" / "index.html").is_file(), "Build the frontend dist before starting.")
            self.pg_start()
            self.verify_owner()
            token = secrets.token_hex(32)
            write_json(self.run_file, {"run_id": token})
            env = self.app_env() | {
                "KITCHENERP_NATIVE_PORT": str(self.data["web_port"]), "KITCHENERP_NATIVE_RUN": token,
                "KITCHENERP_NATIVE_STOP": str(self.stop_signal(token)),
            }
            with (self.logs / "backend.log").open("ab") as log:
                backend = subprocess.Popen(
                    [sys.executable, "-I", "-B", str(Path(__file__).with_name("server.py"))],
                    cwd=BACKEND, env=env, stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT,
                    creationflags=subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP,
                )
            deadline = time.monotonic() + 35
            while backend.poll() is None and time.monotonic() < deadline:
                if (self.request("/_native/instance", token)
                        and self.request("/api/v1/health") and self.request("/api/v1/ready")):
                    break
                time.sleep(0.25)
            else:
                self.stop_signal(token).touch(exist_ok=True)
                backend.wait(timeout=35)
                self.pg_stop()
                raise NativeError("This backend did not become ready. See protected backend.log.")
            print("HEALTH_READY=PASS " + self.origin)
        if not no_browser:
            webbrowser.open(self.origin)

    def stop(self):
        token = self.run_id()
        if token and self.request("/_native/instance", token):
            signal = self.stop_signal(token)
            signal.touch(exist_ok=True)
            deadline = time.monotonic() + 40
            while not signal.with_suffix(".done").is_file() or not available(self.data["web_port"]):
                expect(time.monotonic() < deadline, "Backend did not confirm a graceful stop; database retained.")
                time.sleep(0.25)
        else:
            expect(available(self.data["web_port"]), "This backend cannot be identified; database retained.")
        self.pg_stop()
        if token:
            signal = self.stop_signal(token)
            signal.unlink(missing_ok=True)
            signal.with_suffix(".done").unlink(missing_ok=True)
            self.run_file.unlink(missing_ok=True)
        print("WINDOWS_NATIVE_STOP=PASS")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--instance", type=Path, default=DEFAULT_HOME)
    sub = parser.add_subparsers(dest="action", required=True)
    init = sub.add_parser("initialize")
    init.add_argument("--pg-bin", type=Path, default=Path(r"C:\Program Files\PostgreSQL\17\bin"))
    init.add_argument("--pg-port", type=int, default=55436)
    init.add_argument("--web-port", type=int, default=8176)
    init.add_argument("--admin-json-stdin", action="store_true")
    sub.add_parser("start").add_argument("--no-browser", action="store_true")
    sub.add_parser("stop")
    args = parser.parse_args()
    instance = Instance(args.instance)
    try:
        if args.action == "initialize":
            instance.setup(args)
        else:
            instance.load()
            with exclusive(instance.root / "control.lock"):
                if args.action == "start":
                    instance.start(args.no_browser)
                else:
                    instance.stop()
    except NativeError as error:
        print(str(error), file=sys.stderr)
        return 1
    except (OSError, ValueError, psycopg.Error, subprocess.SubprocessError) as error:
        print(f"Windows native management stopped: {type(error).__name__}. See the protected instance logs.", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
