"""Set your own local preview login on the isolated synthetic acceptance instance."""

import os
from pathlib import Path
import subprocess
import sys

from manage import BACKEND, Instance, available, exclusive, expect


def main():
    root = Path(os.environ["KITCHENERP_WINDOWS_INSTANCE"])
    expect(root.name.startswith("synthetic-instance-"), "This utility requires the synthetic acceptance instance.")
    instance = Instance(root)
    instance.load()
    with exclusive(root / "control.lock"):
        expect(instance.run_id() is None and available(instance.data["web_port"]),
               "Stop the synthetic preview before adding an account.")
        username = input("Synthetic preview username: ").strip()
        expect(bool(username), "A username is required.")
        instance.pg_start()
        try:
            instance.verify_owner()
            return subprocess.run(
                [sys.executable, "-B", "-X", "utf8", "-m", "app.cli.create_admin",
                 "--username", username, "--display-name", "合成資料預覽"],
                cwd=BACKEND, env=instance.app_env(),
            ).returncode
        finally:
            instance.pg_stop()


if __name__ == "__main__":
    raise SystemExit(main())
