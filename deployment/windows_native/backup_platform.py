"""Use the already isolated Windows native cluster for the shared backup service."""

from app.domains.data_backups.core import Database
from app.domains.data_backups.platform import LocalPlatform
from manage import DATABASE, OWNER, Instance
from pathlib import Path


class WindowsPlatform(LocalPlatform):
    def __init__(self, root):
        self.instance = Instance(root)
        self.instance.load()
        self.state_root = root / "web-transfer"
        self.base_media = root / "media"
        self.database = Database(self.instance.data["pg_port"], DATABASE, OWNER,
                                 self.instance.data["owner_password"], Path(self.instance.data["pg_bin"]))

    def admin(self):
        return self.instance.connect()

    def verify_cluster(self):
        self.instance.verify_cluster()
