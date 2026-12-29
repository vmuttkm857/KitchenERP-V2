"""Verify raw BACKUP selection, missing-image acknowledgement, and history in Chrome."""

from pathlib import Path
import json
import subprocess
import tempfile
import time

from websockets.sync.client import connect

from web_backup_browser import ACCOUNT, CHROME, HTTP, ROOT, Page, click, confirm, login, value
from native_acceptance import WEB_PORT

PREFIX = "/data-backups"


def main():
    good = Path((ROOT / "latest-custom-fixture.txt").read_text("utf-8"))
    missing = good.with_name("kitchenerp_synthetic_missing.backup")
    profile = Path(tempfile.mkdtemp(prefix="custom-backup-chrome-", dir=ROOT))
    chrome = subprocess.Popen([str(CHROME), "--headless=new", "--no-first-run", "--no-default-browser-check",
                               "--remote-debugging-port=0", f"--user-data-dir={profile}", "about:blank"],
                              stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        port_file = profile / "DevToolsActivePort"
        deadline = time.monotonic() + 15
        while not port_file.is_file() and time.monotonic() < deadline and chrome.poll() is None:
            time.sleep(.1)
        port = int(port_file.read_text().splitlines()[0])
        with HTTP.open(f"http://127.0.0.1:{port}/json/list", timeout=3) as response:
            targets = json.load(response)
        url = next(tab["webSocketDebuggerUrl"] for tab in targets if tab["type"] == "page")
        with connect(url, open_timeout=4) as socket:
            page = Page(socket)
            page.call("Page.navigate", url=f"http://127.0.0.1:{WEB_PORT}")
            login(page)
            page.wait("document.querySelector('input[type=file]')?.accept.includes('.backup')", "BACKUP file chooser")
            dom = page.call("DOM.getDocument")
            item = page.call("DOM.querySelector", nodeId=dom["root"]["nodeId"], selector="input[type=file]")
            page.call("DOM.setFileInputFiles", nodeId=item["nodeId"], files=[str(missing)])
            click(page, "驗證備份")
            page.wait("document.body.innerText.includes('缺少的引用：1 項')", "preview missing image")
            click(page, "開始匯入")
            value(page, "[role=dialog] input[type=password]", ACCOUNT["password"])
            page.wait('document.querySelector("[role=dialog] footer button:last-child").disabled', "acknowledgement guard")
            page.js('document.querySelector("[role=dialog] input[type=checkbox]").click()')
            click(page, "確認匯入", "document.querySelector('[role=dialog]')")
            login(page)
            page.wait("document.body.innerText.includes('目前資料庫仍有 1 項')", "persistent missing-image alert")
            click(page, "還原", "[...document.querySelectorAll('.backup-history-row')].find(r=>r.textContent.includes('匯入前'))")
            confirm(page, "還原此版本")
            login(page)
            assert not page.js("document.body.innerText.includes('目前資料庫仍有 1 項')")
            page.call("Page.close")
        print("CHROME_CUSTOM_BACKUP_ACKNOWLEDGEMENT_IMPORT_AND_FULL_HISTORY_RESTORE=PASS")
    finally:
        if chrome.poll() is None:
            chrome.terminate()
        chrome.wait(timeout=10)


if __name__ == "__main__":
    main()
