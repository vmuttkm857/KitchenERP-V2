
import csv
import ctypes
import json
import os
from pathlib import Path
import re
import shutil
import socket
import subprocess
import sys
import uuid

ROOT = Path(__file__).resolve().parents[1]
APP = ROOT / "app"
BACKEND = APP / "backend"
FRONTEND = APP / "frontend"
CONFIG = ROOT / "config"
DATA = ROOT / "data"
LOGS = ROOT / "logs"
WORK = DATA / "temp"
CLUSTER = DATA / "postgresql"
PRIVATE = DATA / "private"
IDENTITY = PRIVATE / "identity.json"
RUN_STATUS = DATA / "running.json"
STOP_REQUEST = DATA / "stop-request.json"
PG = ROOT / "runtime" / "postgresql" / "bin"
PYTHON = ROOT / "runtime" / "python" / "python.exe"
DB = "kitchenerp_portable"
OWNER = "kitchenerp_portable_owner"
BOOTSTRAP = "kitchenerp_portable_cluster"
LOOPBACK = "127.0.0.1"


class PortableError(RuntimeError):
    pass


def read_json(path):
    return json.loads(path.read_text(encoding="utf-8"))


def write_json(path, content):
    temporary = path.with_name(path.name + "." + uuid.uuid4().hex + ".tmp")
    try:
        with temporary.open("x", encoding="utf-8") as handle:
            json.dump(content, handle, indent=2)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def ports():
    try:
        settings = read_json(CONFIG / "portable.json")
        pg_port = settings["postgres_port"]
        api_port = settings["backend_port"]
    except (OSError, ValueError, KeyError, TypeError):
        raise PortableError("連接埠設定無法讀取。請確認 config/portable.json 存在且格式正確。") from None
    if (any(type(port) is not int or not 1024 <= port <= 65535 or port == 5432
            for port in (pg_port, api_port)) or pg_port == api_port):
        raise PortableError("請在 config/portable.json 指定兩個不同的 1024 到 65535 連接埠，5432 保留給其他資料庫。")
    return pg_port, api_port


def origin(port):
    return f"http://{LOOPBACK}:{port}"


def base_env():
    # Never inherit PG*, DATABASE_URL, .env settings, PYTHONPATH or proxy variables.
    environment = {
        name: os.environ[name] for name in
        ("SystemRoot", "WINDIR", "SystemDrive", "USERPROFILE", "USERNAME", "COMSPEC",
         "PROCESSOR_ARCHITECTURE", "NUMBER_OF_PROCESSORS")
        if name in os.environ
    }
    system32 = Path(os.environ["SystemRoot"]) / "System32"
    environment.update(
        PATH=os.pathsep.join(map(str, (PYTHON.parent, PG, system32))),
        TMP=str(WORK), TEMP=str(WORK), TZ="Asia/Taipei", LC_ALL="C", LANG="C",
        PYTHONUTF8="1",
    )
    return environment


def app_env(identity, db_port, api_port):
    url = f"postgresql+psycopg://{OWNER}:{identity['owner_password']}@{LOOPBACK}:{db_port}/{DB}"
    environment = base_env()
    environment.update(
        APP_ENV="portable", DATABASE_URL=url, JWT_SECRET=identity["jwt_secret"],
        MEDIA_ROOT=str(DATA / "media"),
        CORS_ORIGINS=json.dumps([origin(api_port)]),
        REFRESH_COOKIE_NAME="kitchenerp_portable_" + identity["instance_id"],
        REFRESH_COOKIE_SECURE="false", REFRESH_COOKIE_SAMESITE="strict",
    )
    return environment


def require_ntfs():
    filesystem = ctypes.create_unicode_buffer(32)
    volume = ctypes.create_unicode_buffer(32768)
    kernel = ctypes.windll.kernel32
    if (not kernel.GetVolumePathNameW(str(ROOT), volume, len(volume))
            or not kernel.GetVolumeInformationW(volume.value, None, 0, None, None, None, filesystem, len(filesystem))
            or filesystem.value.upper() != "NTFS"):
        raise PortableError("需要可讀寫的 NTFS 資料夾來保護資料庫及憑證。請檢查裝置格式和存取權限。")


