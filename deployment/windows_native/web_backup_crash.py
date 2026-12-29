"""Hard interruption before the pair-pointer commit, with real restart recovery."""

import json
import os
from pathlib import Path
import subprocess
import sys
from unittest.mock import patch

from native_acceptance import API, WEB_PORT
from manage import Instance, available, exclusive
from web_backup_acceptance import command, login
from web_backup_faults import scoped_engine
from app.domains.data_backups import service as module
from backup_platform import WindowsPlatform


def child(instance, custom):
    instance.load()
    assert instance.root.name.startswith("synthetic-instance-") and instance.run_id() is None
    assert available(instance.data["web_port"])
    with exclusive(instance.root / "control.lock"):
        instance.pg_start()
        from types import SimpleNamespace
        service = module.WebTransfer(WindowsPlatform(instance.root), SimpleNamespace(), scoped_engine(instance))
        service.gate.active = 1
        item = next(row for row in service.listing() if row["kind"] == "manual")
        if custom:
            archive = Path((instance.root / "latest-custom-fixture.txt").read_text("utf-8"))
            options = {"expected_id": module.fresh_id(), "confirmation": module.file_info(archive)["sha256"]}
        else:
            archive = service.valid_item(service.item(item["id"]))
            options = {"historical": True}
        real = service.commit

        def terminate(staged, action, actor, item_id=None):
            if action == "restore_committed":
                assert staged["database"] != service.state["database"]
                os._exit(77)
            real(staged, action, actor, item_id)

        with patch.object(service, "commit", side_effect=terminate):
            service.restore(archive, "synthetic-crash", **options)
        raise AssertionError("Crash point was not reached")


def test(instance, custom):
    command(instance, "stop")
    path = instance.root / "web-transfer" / "state.json"
    before = json.loads(path.read_text("utf-8"))
    result = subprocess.run([sys.executable, "-B", "-X", "utf8", __file__, str(instance.root), "--child", *(["--custom"] if custom else [])],
                            timeout=100)
    assert result.returncode == 77
    interrupted = json.loads(path.read_text("utf-8"))
    assert interrupted["pending"] and interrupted["database"] == before["database"]
    command(instance, "start", "--no-browser")
    recovered = json.loads(path.read_text("utf-8"))
    assert recovered["pending"] is None and recovered["database"] == before["database"]
    assert recovered["media"] == before["media"]
    account = json.loads((instance.root / "preview-login.json").read_text("utf-8"))
    api = API(WEB_PORT)
    login(api, account)
    assert api.call("/ready")["checks"] == {"database": "ok", "schema": "ok"}
    print("REAL_PROCESS_EXIT_AND_RESTART_RETAINS_VERIFIED_ORIGINAL_PAIR=PASS")


if __name__ == "__main__":
    instance = Instance(Path(sys.argv[1]))
    (child if "--child" in sys.argv else test)(instance, "--custom" in sys.argv)
