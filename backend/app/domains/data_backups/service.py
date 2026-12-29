"""Write barrier and durable database/attachment pointer for shared backup operations."""

from contextlib import ExitStack, contextmanager
import ctypes
from dataclasses import replace
from datetime import datetime, UTC
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import threading
import time
from uuid import uuid4
from zipfile import BadZipFile

from pydantic import SecretStr
from sqlalchemy import event

from .archive import MAX_BYTES, ArchiveError, direct, file_info, media_info, require, scratch, verify_archive
from .core import REVISION, backup, compatible, db_contract, restore_synthetic
from .custom_backup import inspect_custom, is_custom_archive, restore_custom
from .evidence import missing_image_references, revision, verify_image_references
from .switch_lock import restore_switch_lock
from .locale import locale_profile

BASELINE = "debe6b440ca47912dc4d53ef7a752d382fe44682"
BUILD = {"frontend_commit": BASELINE, "backend_commit": BASELINE}
IDENTIFIER = re.compile(r"[a-f0-9]{32}")
RESTORE_DB = re.compile(r"kitchenerp_restore_[a-f0-9]{20}")
UPLOAD_LIMIT = MAX_BYTES


class TransferConflict(Exception):
    pass


def fresh_id():
    return uuid4().hex


def durable_json(path, data):
    partial = path.with_name(f".{path.name}.{fresh_id()}.partial")
    with partial.open("x", encoding="utf-8") as output:
        json.dump(data, output, ensure_ascii=False)
        output.flush()
        os.fsync(output.fileno())
    if os.name == "nt":
        # Replace the whole pair pointer with a single write-through rename.
        if not ctypes.windll.kernel32.MoveFileExW(str(partial), str(path), 9):
            raise OSError("Permanent transfer state could not be committed")
    else:
        os.replace(partial, path)
        fd = os.open(path.parent, os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)


def read(path):
    require(direct(path) and path.is_file(), "Transfer state file is unavailable")
    return json.loads(path.read_text(encoding="utf-8"))


class Gate:
    def __init__(self, store):
        self.store = store
        self.condition = threading.Condition()
        self.active = 0
        self.exclusive = False

    def admit(self):
        with self.condition:
            if self.exclusive or self.store.blocked:
                return 503
            self.active += 1
            return 0

    def release(self):
        with self.condition:
            self.active -= 1
            self.condition.notify_all()

    @contextmanager
    def drain(self):
        with self.condition:
            if self.exclusive or self.store.blocked:
                raise TransferConflict("另一個備份作業正在執行，或系統仍處於維護狀態。")
            self.exclusive = True
            if not self.condition.wait_for(lambda: self.active == 1, timeout=30):
                self.exclusive = False
                raise TransferConflict("仍有操作尚未完成，請稍後再試。")
        try:
            yield
        finally:
            with self.condition:
                self.exclusive = False


