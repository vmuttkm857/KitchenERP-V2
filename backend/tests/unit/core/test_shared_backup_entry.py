"""The standard production entry point installs the same backup router."""

from types import SimpleNamespace

from fastapi.testclient import TestClient

from app import main
from app.domains.auth.dependencies import require_admin
from app.domains.data_backups import platform, runtime


def test_production_entry_uses_shared_backup_routes(monkeypatch, tmp_path):
    monkeypatch.setattr(main, "settings", main.settings.model_copy(
        update={"app_env": "production", "cors_origins": ["https://erp.example"]}))
    configured = SimpleNamespace(state_root=tmp_path)
    monkeypatch.setattr(platform, "UbuntuPlatform", lambda settings: configured)
    monkeypatch.delenv("KITCHENERP_BACKUP_ROOT", raising=False)
    disabled = main.create_app()
    assert "/api/v1/data-backups/status" not in disabled.openapi()["paths"]

    class StartupProbe:
        def __init__(self, selected, settings, _engine):
            assert selected is configured
            self.settings = settings
            self.state = {}
            self.gate = SimpleNamespace(admit=lambda: 0, release=lambda: None)

        def listing(self):
            return []

    monkeypatch.setattr(runtime, "WebTransfer", StartupProbe)
    monkeypatch.setenv("KITCHENERP_BACKUP_ROOT", str(tmp_path))
    app = main.create_app()
    app.dependency_overrides[require_admin] = lambda: object()
    with TestClient(app, base_url="https://erp.example") as client:
        assert client.get("/api/v1/data-backups/status").json() == {
            "enabled": True, "history": [], "missing_media": 0,
        }
        assert client.post("/api/v1/data-backups/export", headers={"Origin": "https://elsewhere.example"}).status_code == 403
        assert client.post("/api/v1/data-backups/export", headers={"Origin": "https://erp.example"}).status_code == 422
    assert (tmp_path / "service.lock").is_file()