def restrict_to_current_windows_user(path):
    if path.is_symlink() or path.is_junction():
        raise PortableError("資料夾連到其他位置。請使用裝置上的實體資料夾。")
    system32 = Path(os.environ["SystemRoot"]) / "System32"
    identity = subprocess.check_output([system32 / "whoami.exe", "/user", "/fo", "csv", "/nh"])
    sid = next(csv.reader([identity.decode("ascii", errors="replace").strip()]))[-1]
    if not re.fullmatch(r"S-1(?:-\d+)+", sid):
        raise PortableError("無法識別目前 Windows 帳號，不能安全建立憑證目錄。")
    result = subprocess.run(
        [system32 / "icacls.exe", path, "/inheritance:r", "/grant:r",
         f"*{sid}:(OI)(CI)F", "*S-1-5-18:(OI)(CI)F"],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False,
    )
    if result.returncode:
        raise PortableError("無法保護資料夾權限。換電腦後請確認目前帳號有權，或使用可讀取的備份在新資料夾還原。")


def secret_directory():
    require_ntfs()
    PRIVATE.mkdir(exist_ok=True)
    restrict_to_current_windows_user(PRIVATE)


def check_storage():
    # Initialization needs room for the template databases. Leave headroom for WAL on later starts.
    minimum_mib = 128 if CLUSTER.exists() else 256
    if shutil.disk_usage(DATA).free < minimum_mib * 1024 ** 2:
        raise PortableError(f"磁碟可用空間不足。請保留至少 {minimum_mib} MiB，再重新啟動。")
    for directory in (WORK, LOGS):
        probe = directory / (".write-check-" + uuid.uuid4().hex)
        try:
            with probe.open("xb") as file:
                file.write(b"KitchenERP")
            probe.unlink()
        except OSError as error:
            raise windows_error(error) from None


def windows_error(error):
    if getattr(error, "winerror", None) in {19, 112} or error.errno == 28:
        return PortableError("裝置唯讀或磁碟空間不足。請確認可寫入並保留資料。")
    if isinstance(error, PermissionError):
        return PortableError("Windows 拒絕存取。請確認資料夾可寫入、目前帳號擁有存取權，以及執行政策允許。")
    return PortableError("無法讀寫檔案或啟動內附程式。請確認裝置仍連接，並查看 logs 資料夾。")


def check_port_available(port):
    try:
        with socket.socket() as listener:
            listener.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
            listener.bind((LOOPBACK, port))
    except OSError as exc:
        if getattr(exc, "winerror", None) == 10013:
            raise PortableError(f"Windows 拒絕使用本機連接埠 {port}（10013）。請確認執行環境允許回環連線。") from None
        raise PortableError(f"本機連接埠 {port} 無法使用，可能已被占用。請停止衝突程式或調整 config/portable.json。") from None


def check_loopback():
    try:
        with socket.socket() as listener:
            listener.bind((LOOPBACK, 0))
            listener.listen(1)
            with socket.create_connection(listener.getsockname(), timeout=2):
                pass
    except OSError as error:
        code = getattr(error, "winerror", None)
        hint = f"（{code}）" if code is not None else ""
        raise PortableError(f"本機回環連線測試失敗{hint}。請確認 Windows 執行環境允許 127.0.0.1。") from None


def pg_tool(name):
    return PG / (name + ".exe")


def require_package(*, starting):
    require_ntfs()
    if starting and not str(ROOT).isascii():
        # The Windows PostgreSQL build can pass ANSI-encoded install paths into UTF-8 initialization SQL.
        raise PortableError("此版 PostgreSQL 需要英文資料夾路徑。請把整個資料夾放到如 E:\\KitchenERP-Portable 的位置；資料內容仍支援中文。")
    required = (PYTHON, pg_tool("pg_ctl"), pg_tool("pg_controldata"))
    if starting:
        required += (pg_tool("postgres"), pg_tool("initdb"), FRONTEND / "index.html", BACKEND / "alembic.ini")
    for path in required:
        if not path.is_file():
            raise PortableError(f"缺少安裝包檔案：{path.relative_to(ROOT)}。請重新複製完整的 Portable 資料夾。")
    if Path(sys.executable).resolve() != PYTHON:
        raise PortableError("請雙擊此資料夾內的 KitchenERP 啟動或停止入口。")
    for path in (DATA, LOGS, CONFIG, PRIVATE, CLUSTER, WORK, DATA / "media"):
        if path.is_symlink() or path.is_junction():
            raise PortableError(f"資料夾連到其他位置：{path.relative_to(ROOT)}。請使用裝置上的實體資料夾。")
    for path in (DATA, LOGS, WORK, DATA / "media"):
        path.mkdir(exist_ok=True)
