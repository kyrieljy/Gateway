from fastapi.testclient import TestClient

from app.config import Settings
from app.main import create_app


def test_only_admin_sees_anonymous_gateway_counts():
    settings = Settings(("sample-client",), "sample-admin", l2_key="sample-upstream", l2_model="ark-test")
    with TestClient(create_app(settings)) as client:
        path = "/admin/security/overview"
        assert client.get(path).status_code == 401
        auth = {"Authorization": "Bearer sample-client"}
        assert client.get(path, headers=auth).status_code == 401
        assert client.post("/v1/chat/completions", json={}).status_code == 401
        rejected = client.post("/v1/chat/completions", headers=auth, json={"model":"unknown"})
        assert rejected.status_code == 400
        report = client.get(path, headers={"Authorization":"Bearer sample-admin"})
        assert report.status_code == 200
        assert "no-store" in report.headers["cache-control"]
        assert "sample-" not in report.text
        counts = report.json()["since_start"]
        assert counts["401"] == 3 and counts["general"] == counts["unauthenticated"] == 1
        assert not report.json()["listingo_budgets"]["ark"]["known"]
        for summary in report.json()["reconciliation"].values():
            assert summary["known"] is False and summary["overdue"] is None
