import json
import os
from pathlib import Path
import subprocess
import sys

import pytest

from app.core import config


@pytest.fixture(autouse=True)
def isolated_settings(monkeypatch, tmp_path):
    for name in os.environ:
        if name.upper().startswith("PG"):
            monkeypatch.delenv(name)
    for field in config.Settings.model_fields:
        monkeypatch.delenv(field.upper(), raising=False)
    config.get_settings.cache_clear()
    dotenv = tmp_path / ".env"
    monkeypatch.setitem(config.Settings.model_config, "env_file", dotenv)
    yield dotenv
    config.get_settings.cache_clear()


@pytest.fixture
def portable(monkeypatch, tmp_path):
    values = {
        "APP_ENV": "portable",
        "DATABASE_URL": "postgresql+psycopg://kitchenerp_portable_owner:synthetic@127.0.0.1:55437/kitchenerp_portable",
        "JWT_SECRET": "s" * 32,
        "CORS_ORIGINS": json.dumps(["http://127.0.0.1:18767"]),
        "MEDIA_ROOT": str(tmp_path / "media"),
        "REFRESH_COOKIE_NAME": "kitchenerp_portable_test",
        "REFRESH_COOKIE_SAMESITE": "strict",
    }
    for key, value in values.items():
        monkeypatch.setenv(key, value)
    return values


@pytest.mark.parametrize("mode", ["development", "test"])
def test_existing_environment_reads_dotenv(mode, isolated_settings, monkeypatch):
    isolated_settings.write_text(f"APP_ENV={mode}\nAPP_VERSION=dotenv\n", encoding="utf-8")
    assert config.get_settings().app_env == mode
    assert config.get_settings().app_version == "dotenv"
    config.get_settings.cache_clear()
    monkeypatch.setenv("APP_VERSION", "process")
    assert config.get_settings().app_version == "process"


def test_production_requires_process_environment(isolated_settings, monkeypatch):
    isolated_settings.write_text("APP_ENV=production\n", encoding="utf-8")
    with pytest.raises(ValueError, match="Production environment"):
        config.get_settings()
    for key, value in {
        "DATABASE_URL": "postgresql+psycopg://example.invalid/example",
        "JWT_SECRET": "s" * 32, "CORS_ORIGINS": '["https://erp.invalid"]',
        "MEDIA_ROOT": "/srv/erp", "REFRESH_COOKIE_SECURE": "true",
    }.items():
        monkeypatch.setenv(key, value)
    assert config.get_settings().refresh_cookie_secure
    config.get_settings.cache_clear()
    monkeypatch.setenv("REFRESH_COOKIE_SECURE", "false")
    with pytest.raises(ValueError, match="must be true in production"):
        config.get_settings()


def test_portable_ignores_dotenv(portable, isolated_settings):
    isolated_settings.write_text("APP_VERSION=dotenv-must-not-load\nDB_ECHO=true\n", encoding="utf-8")
    settings = config.get_settings()
    assert settings.app_env == "portable"
    assert settings.app_version != "dotenv-must-not-load"
    assert not settings.db_echo


def test_dotenv_cannot_select_portable(isolated_settings):
    isolated_settings.write_text("APP_ENV=portable\n", encoding="utf-8")
    with pytest.raises(ValueError, match="explicit process environment"):
        config.get_settings()


@pytest.mark.parametrize("key", ["DATABASE_URL", "JWT_SECRET", "MEDIA_ROOT", "CORS_ORIGINS", "REFRESH_COOKIE_NAME", "REFRESH_COOKIE_SAMESITE"])
def test_missing_portable_value_is_not_filled_from_dotenv(key, isolated_settings, portable, monkeypatch):
    isolated_settings.write_text(f"{key}={portable[key]}\n", encoding="utf-8")
    monkeypatch.delenv(key)
    with pytest.raises(RuntimeError, match="Invalid Portable configuration") as error:
        config.get_settings()
    assert portable[key] not in str(error.value)


@pytest.mark.parametrize("before,after", [
    ("127.0.0.1", "192.0.2.1"), ("55437", "5432"), ("55437", "99999"),
    ("kitchenerp_portable_owner", "developer"), ("/kitchenerp_portable", "/kitchenerp_dev"),
    ("/kitchenerp_portable", "/kitchenerp_portable?host=other"),
])
def test_rejects_wrong_database(portable, monkeypatch, before, after):
    monkeypatch.setenv("DATABASE_URL", portable["DATABASE_URL"].replace(before, after))
    with pytest.raises(RuntimeError, match="Invalid Portable configuration") as error:
        config.get_settings()
    assert "synthetic" not in str(error.value)


@pytest.mark.parametrize("key,value", [
    ("DB_ECHO", "true"), ("TEST_DATABASE_URL", "postgresql://other.invalid/test"),
    ("PGHOSTADDR", "192.0.2.1"), ("PGSERVICE", "unrelated"),
    ("CORS_ORIGINS", '["https://example.invalid"]'), ("CORS_ORIGINS", '["http://127.0.0.1:55437"]'),
    ("REFRESH_COOKIE_SAMESITE", "lax"), ("REFRESH_COOKIE_NAME", "kitchenerp_refresh"),
])
def test_rejects_inherited_unsafe_values(portable, monkeypatch, key, value):
    monkeypatch.setenv(key, value)
    with pytest.raises(RuntimeError, match="Invalid Portable configuration"):
        config.get_settings()


def test_fastapi_and_alembic_share_process_settings(portable):
    backend = Path(__file__).resolve().parents[3]
    code = """
from app.core.config import settings
from app.db.session import engine
from app.main import app
from alembic.config import Config
from unittest.mock import patch
import psycopg
cfg = Config('alembic.ini')
with patch.object(psycopg, 'connect', side_effect=AssertionError('network forbidden')):
    from alembic import command
    from io import StringIO
    cfg.output_buffer = StringIO()
    command.upgrade(cfg, "20260828_0001", sql=True)
    assert cfg.get_main_option('sqlalchemy.url') == settings.database_url
    assert "20260828_0001" in cfg.output_buffer.getvalue()
assert engine.url.render_as_string(hide_password=False) == settings.database_url
assert '/api/v1/ready' in app.openapi()['paths']
"""
    subprocess.run([sys.executable, "-B", "-c", code], cwd=backend, env=os.environ, check=True)
