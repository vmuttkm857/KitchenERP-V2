"""Desktop smoke test. Always create a disposable copy and use synthetic data."""

import argparse
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
import ctypes
import hashlib
from datetime import date, timedelta
from decimal import Decimal
import io
import json
import os
from pathlib import Path
import secrets
import shutil
import socket
import subprocess
import sys
import tempfile
import time
from http.cookiejar import CookieJar
from urllib.error import HTTPError, URLError
from urllib.request import HTTPRedirectHandler, HTTPCookieProcessor, ProxyHandler, Request, build_opener
import uuid


TAG = "P2-" + uuid.uuid4().hex[:10]
BASE_DATE = date(2026, 12, 21)
TOOLS = Path(__file__).resolve().parent


def require(condition, message):
    if not condition:
        raise ValueError(message)


def record(message):
    print(message, flush=True)


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


class API:
    def __init__(self, port):
        self.origin = f"http://127.0.0.1:{port}"
        self.token = ""
        self.cookies = CookieJar()
        self.opener = build_opener(ProxyHandler({}), NoRedirect(), HTTPCookieProcessor(self.cookies))

    def send(self, path, method, data=None, content_type=None):
        require(path.startswith("/") and not path.startswith("//"), "Absolute local path required")
        headers = {"Origin": self.origin, "Sec-Fetch-Site": "same-origin"}
        if self.token:
            headers["Authorization"] = "Bearer " + self.token
        if content_type:
            headers["Content-Type"] = content_type
        request = Request(self.origin + path, data=data, headers=headers, method=method)
        try:
            with self.opener.open(request, timeout=20) as response:
                return response.status, response.read()
        except HTTPError as error:
            return error.code, b""

    def fetch(self, path):
        status, body = self.send(path, "GET")
        require(status == 200, f"GET {path}: HTTP {status}")
        return body

    def code(self, path, method, value=None):
        return self.send("/api/v1" + path, method, json.dumps(value).encode(), "application/json")[0]

    def call(self, path, method="GET", value=None, expected=200):
        data = json.dumps(value).encode() if value is not None else None
        status, body = self.send("/api/v1" + path, method, data, "application/json" if data is not None else None)
        require(status == expected, f"{method} {path}: HTTP {status}, expected {expected}")
        return json.loads(body) if body else None

    def upload(self, path, name, data, content_type):
        boundary = uuid.uuid4().hex
        body = (f'--{boundary}\r\nContent-Disposition: form-data; name="file"; filename="{name}"\r\n'
                f"Content-Type: {content_type}\r\n\r\n").encode("ascii")
        body += data + f"\r\n--{boundary}--\r\n".encode("ascii")
        status, payload = self.send("/api/v1" + path, "POST", body, "multipart/form-data; boundary=" + boundary)
        require(status == 200, f"Image upload HTTP {status}")
        return json.loads(payload)


def unused_ports():
    with socket.socket() as first, socket.socket() as second:
        for port in (first, second):
            port.bind(("127.0.0.1", 0))
            port.listen()
        with socket.create_connection(first.getsockname(), timeout=2):
            pass
        return first.getsockname()[1], second.getsockname()[1]


def seed(root):
    # Invoked only in a brand new disposable copy using its own packaged Python.
    sys.path.insert(0, str(root / "app"))
    from portable_common import APP, BACKEND, DATA, app_env, check_loopback, check_port_available, check_storage, ports, require_package
    from portable_db import prepare_database, prepare_identity, ready_connection, start_postgres, stop_postgres
    from portable_launcher import instance_lock

    require(not DATA.exists() and root.parent.name.startswith("phase2-acceptance-"), "Synthetic initialization requires a brand new test copy")
    account = sys.stdin.buffer.read()
    require_package(starting=True)
    check_storage()
    check_loopback()
    pg_port, web_port = ports()
    for port in (pg_port, web_port):
        check_port_available(port)
    with instance_lock() as acquired:
        require(acquired, "Test database lock unavailable")
        identity = prepare_identity()
        postgres = start_postgres(pg_port)
        try:
            with closing(ready_connection(postgres, identity, lambda: None)) as connection:
                prepare_database(connection, identity, pg_port)
            record("POSTGRES_IDENTITY_AND_5432_ISOLATION=PASS")
            env = app_env(identity, pg_port, web_port)
            setup = """
import json
import sys
sys.path.insert(0, sys.argv[1])
from alembic import command
from alembic.config import Config
from app.db.session import SessionLocal, engine
from app.domains.users.schemas import CreateUserCommand
from app.domains.users.service import UserService
try:
    command.upgrade(Config("alembic.ini"), "head")
    with SessionLocal() as session:
        UserService(session).create_user(CreateUserCommand(
            **json.load(sys.stdin), display_name="Synthetic Phase 2", role="admin"))
finally:
    engine.dispose()
"""
            child = subprocess.run([sys.executable, "-I", "-B", "-c", setup, str(BACKEND)],
                                   input=account, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                   cwd=BACKEND, env=env, timeout=120)
            require(child.returncode == 0, "Synthetic Alembic upgrade or admin bootstrap failed")
            record("FRESH_SCHEMA_AND_SYNTHETIC_ADMIN=PASS")
        finally:
            stop_postgres(postgres)


