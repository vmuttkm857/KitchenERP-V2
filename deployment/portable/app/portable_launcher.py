
"""Own a single Portable process tree and coordinate graceful shutdown via its local lock."""

import argparse
from contextlib import contextmanager
import json
import msvcrt
import os
from pathlib import Path
import secrets
import subprocess
import sys
import time
import urllib.error
import urllib.request
import uuid

sys.path.insert(0, str(Path(__file__).resolve().parent))
from portable_common import (
    APP, BACKEND, CLUSTER, DATA, LOGS, PYTHON, RUN_STATUS, STOP_REQUEST,
    PortableError, app_env, check_loopback, check_port_available, check_storage, origin, ports,
    read_json, require_package, windows_error, write_json,
)
try:
    from portable_db import clean_shutdown, prepare_database, prepare_identity, ready_connection, start_postgres, stop_postgres
except ImportError:
    if __name__ != "__main__":
        raise
    print("內附執行環境不完整，請重新複製完整的 KitchenERP 資料夾。", file=sys.stderr)
    raise SystemExit(1) from None


@contextmanager
def instance_lock():
    path = DATA / "instance.lock"
    if path.is_symlink() or path.is_junction():
        raise PortableError("執行鎖指向其他位置。請使用一般資料夾。")
    with path.open("a+b") as handle:
        handle.seek(0)
        try:
            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        except OSError:
            yield False
        else:
            try:
                yield True
            finally:
                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)


def pending_stop(run_id):
    try:
        return read_json(STOP_REQUEST)["run_id"] == run_id
    except FileNotFoundError:
        return False


def ensure_running(run_id):
    if pending_stop(run_id):
        raise KeyboardInterrupt


def spawn_backend(environment, nonce):
    with (LOGS / "backend.log").open("ab", buffering=0) as handle:
        process = subprocess.Popen(
            [PYTHON, "-I", "-B", "-u", APP / "portable_backend.py"],
            cwd=BACKEND, env=environment, stdin=subprocess.PIPE, stdout=handle,
            stderr=subprocess.STDOUT, creationflags=subprocess.CREATE_NO_WINDOW,
        )
    return process


class LocalHealthRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


HTTP = urllib.request.build_opener(urllib.request.ProxyHandler({}), LocalHealthRedirect())


def check_backend(process, api_port, run_id, nonce):
    checks = (
        ("/_portable/instance", "instance", "portable"),
        ("/api/v1/health", "status", "ok"),
        ("/api/v1/ready", "status", "ready"),
    )
    deadline = time.monotonic() + 45
    while time.monotonic() < deadline:
        ensure_running(run_id)
        if process.poll() is not None:
            raise PortableError("後端未能啟動。請查看 logs/backend.log。")
        try:
            for path, key, value in checks:
                request = urllib.request.Request(origin(api_port) + path, headers={"X-Portable-Nonce": nonce})
                with HTTP.open(request, timeout=2) as response:
                    if json.load(response).get(key) != value:
                        raise PortableError("本機服務的身分或就緒狀態不符。請查看 logs/backend.log。")
            return
        except OSError:
            time.sleep(0.3)
    raise PortableError("後端或資料庫未在期限內就緒。請查看 logs/backend.log。")


def stop_backend(process):
    if process.stdin is not None:
        try:
            process.stdin.close()
        except BrokenPipeError:
            pass
    try:
        exit_code = process.wait(timeout=40)
    except subprocess.TimeoutExpired:
        raise PortableError("後端仍在處理資料，無法確認已停止。請保持裝置連接並查看 logs/backend.log。") from None
    if exit_code != 0:
        raise PortableError("後端結束時回報錯誤。請查看 logs/backend.log。")


