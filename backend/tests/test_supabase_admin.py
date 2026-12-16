import httpx
import pytest
from fastapi import HTTPException

from app.core.config import settings
from app.services import supabase_admin
from app.services.supabase_admin import _image_mime

PATH = "11111111-1111-1111-1111-111111111111/33333333-3333-3333-3333-333333333333.jpg"


def _stub_http(monkeypatch, body: bytes) -> list[str]:
    urls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        urls.append(str(request.url))
        return httpx.Response(200, content=body, headers={"content-type": "image/jpeg"})

    real_client = httpx.AsyncClient
    monkeypatch.setattr(settings, "supabase_service_role_key", "test-key")
    monkeypatch.setattr(
        supabase_admin.httpx,
        "AsyncClient",
        lambda **kw: real_client(transport=httpx.MockTransport(handler), **kw),
    )
    return urls


async def test_download_returns_photo(monkeypatch):
    urls = _stub_http(monkeypatch, b"jpeg")
    assert await supabase_admin.download_food_photo(PATH) == (b"jpeg", "image/jpeg")
    assert urls[0].endswith(f"/storage/v1/object/food-photos/{PATH}")


async def test_download_refuses_traversal_even_if_a_caller_forgets(monkeypatch):
    urls = _stub_http(monkeypatch, b"jpeg")
    with pytest.raises(HTTPException) as caught:
        await supabase_admin.download_food_photo("me/../../progress-photos/victim/a.jpg")
    assert caught.value.status_code == 403
    assert urls == []


async def test_download_aborts_on_oversized_photo(monkeypatch):
    _stub_http(monkeypatch, b"x" * (supabase_admin.MAX_PHOTO_BYTES + 1))
    with pytest.raises(HTTPException) as caught:
        await supabase_admin.download_food_photo(PATH)
    assert caught.value.status_code == 413


def test_trusts_real_image_content_type():
    assert _image_mime("user/a.jpg", "image/webp") == "image/webp"


def test_infers_from_extension_when_content_type_is_wrong():
    # Storage records Blob uploads without a type as text/plain — don't forward that.
    assert _image_mime("user/a.jpg", "text/plain") == "image/jpeg"
    assert _image_mime("user/a.png", "") == "image/png"
    assert _image_mime("user/a.webp", "application/octet-stream") == "image/webp"


def test_defaults_to_jpeg_for_unknown_extensions():
    assert _image_mime("user/a", "text/plain") == "image/jpeg"
    assert _image_mime("user/a.bin", "") == "image/jpeg"
