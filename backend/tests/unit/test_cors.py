from fastapi.testclient import TestClient

from app.core.config import Settings
from app.main import create_app


def test_admin_portal_cors_preflight(monkeypatch):
    settings = Settings(
        _env_file=None,
        APP_ENV="development",
        GCP_PROJECT_ID="test-project",
        GCS_DOCUMENT_BUCKET="test-bucket",
    )

    class FakeStorage:
        def close(self):
            pass

        def ping(self):
            return True

    monkeypatch.setattr("app.main.get_settings", lambda: settings)
    monkeypatch.setattr("app.main.get_storage_service", lambda: FakeStorage())

    with TestClient(create_app()) as client:
        response = client.options(
            "/ingestion/tenants",
            headers={
                "Origin": "http://127.0.0.1:5173",
                "Access-Control-Request-Method": "GET",
                "Access-Control-Request-Headers": "x-api-key,x-tenant-id",
            },
        )

    assert response.status_code == 200
    assert response.headers["access-control-allow-origin"] == "http://127.0.0.1:5173"