def cmdline(script, option):
    # cmd strips the outer quotes with /s. Use fixed names relative to cwd.
    return f'"{os.environ["ComSpec"]}" /d /v:off /s /c "".\\{script.name}" {option}"'


@contextmanager
def running(root, port):
    log = root.parent / f"launch-{root.name}-{time.time_ns()}.log"
    with log.open("xb") as output:
        process = subprocess.Popen(cmdline(root / "啟動 KitchenERP.cmd", "--no-browser"),
                                   cwd=root, stdout=output, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL)
        try:
            deadline = time.monotonic() + 100
            while True:
                require(process.poll() is None and time.monotonic() < deadline, f"Launcher failed or timed out; see {log.name}")
                try:
                    readiness = API(port).call("/ready")
                except (ValueError, URLError, OSError):
                    time.sleep(0.4)
                    continue
                require(readiness["checks"] == {"database": "ok", "schema": "ok"}, "Incorrect readiness checks")
                break
            record("CMD_START_HEALTH_READY=PASS")
            yield API(port)
        finally:
            if process.poll() is None:
                stopped = subprocess.run(cmdline(root / "停止 KitchenERP.cmd", "--no-pause"),
                                         cwd=root, stdin=subprocess.DEVNULL, timeout=70)
                require(stopped.returncode == 0 and process.wait(timeout=70) == 0, "Safe stop was not confirmed")
                record("CMD_SAFE_STOP=PASS")


def sign_in(api, credentials):
    api.token = api.call("/auth/login", "POST", credentials)["access_token"]
    require(api.call("/auth/me")["role"] == "admin", "Unexpected synthetic user role")
    api.token = api.call("/auth/refresh", "POST")["access_token"]
    record("LOGIN_COOKIE_REFRESH=PASS")