def launch(open_browser):
    with instance_lock() as acquired:
        if not acquired:
            raise PortableError("此資料夾的 KitchenERP 正在執行，或正在備份。請使用原視窗操作。")
        if (DATA / "restore-pending.json").exists():
            raise PortableError("還原尚未完成。請保留資料夾，先查看還原紀錄。")
        if RUN_STATUS.exists() or (CLUSTER / "postmaster.pid").exists():
            raise PortableError("上次停止未確認，請保留裝置與資料。請查看 logs 或使用已驗證備份另開還原副本。")
        if CLUSTER.is_dir() and (CLUSTER / "PG_VERSION").is_file() and not clean_shutdown():
            raise PortableError("資料庫未正常關閉。資料已保留，請查看 logs 並檢查最近的有效備份。")
        check_storage()
        pg_port, api_port = ports()
        check_port_available(pg_port)
        check_port_available(api_port)
        check_loopback()
        run_id = uuid.uuid4().hex
        state = {"run_id": run_id, "launcher_pid": os.getpid(), "phase": "starting"}
        write_json(RUN_STATUS, state)
        postgres = backend = None
        try:
            identity = prepare_identity()
            ensure_running(run_id)
            postgres = start_postgres(pg_port)
            with ready_connection(postgres, identity, lambda: ensure_running(run_id)) as connection:
                prepare_database(connection, identity, pg_port)
            environment = app_env(identity, pg_port, api_port)
            ensure_running(run_id)
            print("正在確認資料庫版本與管理員帳號…", flush=True)
            setup = subprocess.run(
                [PYTHON, "-I", "-B", "-u", APP / "portable_setup.py"],
                cwd=BACKEND, env=environment, check=False,
            )
            if setup.returncode:
                raise PortableError("資料庫升級或管理員初始化未完成。請查看上方訊息。")
            ensure_running(run_id)
            nonce = secrets.token_hex(32)
            backend = spawn_backend(environment, nonce)
            backend.stdin.write(nonce.encode("ascii") + b"\n")
            backend.stdin.flush()
            check_backend(backend, api_port, run_id, nonce)
            url = origin(api_port)
            write_json(RUN_STATUS, {
                **state, "phase": "ready", "postgres_pid": postgres.pid, "backend_pid": backend.pid, "url": url,
            })
            print(f"KitchenERP 已就緒：{url}\n請保持此視窗開啟。使用完畢請雙擊「停止 KitchenERP」。", flush=True)
            if open_browser:
                try:
                    os.startfile(url)
                except OSError:
                    print(f"無法自動開啟預設瀏覽器。請在瀏覽器開啟：{url}", flush=True)
            while not pending_stop(run_id):
                if backend.poll() is not None or postgres.poll() is not None:
                    raise PortableError("背景程序異常結束。請查看 logs，確認停止後再拔除裝置。")
                time.sleep(0.25)
        except KeyboardInterrupt:
            print("\n正在安全停止 KitchenERP…", flush=True)
        finally:
            # Do not shut down PostgreSQL if the backend has not finished draining.
            if backend is not None:
                try:
                    stop_backend(backend)
                except PortableError:
                    if backend.poll() is None:
                        raise
                    if postgres is not None:
                        stop_postgres(postgres)
                    STOP_REQUEST.unlink(missing_ok=True)
                    RUN_STATUS.unlink(missing_ok=True)
                    raise
            if postgres is not None:
                stop_postgres(postgres)
            STOP_REQUEST.unlink(missing_ok=True)
            RUN_STATUS.unlink(missing_ok=True)
        print("後端與資料庫已停止並確認寫入。現在可使用 Windows 安全退出裝置。", flush=True)


def check_stopped():
    if (RUN_STATUS.exists() or (CLUSTER / "postmaster.pid").exists()
            or (CLUSTER.exists() and not clean_shutdown())):
        raise PortableError("尚未確認資料庫已停止，請保持裝置連接並查看 logs。")


def stop():
    with instance_lock() as acquired:
        if acquired:
            check_stopped()
            print("KitchenERP 已停止。現在可使用 Windows 安全退出裝置。")
            return
    deadline = time.monotonic() + 5
    while not RUN_STATUS.exists() and time.monotonic() < deadline:
        time.sleep(0.1)
    try:
        state = read_json(RUN_STATUS)
    except FileNotFoundError:
        with instance_lock() as acquired:
            if acquired:
                check_stopped()
                print("KitchenERP 已停止。現在可使用 Windows 安全退出裝置。")
                return
        raise PortableError("此資料夾正在備份、還原或啟動。請等操作結束，再確認停止狀態。") from None
    write_json(STOP_REQUEST, {"run_id": state["run_id"]})
    print("正在等待後端和資料庫寫入並停止…", flush=True)
    deadline = time.monotonic() + 135
    while time.monotonic() < deadline:
        with instance_lock() as acquired:
            if acquired:
                check_stopped()
                print("後端與資料庫已停止並確認寫入。現在可使用 Windows 安全退出裝置。")
                return
        time.sleep(0.25)
    raise PortableError("停止逾時，請保持裝置連接。若首次設定仍在等候輸入，請回啟動視窗完成設定或按 Ctrl+C。")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("action", choices=["start", "stop"])
    parser.add_argument("--no-browser", action="store_true")
    parser.add_argument("--no-pause", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args()
    try:
        require_package(starting=args.action == "start")
        if args.action == "start":
            launch(open_browser=not args.no_browser)
        else:
            stop()
    except PortableError as exc:
        print(f"KitchenERP：{exc}", file=sys.stderr)
        sys.exit(1)
    except OSError as exc:
        print(f"KitchenERP：{windows_error(exc)}", file=sys.stderr)
        sys.exit(1)
    except Exception as exc:
        print(f"KitchenERP 發生錯誤（{type(exc).__name__}）。請保持裝置連接並查看 logs。",
              file=sys.stderr)
        sys.exit(1)
