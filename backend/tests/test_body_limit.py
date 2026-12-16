from fastapi.testclient import TestClient

from app.core.config import settings
from app.main import app

client = TestClient(app)
OVERSIZED = b"[" + b"0," * settings.max_request_body_bytes + b"0]"


def test_oversized_body_is_rejected_without_auth():
    assert client.post("/ai/analyze-food", content=OVERSIZED).status_code == 413


def test_oversized_chunked_body_is_rejected():
    def chunks():
        for start in range(0, len(OVERSIZED), 8192):
            yield OVERSIZED[start : start + 8192]

    assert client.post("/ai/analyze-food", content=chunks()).status_code == 413


def test_normal_requests_pass_through():
    assert client.get("/health").status_code == 200
    assert client.post("/ai/generate-program", json={"notes": "hi"}).status_code == 401