def run(package):
    sys.path.insert(0, str(TOOLS))
    from build import ASSET, verify

    require(not ctypes.windll.shell32.IsUserAnAdmin(), "Run acceptance as an ordinary Windows user")
    verify(package)
    pg_port, web_port = unused_ports()
    workspace = Path(tempfile.mkdtemp(prefix="phase2-acceptance-", dir=package.parent))
    print(f"ACCEPTANCE_WORKSPACE={workspace}", flush=True)
    root = workspace / "instance"
    shutil.copytree(package, root)
    (root / "config/portable.json").write_text(json.dumps({"postgres_port": pg_port, "backend_port": web_port}), encoding="utf-8")
    credentials = {"username": "synthetic_phase2", "password": secrets.token_urlsafe(30)}
    python = root / "runtime/python/python.exe"
    subprocess.run([str(python), "-I", "-B", "-X", "utf8", str(Path(__file__).resolve()), "_seed", str(root)],
                   input=json.dumps(credentials).encode(), check=True, timeout=200)
    with running(root, web_port) as api:
        require(api.call("/health")["status"] == "ok", "Failed health response")
        paths = ASSET.findall(api.fetch("/").decode("utf-8"))
        require(paths and all(api.fetch(path) for path in paths), "Missing frontend assets")
        record("FRONTEND_ASSETS=PASS")
        sign_in(api, credentials)
        ingredient, dish, category_id = master(api)
        recipe(api, ingredient, dish, 100)
        current, slot = menu(api, BASE_DATE, category_id, dish, "合成樣本", multiday=False)
        record("MENU_RECIPE=PASS")
        criteria, result = requirements(api, current, ingredient["id"], 1)
        record("REQUIREMENTS=PASS")
        order_source, _ = menu(api, BASE_DATE + timedelta(days=2), category_id, dish, "合成叫貨來源", multiday=False)
        ordering_reuse(api, web_port, order_source, ingredient, dish, category_id)
        record("ORDER_ADJUSTMENT_REUSE_AND_CONFLICT=PASS")
        purchase_id = purchase(api, criteria, result)
        record("PURCHASE=PASS")
        image_endpoint, image_hash = images(api, dish)
        exports(api, current, purchase_id, BASE_DATE)
        record("ATTACHMENT_XLSX_PDF_DOCX=PASS")
    with running(root, web_port) as api:
        sign_in(api, credentials)
        require(api.call(slot)["dishes"][0]["dish_id"] == dish["id"], "Menu did not survive restart")
        require(api.call("/purchases/" + purchase_id)["status"] == "confirmed", "Purchase did not survive restart")
        require(hashlib.sha256(api.fetch("/api/v1" + image_endpoint)).hexdigest() == image_hash, "Image did not survive restart")
        record("RESTART_PERSISTENCE=PASS")
    backup = root / "app/portable_backup.py"
    subprocess.run([str(python), "-I", "-B", str(backup), "backup"], check=True, timeout=180)
    archives = list((root / "backups").rglob("*.zip"))
    require(len(archives) == 1, "Expected one test backup")
    subprocess.run([str(python), "-I", "-B", str(backup), "restore", str(archives[0])], check=True, timeout=250)
    restores = list((root / "restores").glob("KitchenERP-Restored-*"))
    require(len(restores) == 1 and (restores[0] / "restore-verification.json").is_file(),
            "Independent restore verification missing")
    restored = restores[0]
    port = json.loads((restored / "config/portable.json").read_bytes())["backend_port"]
    with running(restored, port) as api:
        sign_in(api, credentials)
        require(api.call(slot)["dishes"][0]["dish_id"] == dish["id"], "Restored menu differs")
        require(api.call("/purchases/" + purchase_id)["status"] == "confirmed", "Restored purchase differs")
        require(hashlib.sha256(api.fetch("/api/v1" + image_endpoint)).hexdigest() == image_hash, "Restored image differs")
    record("BACKUP_RESTORE_AND_LOGIN=PASS")
    record("PORTABLE_SYNTHETIC_ACCEPTANCE=PASS")


def master(api):
    categories = {kind: api.call("/categories/" + kind, "POST", {"name": TAG + " 測試"}, 201)
                  for kind in ("ingredient", "dish", "menu")}
    supplier = api.call("/suppliers", "POST", {"code": TAG, "name": TAG + " 供應商"}, 201)
    api.call("/suppliers/" + supplier["id"], "PATCH", {"name": TAG + " 供應商更新"})
    ingredient = api.call("/ingredients", "POST", {
        "code": TAG, "name": TAG + " 雞肉", "category_id": categories["ingredient"]["id"], "unit": "kg",
        "current_price": "100", "primary_supplier_id": supplier["id"], "purchase_unit": "kg",
    }, 201)
    ipath = "/ingredients/" + ingredient["id"]
    api.call(ipath, "PATCH", {"current_price": "120"})
    require(Decimal(api.call(ipath)["current_price"]) == 120, "Ingredient price update missing")
    require(api.call("/suppliers/" + supplier["id"])["name"].endswith("更新"), "Supplier update missing")
    dish = api.call("/dishes", "POST", {"code": TAG, "name": TAG + " 蒸雞", "category_id": categories["dish"]["id"]}, 201)
    api.call("/dishes/" + dish["id"], "PATCH", {"notes": "合成驗收"})
    require(api.call("/dishes/" + dish["id"])["notes"] == "合成驗收", "Dish update missing")
    return ingredient, dish, categories["menu"]["id"]

def recipe(api, ingredient, dish, grams):
    endpoint = f"/dishes/{dish['id']}/recipe"
    api.call(endpoint, "PUT", {"items": [{
        "ingredient_id": ingredient["id"], "quantity": str(grams), "unit": "g", "loss_rate": "0", "sort_order": 1,
    }]})
    require(Decimal(api.call(endpoint)["items"][0]["quantity"]) == grams, "Recipe write/read differs")

