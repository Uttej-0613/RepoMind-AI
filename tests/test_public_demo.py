from fastapi.testclient import TestClient

from repomind.api import app
from repomind.llm import answer


def test_demo_rejects_index_mutations_and_disables_provider(monkeypatch):
    monkeypatch.setenv("REPOMIND_PUBLIC_DEMO", "1")
    monkeypatch.setenv("REPOMIND_LLM_API_KEY", "dummy-should-never-be-used")
    monkeypatch.delenv("REPOMIND_API_KEY", raising=False)
    client = TestClient(app)
    assert client.get("/api/health").status_code == 200
    config = client.get("/api/config").json()
    assert config["demo_mode"] is True
    assert config["llm_enabled"] is False
    for route in ["/api/reindex", "/reindex", "/api/import-github", "/api/use-local"]:
        assert client.post(route, json={}).status_code == 403
    assert client.post("/api/chat", content="x" * 8193).status_code == 413
    assert answer("What is the architecture?", [])["mode"] == "evidence"