class WebTransfer:
    def __init__(self, platform, settings, engine):
        self.platform = platform
        self.platform.verify_cluster()
        self.root = platform.state_root
        self.config = read(self.root / "config.json")
        self.state_path = self.root / "state.json"
        self.history = self.root / "history"
        self.inbox = self.root / "inbox"
        self.generations = self.root / "generations"
        require(all(direct(p) and p.is_dir() for p in (self.root, self.history, self.inbox, self.generations)),
                "A transfer directory is missing or redirected")
        self.db = platform.database
        self.engine = engine
        self.settings = settings
        self.blocked = True
        self.state = read(self.state_path)
        self.gate = Gate(self)

        @event.listens_for(engine, "do_connect")
        def active_database(_dialect, _record, _args, params):
            params["dbname"] = self.state["database"]

        # Recovery only reopens the last fully committed database/media pair.
        # A pending import never changes the pointer until all verification passes.
        try:
            self.verify_pair(self.state)
            self.activate()
            if self.state["pending"]:
                self.commit(self.state | {"pending": None}, "recovered", "system")
            self.blocked = False
        except Exception:
            self.audit("recovery_blocked", "system")

    def database(self, state=None):
        return replace(self.db, name=(state or self.state)["database"])

    def media(self, state=None):
        key = (state or self.state)["media"]
        if key == "base":
            return self.platform.base_media
        require(IDENTIFIER.fullmatch(key), "Invalid attachment generation")
        return self.generations / key / "media"

    def verify_pair(self, state):
        database = self.database(state)
        require((database.name == self.db.name and state["media"] == "base")
                or (RESTORE_DB.fullmatch(database.name) and IDENTIFIER.fullmatch(state["media"])),
                "Invalid active database/attachment pair")
        self.platform.verify_cluster()
        with database.connection() as connection:
            db_contract(connection, database)
            require(revision(connection) == [(REVISION,)], "The active database is not ready")
            verify_image_references(connection, media_info(self.media(state)), state.get("missing_media", []))
            require(connection.execute("SELECT 1 FROM public.users WHERE is_active AND role='admin' LIMIT 1").fetchone(),
                    "The database does not have an active administrator")

    def activate(self):
        self.engine.dispose()
        self.settings.media_root = str(self.media())
        self.settings.jwt_secret = SecretStr(self.state["jwt_secret"])

    def audit(self, action, actor, item=None):
        entry = {"at": datetime.now(UTC).isoformat(), "action": action, "actor": actor, "backup": item}
        path = self.root / "audit.jsonl"
        with path.open("a", encoding="utf-8") as log:
            log.write(json.dumps(entry, ensure_ascii=False) + "\n")
            log.flush()
            os.fsync(log.fileno())

    def commit(self, state, action, actor, item=None):
        # Events are also stored in the authoritative state so a crash cannot
        # publish a new generation without its audit record.
        record = {"action": action, "actor": actor, "backup": item, "at": datetime.now(UTC).isoformat()}
        committed = state | {"last_event": record}
        durable_json(self.state_path, committed)
        self.state = committed
        try:
            self.audit(action, actor, item)
        except OSError:
            # The atomic state still contains the authoritative operation record.
            pass

    def verified_zip(self, archive, *, historical=False):
        try:
            manifest = verify_archive(archive)
        except (BadZipFile, NotImplementedError, UnicodeError, ValueError) as exc:
            raise ArchiveError("ZIP 毀損或格式無法讀取。") from exc
        require(historical or not manifest.get("missing_media"), "ZIP 備份缺少必要的圖片或附件。")
        identifier = manifest.get("backup_id")
        timestamp = manifest.get("created_at_utc")
        source = manifest.get("source_label", manifest.get("source"))
        require(isinstance(identifier, str) and IDENTIFIER.fullmatch(identifier)
                and isinstance(timestamp, str) and isinstance(source, str)
                and bool(source.strip()) and len(source) <= 128, "備份清單缺少有效的日期或來源。")
        try:
            require(datetime.fromisoformat(timestamp).tzinfo is not None, "備份日期缺少時區。")
        except ValueError as exc:
            raise ArchiveError("備份日期格式無效。") from exc
        with self.database().connection() as connection:
            locale_changed = compatible(manifest, BUILD, db_contract(connection, self.database()))
        return manifest, locale_changed

    def scratch(self):
        return scratch(self.root)

    def backup(self, work, kind, actor):
        self.engine.dispose()
        self.platform.verify_cluster()
        with self.platform.admin() as admin:
            clients = admin.execute("SELECT 1 FROM pg_stat_activity WHERE datname=%s LIMIT 1",
                                    (self.state["database"],)).fetchone()
            require(clients is None, "資料庫尚有未排空的連線，備份已停止。")
        archive = backup(self.database(), self.media(), work, application=BUILD,
                         source=self.config["label"],
                         allowed_missing=self.state.get("missing_media", []) if kind != "manual" else ())
        manifest = verify_archive(archive)
        item = manifest["backup_id"]
        return {
            "id": item, "date": manifest["created_at_utc"], "source": self.config["label"],
            "kind": kind, "size": archive.stat().st_size, "sha": file_info(archive)["sha256"], "archive_type": "zip",
            "verified": True, "actor": actor, "missing_media": len(manifest.get("missing_media", [])),
        }, archive

    def put_history(self, archive, item):
        target = self.history / (item["id"] + ".zip")
        target.hardlink_to(archive)
        durable_json(self.history / (item["id"] + ".json"), item)
        self.audit("backup_" + item["kind"], item["actor"], item["id"])

    def valid_item(self, item):
        name = item["id"]
        require(IDENTIFIER.fullmatch(name), "Invalid archive identifier")
        path = self.history / (name + ".zip")
        require(direct(path) and path.is_file() and file_info(path)["sha256"] == item["sha"],
                "歷史備份完整性檢查失敗。")
        return path

    def item(self, name):
        require(IDENTIFIER.fullmatch(name), "Invalid archive identifier")
        item = read(self.history / (name + ".json"))
        require(item["id"] == name, "歷史還原點識別不一致。")
        if item.get("archive_type") != "zip":
            raise TransferConflict("既有加密備份保留於本機，請選擇新的 ZIP 備份。")
        return item

    def listing(self):
        result = []
        for path in self.history.glob("*.json"):
            if not IDENTIFIER.fullmatch(path.stem):
                continue
            try:
                entry = self.item(path.stem)
            except TransferConflict:
                continue
            result.append({key: entry[key] for key in ("id", "date", "source", "kind", "size", "verified", "sha")}
                          | {"missing_media": entry.get("missing_media", 0)})
        return sorted(result, key=lambda entry: entry["date"], reverse=True)

    def prune(self):
        # Cleanup is offered only for files created by this service after a
        # successful backup and always preserves the newest valid references.
        when = datetime.now(UTC).timestamp() - 14 * 86400
        protected = {self.state.get("protected")}
        valid = []
        for entry in self.listing():
            try:
                item = self.item(entry["id"])
                self.valid_item(item)
            except Exception:
                continue
            valid.append(item)
        for item in valid[3:]:
            if item["id"] not in protected and datetime.fromisoformat(item["date"]).timestamp() < when:
                file = self.valid_item(item)
                (self.history / (item["id"] + ".json")).unlink()
                file.unlink()

    def export(self, actor):
        with self.gate.drain(), self.scratch() as work:
            item, archive = self.backup(work, "manual", actor)
            self.put_history(archive, item)
            try:
                self.prune()
            except Exception:
                self.audit("cleanup_deferred", actor)
            return item["id"]

    def new_database(self):
        name = "kitchenerp_restore_" + secrets.token_hex(10)
        self.platform.create_database(name)
        return replace(self.db, name=name)

    def inspect(self, path, item, actor):
        checksum = file_info(path)["sha256"]
        missing = []
        if is_custom_archive(path):
            with self.scratch() as work:
                inspected = inspect_custom(self.database(), path, work)
                target = self.new_database()
                try:
                    restore_custom(target, path, inspected, checksum)
                    with target.connection() as connection:
                        missing = missing_image_references(connection, media_info(self.media()))
                finally:
                    # Only the newly allocated preview database is disposed.
                    self.platform.drop_preview_database(target.name)
            details = {"format": "backup", "source": "PostgreSQL BACKUP", "created": inspected.created,
                       "postgres_version": inspected.version, "size": inspected.size, "revision": REVISION}
            with self.database().connection() as connection:
                details["locale_changed"] = inspected.locale != locale_profile(db_contract(connection, self.database())["locale"])
            booking = item
        else:
            manifest, locale_changed = self.verified_zip(path)
            if locale_changed:
                with self.scratch() as work:
                    target = self.new_database()
                    try:
                        restore_synthetic(target, path, work, reference=self.database(), application=BUILD,
                                          expected_sha256=checksum)
                    finally:
                        self.platform.drop_preview_database(target.name)
            details = {"format": "zip", "source": manifest.get("source_label", manifest["source"]),
                       "created": manifest["created_at_utc"], "size": path.stat().st_size,
                       "revision": manifest["alembic_revision"],
                       "locale_changed": locale_changed}
            booking = manifest["backup_id"]
        require(file_info(path)["sha256"] == checksum, "上傳檔案在驗證期間已變更。")
        snapshot = {"sha": checksum, "actor": actor, "booking": booking, "missing_media": missing}
        durable_json(self.inbox / (item + ".json"), snapshot)
        self.audit("upload_verified", actor, booking)
        return details | {"id": item, "missing_media": len(missing), "compatible": True}

    @contextmanager
    def lock_restore_switch(self):
        with ExitStack() as stack:
            try:
                stack.enter_context(restore_switch_lock(self.root))
            except TimeoutError:
                raise TransferConflict("資料庫正在執行排程備份，請稍後再試。") from None
            yield

    def restore(self, archive, actor, *, expected_id=None, confirmation=None, historical=False,
                expected_missing=(), acknowledge_missing=False):
        with self.lock_restore_switch(), self.gate.drain(), self.scratch() as work:
            if confirmation:
                require(file_info(archive)["sha256"] == confirmation, "上傳檔案已變更。")
            custom = not historical and is_custom_archive(archive)
            if custom:
                require(confirmation and expected_id, "請先驗證 BACKUP。")
                inspected = inspect_custom(self.database(), archive, work)
                backup_id = expected_id
                missing = list(expected_missing)
            else:
                manifest, _ = self.verified_zip(archive, historical=historical)
                backup_id = manifest["backup_id"]
                missing = manifest.get("missing_media", [])
                if expected_id:
                    require(expected_id == backup_id, "備份識別已變更。")
            require(not missing or acknowledge_missing, "請確認圖片或附件缺少後再還原。")
            before = self.state
            operation = fresh_id()
            self.commit(before | {"pending": operation}, "restore_started", actor, backup_id)
            committed = False
            try:
                safe, preserved_archive = self.backup(work, "pre_restore" if historical else "pre_import", actor)
                self.put_history(preserved_archive, safe)
                self.commit(self.state | {"protected": safe["id"]}, "restore_point_verified", actor, safe["id"])
                stage = self.generations / operation
                stage.mkdir()
                target = self.new_database()
                if custom:
                    restore_custom(target, archive, inspected, confirmation)
                    current_files = media_info(self.media(before))
                    shutil.copytree(self.media(before), stage / "media")
                    copied_files = media_info(stage / "media")
                    require(copied_files == current_files, "保留的圖片或附件校驗失敗。")
                    with target.connection() as connection:
                        require(missing_image_references(connection, copied_files) == missing,
                                "圖片缺漏已變更，請重新上傳並確認。")
                else:
                    restore_synthetic(target, archive, stage, reference=self.database(), application=BUILD,
                                      expected_sha256=confirmation or file_info(archive)["sha256"],
                                      **({"allow_incomplete_media": True} if missing else {}))
                    (stage / "database.dump").unlink()
                next_state = self.state | {
                    "database": target.name, "media": operation, "jwt_secret": secrets.token_urlsafe(48),
                    "pending": None, "missing_media": missing,
                }
                self.verify_pair(next_state)
                self.commit(next_state, "restore_committed", actor, backup_id)
                committed = True
                self.activate()
            except Exception:
                try:
                    # Read the durable pointer again even if a write returned
                    # an error. Never assume which generation won the rename.
                    self.state = read(self.state_path)
                    if self.state["database"] != before["database"]:
                        fallback = before | {"protected": self.state["protected"], "pending": None,
                                             "jwt_secret": secrets.token_urlsafe(48)}
                        self.verify_pair(fallback)
                        self.commit(fallback, "restore_switch_rollback", actor, backup_id)
                    self.verify_pair(self.state)
                    self.activate()
                    self.commit(self.state | {"pending": None}, "restore_recovery", actor, backup_id)
                except Exception:
                    self.blocked = True
                raise
            require(committed, "Restore did not commit")
            return {"restart_login": True, "restored": backup_id, "missing_media": len(missing)}