def menu(api, start, category_id, dish, label, other=None, multiday=True):
    end = start + timedelta(days=1) if multiday else start
    value = api.call("/menus", "POST", {"name": TAG + label, "start_date": str(start),
                     "end_date": str(end), "category_id": category_id}, 201)
    root = "/menus/" + value["id"]
    meal_ids = [api.call(root + "/meal-types", "POST", {"name": name, "sort_order": index}, 201)["id"]
                for index, name in enumerate(("午餐", "晚餐") if multiday else ("午餐",), 1)]
    first_slot = None
    for day, servings in ((start, 10), (end, 20)) if multiday else ((start, 10),):
        for index, meal in enumerate(meal_ids):
            slot = f"{root}/meal-slots/{meal}/{day}"
            empty = api.call(slot)
            dishes = [{"dish_id": dish["id"], "diner_count": servings + index, "sort_order": 1}]
            if other:
                dishes.append({"dish_id": other["id"], "diner_count": 10, "sort_order": 2})
            payload = {"expected_slot_fingerprint": empty["slot_fingerprint"], "dishes": dishes}
            api.call(slot, "PUT", payload)
            require(api.call(slot)["dishes"][0]["dish_id"] == dish["id"], "Saved menu slot differs")
            if first_slot is None:
                first_slot = slot
                require(api.code(slot, "PUT", payload) == 409, "Obsolete meal edit did not conflict")
    return value, first_slot

def requirements(api, value, ingredient_id, expected, selected_date=None):
    criteria = {"menu_ids": [value["id"]]}
    if selected_date is not None:
        criteria["selected_dates"] = [selected_date]
    result = api.call("/requirements/calculate", "POST", criteria)
    rows = [row for row in result["rows"] if row["ingredient_id"] == ingredient_id]
    require(len(rows) == 1, "Expected exactly one requirement row for the synthetic ingredient ID")
    row = rows[0]
    require(Decimal(row["requirement_quantity"]) == Decimal(expected) and row["requirement_unit"] == "kg",
            f"Known requirement total differs from {expected} kg")
    if selected_date is None:
        api.call("/kitchen-operations/calculate", "POST", {"menu_id": value["id"]})
    return criteria, result

def purchase(api, criteria, result):
    body = {"criteria": criteria, "expected_result_fingerprint": result["result_fingerprint"]}
    snap = api.call("/requirement-snapshots", "POST", body, 201)
    path = "/requirement-snapshots/" + snap["id"]
    item = snap["items"][0]
    api.call(f"{path}/items/{item['id']}", "PATCH", {"adjusted_quantity": "7", "purchase_unit": "kg"})
    result = api.call("/purchases", "POST", {"snapshot_id": snap["id"], "notes": "合成驗收"}, 201)
    require(api.call(path)["locked"], "Purchase did not lock the snapshot")
    require(api.code(f"{path}/items/{item['id']}", "PATCH", {"adjusted_quantity": "8"}) == 409,
            "Locked snapshot accepted editing")
    result = api.call("/purchases/" + result["id"] + "/confirm", "POST")
    require(result["status"] == "confirmed", "Purchase confirmation failed")
    revision = {**body, "base_snapshot_id": snap["id"], "revision_intent_id": str(uuid.uuid4())}
    endpoint = "/requirement-snapshots/new-revision"
    r2 = api.call(endpoint, "POST", revision, 201)
    replay = api.call(endpoint, "POST", revision)
    require(r2["revision"] == 2 and r2["id"] == replay["id"] and api.call(path)["locked"],
            "Snapshot revision or idempotent replay differs")
    return result["id"]

