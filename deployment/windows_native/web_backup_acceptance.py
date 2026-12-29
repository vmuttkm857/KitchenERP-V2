"""Exercise the single-instance ZIP API without device or checksum input."""

from contextlib import contextmanager
import hashlib
import json
from pathlib import Path
import secrets
import subprocess
import sys
from urllib.error import HTTPError
from urllib.request import Request

from native_acceptance import API, WEB_PORT

HERE = Path(__file__).resolve().parent
MANAGE = [sys.executable, "-I", "-B", str(HERE / "manage.py")]
PREFIX = "/data-backups"


def command(instance, *args):
    subprocess.run([*MANAGE, "--instance", str(instance.root), *args], check=True, timeout=180)


@contextmanager
def running(*instances):
    started = []
    try:
        for instance in instances:
            command(instance, "start", "--no-browser")
            started.append(instance)
        yield
    finally:
        for instance in reversed(started):
            command(instance, "stop")


def login(api, account):
    api.token = api.call("/auth/login", "POST", account)["access_token"]
    assert api.call("/auth/me")["role"] == "admin"


def upload(api, data):
    request = Request(api.origin + "/api/v1" + PREFIX + "/upload", data, method="POST",
                      headers={"Origin": api.origin, "Authorization": "Bearer " + api.token,
                               "Content-Type": "application/octet-stream"})
    try:
        with api.opener.open(request, timeout=120) as response:
            return response.status, json.load(response)
    except HTTPError as error:
        return error.code, json.load(error)


def main(root):
    account = json.loads((root / "preview-login.json").read_text("utf-8"))
    confirm = {"password": account["password"]}
    api = API(WEB_PORT)
    assert api.code(PREFIX + "/export", "POST", confirm) == 401
    login(api, account)
    assert api.code(PREFIX + "/export", "POST", {"password": "wrong"}) == 403
    older = next(item for item in api.call(PREFIX + "/status")["history"] if item["kind"] == "manual")
    old_zip = api.fetch(f"/api/v1{PREFIX}/history/{older['id']}/download")
    assert old_zip.startswith(b"PK")
    new_role = {"username": "zip_read_" + secrets.token_hex(3), "password": secrets.token_urlsafe(20)}
    api.call("/users", "POST", new_role | {"confirm_password": new_role["password"], "role": "user",
                                           "display_name": "合成一般帳號"}, 201)
    limited = API(WEB_PORT)
    limited.token = limited.call("/auth/login", "POST", new_role)["access_token"]
    assert limited.code(PREFIX + "/status", "GET") == 403
    tag = "合成備份中文-" + secrets.token_hex(4)
    created = api.call("/categories/dish", "POST", {"name": tag}, 201)
    image = None
    for dish in api.call("/dishes")["items"]:
        endpoint = f"/api/v1/dishes/{dish['id']}/production-profile/image"
        status, content = api.send(endpoint, "GET")
        if status == 200:
            image = (endpoint, hashlib.sha256(content).hexdigest())
            break
    assert image is not None, "The synthetic image fixture is missing"

    new_backup = api.call(PREFIX + "/export", "POST", confirm)["id"]
    new_zip = api.fetch(f"/api/v1{PREFIX}/history/{new_backup}/download")
    target = "/categories/dish/" + created["id"]
    assert new_zip.startswith(b"PK") and new_zip != old_zip
    api.call(target, "PATCH", {"name": tag + "改後"})
    bad = bytearray(new_zip)
    bad[-10] ^= 1
    assert upload(api, bytes(bad))[0] == 400

    def restore(data):
        status, checked = upload(api, data)
        assert status == 201, checked
        assert checked["compatible"] and checked["revision"]
        result = api.call(PREFIX + f"/uploads/{checked['id']}/import", "POST", confirm)
        assert result["restart_login"] and api.code("/auth/me", "GET") == 401
        login(api, account)

    restore(new_zip)
    assert api.call(target)["name"] == tag
    assert hashlib.sha256(api.fetch(image[0])).hexdigest() == image[1]
    point = next(item for item in api.call(PREFIX + "/status")["history"] if item["kind"] == "pre_import")
    api.call(PREFIX + f"/history/{point['id']}/restore", "POST", confirm)
    login(api, account)
    assert api.call(target)["name"] == tag + "改後"

    for _ in range(2):
        restore(old_zip)
        assert api.code(target, "GET") == 404
    restore(new_zip)
    assert api.call(target)["name"] == tag
    assert hashlib.sha256(api.fetch(image[0])).hexdigest() == image[1]
    assert api.call("/ready")["status"] == "ready"
    print("ZIP_WEB_ADMIN_BACKUP_WRITES_UNCHANGED_NO_EXTERNAL_CHECKSUM_OLD_REPEAT_HISTORY_MEDIA=PASS")


if __name__ == "__main__":
    main(Path(sys.argv[1]))
