"""Service-role Supabase access (server-side only). Never returns the key."""

import re
from pathlib import Path

import httpx
from fastapi import HTTPException, status

from app.core.config import settings

FOOD_BUCKET = "food-photos"
PHYSIQUE_BUCKET = "progress-photos"
MAX_PHOTO_BYTES = 5 * 1024 * 1024

_UUID = r"[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}"
_PHOTO_PATH = re.compile(rf"({_UUID})/{_UUID}\.jpg")

# Storage metadata can be wrong (e.g. a blob uploaded without a content type is
# recorded as `text/plain`), which makes Gemini treat the image as text. Trust
# the file extension over the stored content-type for image uploads.
_MIME_BY_EXT = {
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".png": "image/png",
    ".webp": "image/webp",
    ".heic": "image/heic",
    ".heif": "image/heif",
}


def owns_photo_path(user_id: str, path: str) -> bool:
    """True only for exactly `{user_id}/{uuid}.jpg`.

    A prefix check is not enough: the path goes into a URL fetched with the
    service-role key, and `..` or `?` would escape the user's folder.
    """
    match = _PHOTO_PATH.fullmatch(path)
    return match is not None and match.group(1) == user_id


def _image_mime(path: str, content_type: str) -> str:
    if content_type.startswith("image/"):
        return content_type
    return _MIME_BY_EXT.get(Path(path).suffix.lower(), "image/jpeg")


async def download_food_photo(path: str) -> tuple[bytes, str]:
    """Fetch a food photo's bytes with the service role. Returns (bytes, mime)."""
    return await _download(FOOD_BUCKET, path)


async def download_progress_photo(path: str) -> tuple[bytes, str]:
    """Fetch a physique photo's bytes with the service role. Returns (bytes, mime)."""
    return await _download(PHYSIQUE_BUCKET, path)


async def _download(bucket: str, path: str) -> tuple[bytes, str]:
    if not _PHOTO_PATH.fullmatch(path):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Invalid photo path.")
    if not settings.supabase_service_role_key:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Storage is not configured on the server.",
        )
    url = f"{settings.supabase_url}/storage/v1/object/{bucket}/{path}"
    headers = {
        "Authorization": f"Bearer {settings.supabase_service_role_key}",
        "apikey": settings.supabase_service_role_key,
    }
    async with httpx.AsyncClient(timeout=30) as client:
        async with client.stream("GET", url, headers=headers) as response:
            if response.status_code == 404:
                raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Photo not found.")
            response.raise_for_status()
            content = bytearray()
            async for chunk in response.aiter_bytes():
                content += chunk
                if len(content) > MAX_PHOTO_BYTES:
                    raise HTTPException(
                        status_code=status.HTTP_413_CONTENT_TOO_LARGE,
                        detail="Photo is too large.",
                    )
    content_type = response.headers.get("content-type", "").split(";")[0].strip()
    return bytes(content), _image_mime(path, content_type)
