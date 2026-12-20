
"""Apply the original Alembic chain and create the first local admin when necessary."""

from contextlib import closing
import getpass
from pathlib import Path
import sys
import warnings

sys.path.insert(0, str(Path(__file__).resolve().parent))
from portable_common import BACKEND, IDENTITY, PortableError, app_env, ports, read_json
from portable_db import connect, verify_cluster

sys.path.insert(0, str(BACKEND))

from alembic import command
from alembic.config import Config
from sqlalchemy import select
from pydantic import ValidationError

from app.core.config import settings
from app.db.session import SessionLocal, engine
from app.domains.users.models import User
from app.domains.users.schemas import CreateUserCommand
from app.domains.users.service import UserService


def main():
    if settings.app_env != "portable":
        raise PortableError("Portable initialization requires the Portable environment.")
    identity = read_json(IDENTITY)
    db_port, api_port = ports()
    if settings.database_url != app_env(identity, db_port, api_port)["DATABASE_URL"]:
        raise PortableError("啟動設定與此 Portable 資料庫不符。")
    with closing(connect(identity, db_port, maintenance=True)) as connection:
        verify_cluster(connection, identity, db_port)
    config = Config(str(BACKEND / "alembic.ini"))
    config.set_main_option("script_location", str(BACKEND / "migrations").replace("%", "%%"))
    command.upgrade(config, "head")
    with SessionLocal() as session:
        if session.scalar(select(User.id).limit(1)) is not None:
            return
        if not sys.stdin.isatty():
            raise PortableError("請雙擊「啟動 KitchenERP」並在啟動視窗完成首次設定。")
        warnings.simplefilter("error", getpass.GetPassWarning)
        print("\n首次使用請建立管理員。帳號至少 3 個英數或 ._- 字元，密碼至少 12 個字元。")
        while True:
            username = input("管理員帳號：").strip()
            password = getpass.getpass("密碼（輸入時不顯示）：")
            confirmation = getpass.getpass("再輸入一次密碼：")
            if password != confirmation:
                print("兩次密碼不同，請重新輸入。")
                continue
            try:
                data = CreateUserCommand(username=username, display_name=username, password=password, role="admin")
            except ValidationError:
                print("帳號或密碼格式不符，請重新輸入。")
                continue
            break
        UserService(session).create_user(data)
        print("管理員已建立。", flush=True)


if __name__ == "__main__":
    try:
        main()
    except PortableError as exc:
        print(str(exc), file=sys.stderr)
        raise SystemExit(1)
    except KeyboardInterrupt:
        print("已取消管理員設定。", file=sys.stderr)
        raise SystemExit(1)
    except Exception as exc:
        print(f"首次設定或資料庫升級失敗（{type(exc).__name__}）。", file=sys.stderr)
        raise SystemExit(1)
    finally:
        engine.dispose()
