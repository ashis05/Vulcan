import pytest
from fastapi.testclient import TestClient

from app.core import quotas
from app.core.auth import get_current_user
from app.main import app
from app.schemas import FoodEstimate
from app.services import ai_log, gemini, supabase_admin

USER_ID = "11111111-1111-1111-1111-111111111111"
OTHER_ID = "22222222-2222-2222-2222-222222222222"
PHOTO = "33333333-3333-3333-3333-333333333333"

client = TestClient(app)

ESTIMATE = FoodEstimate(
    name="Dal tadka",
    serving_description="1 bowl, ~200 g",
    calories=180,
    protein_g=9,
    carbs_g=28,
    fat_g=3,
    confidence="medium",
    notes="Assumes 1 tsp ghee.",
)


@pytest.fixture(autouse=True)
def _clear_overrides():
    yield
    app.dependency_overrides.clear()


@pytest.fixture(autouse=True)
def releases(monkeypatch) -> list:
    """Capture quota refunds instead of touching the database."""
    calls: list = []
    monkeypatch.setattr(quotas, "release_usage", lambda *a, **k: calls.append(a))
    monkeypatch.setattr(quotas, "register_attempt", lambda *a, **k: True)
    return calls


def _auth():
    app.dependency_overrides[get_current_user] = lambda: USER_ID


def _capture_log(monkeypatch) -> list:
    entries: list = []

    def fake_log(user_id, feature, status, **kwargs):
        entries.append({"user_id": user_id, "feature": feature, "status": status, **kwargs})

    monkeypatch.setattr(ai_log, "log_call", fake_log)
    return entries


def _stub_storage(monkeypatch):
    async def fake_download(path: str):
        return b"image-bytes", "image/jpeg"

    monkeypatch.setattr(supabase_admin, "download_food_photo", fake_download)


def _stub_gemini(monkeypatch, result=None, error: Exception | None = None):
    async def fake_analyze(image_bytes, mime_type, hint=None):
        if error is not None:
            raise error
        return result

    monkeypatch.setattr(gemini, "analyze_food_image", fake_analyze)


def test_analyze_food_requires_auth():
    response = client.post("/ai/analyze-food", json={"photo_path": f"{USER_ID}/{PHOTO}.jpg"})
    assert response.status_code == 401


def test_analyze_food_success(monkeypatch):
    _auth()
    _stub_storage(monkeypatch)
    monkeypatch.setattr(quotas, "increment_usage", lambda *a, **k: True)
    _stub_gemini(monkeypatch, result=gemini.FoodAnalysis(ESTIMATE, 120, 40))
    entries = _capture_log(monkeypatch)

    response = client.post(
        "/ai/analyze-food",
        json={"photo_path": f"{USER_ID}/{PHOTO}.jpg"},
    )

    assert response.status_code == 200
    body = response.json()
    assert body["name"] == "Dal tadka"
    assert body["calories"] == 180
    assert entries[0]["status"] == "ok"
    assert entries[0]["prompt_tokens"] == 120


def test_quota_exceeded_returns_429(monkeypatch):
    _auth()
    _stub_storage(monkeypatch)
    monkeypatch.setattr(quotas, "increment_usage", lambda *a, **k: False)
    _stub_gemini(monkeypatch, result=gemini.FoodAnalysis(ESTIMATE, 1, 1))

    response = client.post("/ai/analyze-food", json={"photo_path": f"{USER_ID}/{PHOTO}.jpg"})

    assert response.status_code == 429
    detail = response.json()["detail"]
    assert detail["error"] == "quota_exceeded"
    assert "resets_at" in detail


def test_refusal_maps_to_422(monkeypatch):
    _auth()
    _stub_storage(monkeypatch)
    monkeypatch.setattr(quotas, "increment_usage", lambda *a, **k: True)
    _stub_gemini(monkeypatch, error=gemini.GeminiRefusal("no content"))
    entries = _capture_log(monkeypatch)

    response = client.post("/ai/analyze-food", json={"photo_path": f"{USER_ID}/{PHOTO}.jpg"})

    assert response.status_code == 422
    assert entries[0]["status"] == "refused"


