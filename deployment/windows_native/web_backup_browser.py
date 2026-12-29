"""Chrome acceptance using the running Windows-only synthetic backup preview."""

import json
from pathlib import Path
import secrets
import subprocess
import sys
import tempfile
import time
from urllib.request import build_opener, ProxyHandler

from websockets.sync.client import connect

# browser_smoke also uses the isolated native acceptance environment.
sys.argv = [sys.argv[0], sys.argv[1]]
from browser_smoke import CHROME, Page
from native_acceptance import API, WEB_PORT

ROOT = Path(sys.argv[1])
ACCOUNT = json.loads((ROOT / "preview-login.json").read_text("utf-8"))
HTTP = build_opener(ProxyHandler({}))


def click(page, name, selector="document"):
    selector = f"({selector})"
    predicate = f"[...{selector}.querySelectorAll('button')].find(b=>b.textContent.trim()==={json.dumps(name)}&&!b.disabled)"
    page.wait(f"Boolean({predicate})", name)
    page.js(predicate + ".click()")


def value(page, selector, content):
    page.js(f"""(()=>{{const el=document.querySelector({json.dumps(selector)});
      Object.getOwnPropertyDescriptor(HTMLInputElement.prototype,'value').set.call(el,{json.dumps(content)});
      el.dispatchEvent(new Event('input',{{bubbles:true}})); }})()""")


def login(page):
    page.wait("Boolean(document.querySelector('input[autocomplete=username]'))", "login")
    value(page, "input[autocomplete=username]", ACCOUNT["username"])
    value(page, "input[autocomplete=current-password]", ACCOUNT["password"])
    click(page, "登入")
    click(page, "資料備份與還原")
    page.wait("document.querySelector('.data-backups')?.textContent.includes('歷史還原點')", "backup center")


def confirm(page, label):
    page.wait("Boolean(document.querySelector('[role=dialog] input[type=password]'))", "administrator confirmation")
    value(page, "[role=dialog] input[type=password]", ACCOUNT["password"])
    click(page, label, "document.querySelector('[role=dialog]')")


def main():
    api = API(WEB_PORT)
    api.token = api.call("/auth/login", "POST", ACCOUNT)["access_token"]
    row = api.call("/categories/dish", "POST", {"name": "瀏覽器合成-" + secrets.token_hex(3)}, 201)
    profile = Path(tempfile.mkdtemp(prefix="web-backup-chrome-", dir=ROOT))
    downloads = profile / "downloads"
    downloads.mkdir()
    process = subprocess.Popen([str(CHROME), "--headless=new", "--no-first-run", "--no-default-browser-check",
                                "--remote-debugging-port=0", f"--user-data-dir={profile}", "about:blank"],
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        port_file = profile / "DevToolsActivePort"
        deadline = time.monotonic() + 10
        while not port_file.is_file() and time.monotonic() < deadline and process.poll() is None:
            time.sleep(.1)
        port = int(port_file.read_text().splitlines()[0])
        with HTTP.open(f"http://127.0.0.1:{port}/json/list", timeout=3) as response:
            targets = json.load(response)
        url = next(tab["webSocketDebuggerUrl"] for tab in targets if tab["type"] == "page")
        with connect(url, open_timeout=4) as socket:
            page = Page(socket)
            page.call("Browser.setDownloadBehavior", behavior="allow", downloadPath=str(downloads))
            page.call("Page.navigate", url=api.origin)
            login(page)
            click(page, "下載完整備份")
            confirm(page, "下載完整備份")
            page.wait("document.querySelector('.data-backups')?.textContent.includes('備份已驗證並保存')", "backup completed")
            deadline = time.monotonic() + 15
            while not list(downloads.glob("*.zip")) and time.monotonic() < deadline:
                time.sleep(.15)
            archive = next(downloads.glob("*.zip"))
            assert archive.stat().st_size > 0 and archive.read_bytes().startswith(b"PK")
            api.call("/categories/dish/" + row["id"], "PATCH", {"name": row["name"] + "-browser"})
            dom = page.call("DOM.getDocument")
            el = page.call("DOM.querySelector", nodeId=dom["root"]["nodeId"], selector="input[type=file]")
            page.call("DOM.setFileInputFiles", nodeId=el["nodeId"], files=[str(archive)])
            click(page, "驗證備份")
            click(page, "開始匯入")
            confirm(page, "確認匯入")
            login(page)
            api.token = api.call("/auth/login", "POST", ACCOUNT)["access_token"]
            assert api.call("/categories/dish/" + row["id"])["name"] == row["name"]
            click(page, "還原", "[...document.querySelectorAll('.backup-history-row')].find(r=>r.textContent.includes('匯入前'))")
            confirm(page, "還原此版本")
            login(page)
            api.token = api.call("/auth/login", "POST", ACCOUNT)["access_token"]
            assert api.call("/categories/dish/" + row["id"])["name"] == row["name"] + "-browser"
            page.call("Page.close")
        print("CHROME_DOWNLOAD_UPLOAD_IMPORT_LOGIN_AND_HISTORY_RESTORE=PASS")
    finally:
        if process.poll() is None:
            process.terminate()
        process.wait(timeout=10)


if __name__ == "__main__":
    main()
