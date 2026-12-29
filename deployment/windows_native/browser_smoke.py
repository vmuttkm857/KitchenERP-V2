"""Browser smoke with the isolated, synthetic Windows instance from acceptance.py."""

import json
import os
from pathlib import Path
import secrets
import subprocess
import sys
import tempfile
import time
import urllib.request

from websockets.sync.client import connect

ORIGINAL_ARGS = tuple(sys.argv)
from native_acceptance import API, BASE_DATE, master, recipe, require, running, sign_in, timedelta, WEB_PORT
from manage import BACKEND, Instance

CHROME = Path(r"C:\Program Files\Google\Chrome\Application\chrome.exe")
ORIGIN = f"http://127.0.0.1:{WEB_PORT}"
HTTP = urllib.request.build_opener(urllib.request.ProxyHandler({}))


class Page:
    def __init__(self, websocket):
        self.websocket = websocket
        self.sequence = 0

    def call(self, method, **params):
        self.sequence += 1
        self.websocket.send(json.dumps({"id": self.sequence, "method": method, "params": params}))
        while True:
            response = json.loads(self.websocket.recv(timeout=10))
            if response.get("id") == self.sequence:
                require("error" not in response, f"Chrome operation failed: {method}")
                return response["result"]

    def js(self, source):
        result = self.call("Runtime.evaluate", expression=source, returnByValue=True)
        require("exceptionDetails" not in result, "Browser check could not evaluate its predicate")
        return result.get("result", {}).get("value")

    def wait(self, source, label):
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline:
            if self.js(source):
                return
            time.sleep(0.15)
        raise RuntimeError("Browser check timed out: " + label)


def seed(api, account):
    sign_in(api, account)
    ingredient, dish, category = master(api)
    recipe(api, ingredient, dish, 100)
    first = BASE_DATE + timedelta(days=7)
    last = first + timedelta(days=3)
    name = "合成四日瀏覽器驗收-" + secrets.token_hex(3)
    menu = api.call("/menus", "POST", {"name": name, "start_date": str(first), "end_date": str(last),
                                     "category_id": category}, 201)
    base = "/menus/" + menu["id"]
    meal = api.call(base + "/meal-types", "POST", {"name": "合成餐別", "sort_order": 1}, 201)["id"]
    for days in range(4):
        path = f"{base}/meal-slots/{meal}/{first + timedelta(days=days)}"
        slot = api.call(path)
        api.call(path, "PUT", {"expected_slot_fingerprint": slot["slot_fingerprint"], "dishes": [
            {"dish_id": dish["id"], "diner_count": 10, "sort_order": 1}
        ]})
    api.call("/order-adjustments", "POST", {"criteria": {"menu_ids": [menu["id"]]}}, 201)
    return name


def chrome_check(root, account, menu_name):
    profile = Path(tempfile.mkdtemp(prefix="chrome-smoke-", dir=root))
    chrome = subprocess.Popen([str(CHROME), "--headless=new", "--no-first-run", "--no-default-browser-check",
                               "--remote-debugging-port=0", f"--user-data-dir={profile}", "about:blank"],
                              stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        portfile = profile / "DevToolsActivePort"
        deadline = time.monotonic() + 15
        while not portfile.exists() and time.monotonic() < deadline and chrome.poll() is None:
            time.sleep(0.1)
        require(portfile.exists(), "Isolated headless Chrome did not start")
        port = int(portfile.read_text().splitlines()[0])
        with HTTP.open(f"http://127.0.0.1:{port}/json/list", timeout=3) as response:
            pages = json.load(response)
        url = next(tab["webSocketDebuggerUrl"] for tab in pages if tab["type"] == "page")
        with connect(url, open_timeout=4) as socket:
            page = Page(socket)
            page.call("Page.navigate", url=ORIGIN)
            page.wait("""document.querySelector('input[autocomplete="username"]')!==null""", "login form")
            for selector, value in (("input[autocomplete='username']", account["username"]),
                                    ("input[autocomplete='current-password']", account["password"])):
                page.js(f"""(()=>{{const el=document.querySelector({json.dumps(selector)});
                    Object.getOwnPropertyDescriptor(HTMLInputElement.prototype,'value').set.call(el,{json.dumps(value)});
                    el.dispatchEvent(new Event('input',{{bubbles:true}})); }})()""")
            page.js("""document.querySelector('button[type="submit"]').click()""")
            page.wait("""[...document.querySelectorAll('nav button')].some(b=>b.textContent.trim()==='叫貨調整')""", "login")
            page.js("""[...document.querySelectorAll('nav button')].find(b=>b.textContent.trim()==='叫貨調整').click()""")
            row = f"[...document.querySelectorAll('tr')].find(r=>r.textContent.includes({json.dumps(menu_name)}))"
            page.wait(f"Boolean({row})", "synthetic ordering sheet")
            page.js(f"""[...({row}).querySelectorAll('button')].find(b=>b.textContent.trim()==='開啟').click()""")
            page.wait("""document.querySelectorAll('.matrix-date-heading').length===4""", "four dates in overview")
            page.js("""document.querySelector('[aria-label^="放大編輯"]').click()""")
            page.wait("""document.querySelector('.ordering-adjustment-matrix.is-focused')?.dataset.visibleDays==='3'""", "three-day view")
            page.js("""(()=>{const s=[...document.querySelectorAll('select')].find(s=>s.value==='three-day');
                s.value='day';s.dispatchEvent(new Event('change',{bubbles:true}));})()""")
            page.wait("""document.querySelector('.ordering-adjustment-matrix.is-focused')?.dataset.visibleDays==='1'""", "single-day view")
            page.js("""[...document.querySelectorAll('button')].find(b=>b.textContent.includes('返回整週總覽')).click()""")
            page.wait("""document.querySelectorAll('.matrix-date-heading').length===4 &&
                          !document.querySelector('.ordering-adjustment-matrix.is-focused')""", "return to overview")
            page.call("Page.close")
    finally:
        if chrome.poll() is None:
            chrome.terminate()
        chrome.wait(timeout=10)


def main():
    root = Path(os.environ["KITCHENERP_WINDOWS_INSTANCE"])
    instance = Instance(root)
    instance.load()
    account_file = root / "preview-login.json"
    if "--existing" in ORIGINAL_ARGS:
        account = json.loads(account_file.read_text("utf-8"))
        chrome_check(root, account, seed(API(WEB_PORT), account))
        print("CHROME_REAL_API_ORDERING_WEEK_THREE_DAY_SINGLE_DAY=PASS")
        return
    account = {"username": "browser_" + secrets.token_hex(5), "password": secrets.token_urlsafe(24)}
    with running() as api:
        instance.verify_cluster()
        instance.verify_owner()
        bootstrap = """
import json, sys
from app.db.session import SessionLocal
from app.domains.users.schemas import CreateUserCommand
from app.domains.users.service import UserService
with SessionLocal() as session:
    UserService(session).create_user(CreateUserCommand(**json.load(sys.stdin), display_name="合成預覽", role="admin"))
"""
        subprocess.run([sys.executable, "-B", "-X", "utf8", "-c", bootstrap], cwd=BACKEND,
                       env=instance.app_env(), input=json.dumps(account).encode(), check=True, timeout=15)
        chrome_check(root, account, seed(api, account))
    print("CHROME_REAL_API_ORDERING_WEEK_THREE_DAY_SINGLE_DAY=PASS")


if __name__ == "__main__":
    main()
