"""Fault injection against the Windows synthetic backup coordinator with real PostgreSQL."""

import json
from pathlib import Path
import sys
from types import SimpleNamespace
from unittest.mock import patch

from sqlalchemy import create_engine
from sqlalchemy.engine import URL

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parents[1] / "backend"))
from app.domains.data_backups.archive import ArchiveError
from manage import DATABASE, OWNER, Instance, available, exclusive
from app.domains.data_backups import service as module
from backup_platform import WindowsPlatform


def scoped_engine(instance):
    return create_engine(URL.create("postgresql+psycopg", OWNER, instance.data["owner_password"],
                                    "127.0.0.1", instance.data["pg_port"], DATABASE))


def main(root, custom=False):
    instance = Instance(root)
    instance.load()
    assert root.name.startswith("synthetic-instance-") and instance.run_id() is None
    assert available(instance.data["web_port"])
    with exclusive(root / "control.lock"):
        instance.pg_start()
        engine = scoped_engine(instance)
        try:
            web = module.WebTransfer(WindowsPlatform(root), SimpleNamespace(), engine)
            assert not web.blocked
            item = next(row for row in web.listing() if row["kind"] == "manual")
            if custom:
                archive = Path((root / "latest-custom-fixture.txt").read_text("utf-8"))
                restore_options = {"expected_id": module.fresh_id(),
                                   "confirmation": module.file_info(archive)["sha256"]}
            else:
                archive = web.valid_item(web.item(item["id"]))
                restore_options = {"historical": True}
            web.gate.active = 1

            def reject_fault(label):
                original = web.state.copy()
                try:
                    web.restore(archive, "synthetic-fault-injection", **restore_options)
                except (ArchiveError, OSError):
                    live = json.loads(web.state_path.read_text("utf-8"))
                    assert live["pending"] is None
                    assert live["database"] == original["database"] and live["media"] == original["media"]
                    assert not web.blocked
                    web.verify_pair(live)
                    print(label + "=PASS", flush=True)
                else:
                    raise AssertionError("A failed restore was accepted")

            with patch.object(web, "backup", side_effect=ArchiveError("injected backup failure")):
                reject_fault("PRE_RESTORE_BACKUP_FAILURE_RETAINS_PAIR")
            with patch.object(module, "restore_custom" if custom else "restore_synthetic",
                              side_effect=ArchiveError("injected pg_restore failure")):
                reject_fault("STAGED_DATABASE_FAILURE_RETAINS_PAIR")

            real_restore = module.restore_synthetic

            def invalid_attachment(database, archive_path, stage, **kwargs):
                result = real_restore(database, archive_path, stage, **kwargs)
                image = next((stage / "media/dish-images").iterdir())
                image.rename(stage / "quarantined-image")
                return result

            if custom:
                real_copy = module.shutil.copytree

                def damaged_copy(src, dst, *args, **kwargs):
                    result = real_copy(src, dst, *args, **kwargs)
                    if Path(dst).name != "media":
                        return result
                    image = next((dst / "dish-images").iterdir())
                    image.rename(dst.parent / "quarantined-image")
                    return result

                with patch.object(module.shutil, "copytree", side_effect=damaged_copy):
                    reject_fault("CUSTOM_ATTACHMENT_COPY_FAILURE_RETAINS_PAIR")
            else:
                with patch.object(module, "restore_synthetic", side_effect=invalid_attachment):
                    reject_fault("STAGED_ATTACHMENT_FAILURE_RETAINS_PAIR")

            real_commit = web.commit

            def interrupted(state, action, actor, item=None):
                if action == "restore_committed":
                    raise OSError("injected interruption before atomic switch")
                return real_commit(state, action, actor, item)

            with patch.object(web, "commit", side_effect=interrupted):
                reject_fault("INTERRUPTED_SWITCH_RETAINS_PAIR")

            real_activate = web.activate
            failed = False

            def failed_activation():
                nonlocal failed
                if not failed:
                    failed = True
                    raise OSError("injected activation failure after durable switch")
                real_activate()

            with patch.object(web, "activate", side_effect=failed_activation):
                reject_fault("FAILED_ACTIVATION_RECOVERS_PRIOR_PAIR")

            # A cleanup simulation only uses dedicated scratch leaves.
            history = web.history
            with web.scratch() as scratch:
                web.history = scratch
                protected = web.state.copy()
                try:
                    old = []
                    for index in range(6):
                        key = f"{index + 1:032x}"
                        file = scratch / (key + ".zip")
                        file.write_bytes(bytes([index]))
                        entry = {"id": key, "date": f"2000-01-{index + 1:02d}T00:00:00+00:00",
                                 "source": "synthetic", "kind": "manual", "size": 1,
                                 "verified": True, "archive_type": "zip", "sha": module.file_info(file)["sha256"]}
                        module.durable_json(scratch / (key + ".json"), entry)
                        old.append(key)
                    other = scratch / "external-backup.zip.gpg"
                    other.touch()
                    web.state = web.state | {"protected": old[0]}
                    web.prune()
                    assert {x["id"] for x in web.listing()} == set([old[0], *old[-3:]]) and other.exists()
                finally:
                    web.history = history
                    web.state = protected
            print("RETENTION_PRESERVES_THREE_AND_PROTECTED_POINT=PASS")
        finally:
            engine.dispose()
            instance.pg_stop()


if __name__ == "__main__":
    main(Path(sys.argv[1]).absolute(), "--custom" in sys.argv)
