"""Local-only transfer verification. This program never accesses the Ubuntu host."""

import json
from pathlib import Path
import secrets
import sys
import zipfile

from psycopg import sql

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parents[1] / "backend"))
sys.path.insert(0, str(HERE))

from app.domains.data_backups.archive import ArchiveError, file_info, verify_archive
from app.domains.data_backups.core import Database, backup, restore_synthetic
from manage import DATABASE, OWNER, Instance, available, exclusive, expect

BASELINE = "debe6b440ca47912dc4d53ef7a752d382fe44682"


def reject(call, message):
    try:
        call()
    except ArchiveError as error:
        expect(message in str(error), "Unexpected rejection reason")
    else:
        raise AssertionError("Invalid archive was accepted")


def main(root):
    expect(root.name.startswith("synthetic-instance-"), "Use the disposable synthetic Windows acceptance instance.")
    instance = Instance(root)
    instance.load()
    run_id = instance.run_id()
    expect(run_id is None and available(instance.data["web_port"]), "Stop the synthetic web application first.")
    with exclusive(instance.root / "control.lock"):
        instance.pg_start()
        try:
            instance.verify_owner()
            with instance.connect() as admin:
                pending = admin.execute("SELECT 1 FROM pg_stat_activity WHERE datname=%s LIMIT 1", (DATABASE,)).fetchone()
                expect(pending is None, "The synthetic database still has application connections")
            db = Database(instance.data["pg_port"], DATABASE, OWNER,
                          instance.data["owner_password"], Path(instance.data["pg_bin"]))
            application = {"frontend_commit": BASELINE, "backend_commit": BASELINE}
            history = root / "backups"
            archive = backup(db, root / "media", history, application=application, source="windows-synthetic",
                             generation={"current": "synthetic-baseline", "previous": None})
            digest = file_info(archive)["sha256"]
            expect(verify_archive(archive)["source"] == "windows-synthetic", "Backup source differs")
            print("SINGLE_ZIP_BACKUP_AND_MANIFEST=PASS", flush=True)

            target_name = "kitchenerp_restore_" + secrets.token_hex(10)
            staged = root / target_name
            staged.mkdir()
            target = Database(db.port, target_name, db.role, db.password, db.pg_bin)
            with instance.connect() as admin:
                admin.execute(sql.SQL("CREATE DATABASE {} OWNER {} TEMPLATE template0").format(
                    sql.Identifier(target_name), sql.Identifier(OWNER)))
                admin.execute(sql.SQL("REVOKE ALL ON DATABASE {} FROM PUBLIC").format(sql.Identifier(target_name)))
            reject(lambda: restore_synthetic(target, archive, staged, reference=db, application=application, expected_sha256="0" * 64),
                   "locally generated")
            reject(lambda: restore_synthetic(target, archive, staged, reference=db, application={"frontend_commit": "other"},
                                             expected_sha256=digest), "version or Alembic")
            malicious = root / ("unsafe-" + secrets.token_hex(6) + ".zip")
            with zipfile.ZipFile(malicious, "x") as zip_file:
                zip_file.writestr("../escape", "synthetic test")
            reject(lambda: verify_archive(malicious), "Unsafe archive path")
            manifest = restore_synthetic(target, archive, staged, reference=db, application=application, expected_sha256=digest)
            expect(manifest["database_evidence"]["tables"]["menus"]["rows"] > 0
                   and any(name.startswith("media/") for name in manifest["files"]),
                   "Test archive did not include real synthetic data and attachments")
            reject(lambda: restore_synthetic(target, archive, staged, reference=db, application=application, expected_sha256=digest),
                   "empty private staging")
            print("WINDOWS_ISOLATED_RESTORE_TABLES_CONSTRAINTS_MEDIA_AND_SESSION_EXCLUSION=PASS", flush=True)
            print("WRONG_HASH_VERSION_UNSAFE_PATH_AND_REPEAT_STAGING_REJECTED=PASS", flush=True)
            print(f"SYNTHETIC_ARCHIVE={archive}", flush=True)
        finally:
            instance.pg_stop()


if __name__ == "__main__":
    main(Path(sys.argv[1]).absolute())
