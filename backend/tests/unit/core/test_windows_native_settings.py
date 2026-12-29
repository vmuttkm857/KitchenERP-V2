import json
import os

import pytest

from app.core import config


@pytest.fixture
def native_environment(monkeypatch, tmp_path):
    for name in tuple(os.environ):
        if name.upper().startswith("PG") or name.lower() in config.Settings.model_fields:
            monkeypatch.delenv(name)
    config.get_settings.cache_clear()
    env_file = tmp_path / ".env"
    env_file.write_text("DB_ECHO=true\n", encoding="utf-8")
    monkeypatch.setitem(config.Settings.model_config, "env_file", env_file)
    for name, value in {
        "APP_ENV": "windows_native",
        "DATABASE_URL": "postgresql+psycopg://kitchenerp_windows_owner:synthetic@127.0.0.1:55436/kitchenerp_windows",
        "JWT_SECRET": "s" * 32,
        "CORS_ORIGINS": json.dumps(["http://127.0.0.1:8176"]),
        "MEDIA_ROOT": str(tmp_path / "attachments"),
        "REFRESH_COOKIE_NAME": "kitchenerp_native_test",
        "REFRESH_COOKIE_SAMESITE": "strict",
    }.items():
        monkeypatch.setenv(name, value)
    yield
    config.get_settings.cache_clear()


def test_native_uses_only_explicit_instance_settings(native_environment):
    settings = config.get_settings()
    assert settings.app_env == "windows_native"
    assert not settings.db_echo


@pytest.mark.parametrize("before,after", [
    ("127.0.0.1", "192.0.2.100"),
    ("55436", "5432"),
    ("kitchenerp_windows_owner:", "kitchenerp_owner:"),
    ("/kitchenerp_windows", "/kitchenerp_dev"),
])
def test_native_refuses_non_dedicated_databases(native_environment, monkeypatch, before, after):
    monkeypatch.setenv("DATABASE_URL", os.environ["DATABASE_URL"].replace(before, after))
    with pytest.raises(RuntimeError) as error:
        config.get_settings()
    assert "synthetic" not in str(error.value)