def test_malformed_response_maps_to_502(monkeypatch):
    _auth()
    _stub_storage(monkeypatch)
    monkeypatch.setattr(quotas, "increment_usage", lambda *a, **k: True)
    _stub_gemini(monkeypatch, error=gemini.GeminiParseError("bad json"))
    entries = _capture_log(monkeypatch)

    response = client.post("/ai/analyze-food", json={"photo_path": f"{USER_ID}/{PHOTO}.jpg"})

    assert response.status_code == 502
    assert entries[0]["status"] == "error"


def test_failed_scan_gives_the_turn_back(monkeypatch, releases):
    _auth()
    _stub_storage(monkeypatch)
    monkeypatch.setattr(quotas, "increment_usage", lambda *a, **k: True)
    _stub_gemini(monkeypatch, error=gemini.GeminiUnavailable("busy"))
    _capture_log(monkeypatch)

    response = client.post("/ai/analyze-food", json={"photo_path": f"{USER_ID}/{PHOTO}.jpg"})

    assert response.status_code == 503
    assert len(releases) == 1
    assert releases[0][:2] == (USER_ID, "food")


def test_successful_scan_keeps_the_turn(monkeypatch, releases):
    _auth()
    _stub_storage(monkeypatch)
    monkeypatch.setattr(quotas, "increment_usage", lambda *a, **k: True)
    _stub_gemini(monkeypatch, result=gemini.FoodAnalysis(ESTIMATE, 1, 1))
    _capture_log(monkeypatch)

    response = client.post("/ai/analyze-food", json={"photo_path": f"{USER_ID}/{PHOTO}.jpg"})

    assert response.status_code == 200
    assert releases == []


def test_photo_path_must_belong_to_caller(monkeypatch):
    _auth()
    monkeypatch.setattr(quotas, "increment_usage", lambda *a, **k: True)

    response = client.post("/ai/analyze-food", json={"photo_path": f"{OTHER_ID}/{PHOTO}.jpg"})

    assert response.status_code == 403


@pytest.mark.parametrize(
    "path",
    [
        f"{USER_ID}/../{OTHER_ID}/{PHOTO}.jpg",
        f"{USER_ID}/../../progress-photos/{OTHER_ID}/{PHOTO}.jpg",
        f"{USER_ID}/../../../../../rest/v1/profiles?select=id",
        f"{USER_ID}/%2e%2e/{OTHER_ID}/{PHOTO}.jpg",
        f"{USER_ID}/{PHOTO}.jpg?x=1",
        f"{USER_ID}/{PHOTO}.jpg\n",
    ],
)
def test_path_traversal_is_rejected_before_any_work(monkeypatch, path):
    _auth()

    def fail(*_args, **_kwargs):
        raise AssertionError("must be rejected before quota or storage")

    monkeypatch.setattr(quotas, "increment_usage", fail)
    monkeypatch.setattr(supabase_admin, "download_food_photo", fail)

    response = client.post("/ai/analyze-food", json={"photo_path": path})

    assert response.status_code == 403


def test_attempt_cap_stops_repeated_failures(monkeypatch, releases):
    _auth()
    monkeypatch.setattr(quotas, "increment_usage", lambda *a, **k: True)
    monkeypatch.setattr(quotas, "register_attempt", lambda *a, **k: False)

    async def fail(_path):
        raise AssertionError("must not download once attempts are used up")

    monkeypatch.setattr(supabase_admin, "download_food_photo", fail)

    response = client.post("/ai/analyze-food", json={"photo_path": f"{USER_ID}/{PHOTO}.jpg"})

    assert response.status_code == 429
    assert response.json()["detail"]["error"] == "quota_exceeded"
    assert len(releases) == 1


def test_long_hint_is_rejected():
    _auth()
    response = client.post(
        "/ai/analyze-food", json={"photo_path": f"{USER_ID}/{PHOTO}.jpg", "hint": "x" * 301}
    )
    assert response.status_code == 422
