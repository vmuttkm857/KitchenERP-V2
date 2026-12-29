"""Exercise the native entry points with a fresh synthetic Windows instance."""

from contextlib import contextmanager
from datetime import timedelta
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import subprocess
import sys

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "portable"))
from acceptance import (
    API, BASE_DATE, exports, images, master, menu, ordering_reuse, purchase,
    recipe, record, require, requirements, sign_in,
)

os.environ["KITCHENERP_WINDOWS_INSTANCE"] = str(Path(sys.argv[1]).absolute())
instance_config = Path(os.environ["KITCHENERP_WINDOWS_INSTANCE"]) / "instance.json"
WEB_PORT = json.loads(instance_config.read_text("utf-8"))["web_port"] if instance_config.is_file() else 8176
MANAGE = [sys.executable, "-I", "-B", str(HERE / "manage.py")]


def cmd(name, *args):
    command = '""' + str(HERE / name) + '"' + (" " + " ".join(args) if args else "") + '"'
    subprocess.run(f'"{os.environ["ComSpec"]}" /d /s /c {command}', check=True, timeout=110)


@contextmanager
def running():
    cmd("啟動 KitchenERP.cmd", "--no-browser")
    try:
        yield API(WEB_PORT)
    finally:
        cmd("停止 KitchenERP.cmd")


def main():
    account = {"username": "native_acceptance", "password": secrets.token_urlsafe(24)}
    subprocess.run([*MANAGE, "initialize", "--admin-json-stdin"],
                   input=json.dumps(account).encode(), check=True, timeout=240)
    record("ISOLATED_DATABASE_AND_MIGRATIONS=PASS")
    with running() as api:
        cmd("啟動 KitchenERP.cmd", "--no-browser")
        require(api.call("/ready")["checks"] == {"database": "ok", "schema": "ok"}, "Readiness failed")
        require(api.call("/health")["status"] == "ok", "Health failed")
        paths = re.findall(r'["\x27](/assets/[^"\x27]+)', api.fetch("/").decode("utf-8"))
        require(len(paths) >= 2 and all(api.fetch(path) for path in paths), "Compiled assets missing")
        require(api.send("/api/v1/auth/login", "POST", b"{}", "application/json")[0] != 200, "Invalid login accepted")
        sign_in(api, account)
        ingredient, dish, category = master(api)
        recipe(api, ingredient, dish, 100)
        current, slot = menu(api, BASE_DATE, category, dish, "合成菜單", multiday=False)
        criteria, result = requirements(api, current, ingredient["id"], 1)
        source, _ = menu(api, BASE_DATE + timedelta(days=2), category, dish, "合成叫貨", multiday=False)
        ordering_reuse(api, WEB_PORT, source, ingredient, dish, category)
        purchase_id = purchase(api, criteria, result)
        endpoint, checksum = images(api, dish)
        exports(api, current, purchase_id, BASE_DATE)
        record("SYNTHETIC_MENU_ORDERING_PURCHASE_IMAGE_AND_DOCUMENT_EXPORTS=PASS")
    with running() as api:
        sign_in(api, account)
        require(api.call(slot)["dishes"][0]["dish_id"] == dish["id"], "Menu did not persist")
        require(api.call("/purchases/" + purchase_id)["status"] == "confirmed", "Purchase did not persist")
        require(hashlib.sha256(api.fetch("/api/v1" + endpoint)).hexdigest() == checksum, "Image did not persist")
    record("CMD_START_STOP_RESTART_PERSISTENCE=PASS")


if __name__ == "__main__":
    main()