def ordering_reuse(api, port, previous_menu, ingredient, dish, category):
    previous = api.call("/order-adjustments", "POST", {"criteria": {"menu_ids": [previous_menu["id"]]}}, 201)
    path = "/order-adjustments/" + previous["id"]
    previous = api.call(path + "/lines", "PATCH", {"lock_version": previous["lock_version"],
        "lines": [{"id": line["id"], "adjusted_quantity": "2"} for line in previous["lines"]]})
    previous = api.call(path + "/confirm", "POST", {"lock_version": previous["lock_version"]})
    other = api.call("/dishes", "POST", {"code": TAG + "-B", "name": TAG + " 配菜"}, 201)
    recipe(api, ingredient, other, 200)
    current_menu, _ = menu(api, BASE_DATE + timedelta(days=7), category, dish, " 本期叫貨", other, False)
    current = api.call("/order-adjustments", "POST", {"criteria": {"menu_ids": [current_menu["id"]]}}, 201)
    path = "/order-adjustments/" + current["id"]
    payload = {"previous_sheet_id": previous["id"], "current_lock_version": current["lock_version"],
               "previous_lock_version": previous["lock_version"],
               "menu_pairs": [{"previous_menu_id": previous_menu["id"], "current_menu_id": current_menu["id"]}]}
    preview = api.call(path + "/reuse-preview", "POST", payload)
    payload["selected_current_line_ids"] = [line["current_line_id"] for line in preview["lines"]
                                            if line["status"] == "safe_to_reuse"]
    require(payload["selected_current_line_ids"], "No reusable line from the matching dish")
    saved = api.call(path + "/reuse", "POST", payload)
    review = next(item for item in saved["reuse_reviews"] if item["status"] == "pending")
    require(review["applicable"], "Orange review is not applicable")
    check = path + f"/reuse-reviews/{review['id']}/check"
    def attempt(_):
        another = API(port)
        another.token = api.token
        return another.code(check, "POST", {"lock_version": saved["lock_version"]})
    with ThreadPoolExecutor(max_workers=2) as pool:
        require(sorted(pool.map(attempt, range(2))) == [200, 409], "Concurrent stale review updates did not conflict")
    require(any(item["id"] == review["id"] and item["status"] == "checked"
                for item in api.call(path)["reuse_reviews"]), "Review status did not persist")

def images(api, dish):
    from PIL import Image
    profile = f"/dishes/{dish['id']}/production-profile"
    api.call(profile, "POST", {"max_batch_size": 100}, 201)
    image = io.BytesIO()
    Image.new("RGB", (12, 12), (40, 100, 60)).save(image, "PNG")
    endpoint = profile + "/image"
    require(api.upload(endpoint, "dish.png", image.getvalue(), "image/png")["has_image"], "Upload did not attach image")
    payload = api.fetch("/api/v1" + endpoint)
    with Image.open(io.BytesIO(payload)) as decoded:
        require(decoded.size == (12, 12), "Returned image did not decode")
    return endpoint, hashlib.sha256(payload).hexdigest()

def exports(api, value, purchase_id, day):
    from docx import Document
    from openpyxl import load_workbook
    xlsx = api.fetch(f"/api/v1/exports/menus/{value['id']}/grid/xlsx")
    workbook = load_workbook(io.BytesIO(xlsx))
    require(any("蒸雞" in str(cell.value) for sheet in workbook for row in sheet.rows for cell in row),
            "Chinese synthetic dish missing in XLSX")
    pdf = api.fetch(f"/api/v1/exports/menus/{value['id']}/grid/pdf")
    require(pdf.startswith(b"%PDF-") and b"%%EOF" in pdf[-1024:], "Invalid menu PDF")
    if purchase_id:
        require(api.fetch(f"/api/v1/exports/purchases/{purchase_id}/pdf").startswith(b"%PDF-"), "Invalid purchase PDF")
    if day:
        docx = api.fetch(f"/api/v1/postpartum/change-sheet/daily.docx?target_date={day}")
        require(bool(Document(io.BytesIO(docx)).tables), "DOCX report has no table")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=("run", "_seed"))
    parser.add_argument("package", type=Path)
    args = parser.parse_args()
    try:
        (run if args.mode == "run" else seed)(args.package.resolve(strict=True))
    except (ValueError, OSError, subprocess.SubprocessError) as exc:
        message = str(exc) if isinstance(exc, ValueError) else type(exc).__name__
        if getattr(exc, "winerror", None) == 10013:
            message = "Windows loopback permission denied (10013)"
        raise SystemExit(f"PORTABLE_SYNTHETIC_ACCEPTANCE=STOP; {message}") from None
    except Exception as exc:
        # Unhandled driver exceptions can contain connection information.
        detail = str(exc) if type(exc).__name__ == "PortableError" else type(exc).__name__
        raise SystemExit(f"PORTABLE_SYNTHETIC_ACCEPTANCE=STOP; {detail}") from None
