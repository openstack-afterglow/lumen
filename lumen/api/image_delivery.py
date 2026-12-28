"""HTTP representation of an already authorized image asset: validators and private caching.

Asset bytes never change, so a browser may keep them. The cache is private, varies
on every credential header (another sign-in on the same browser does not reuse an
entry), and is short enough that an unshared or deleted image disappears from a
viewer who had already loaded it within the hour.
"""

from __future__ import annotations

from urllib.parse import quote

from fastapi import Response
from fastapi.responses import StreamingResponse

from lumen.models.chat_assets import ChatAsset
from lumen.services import image_previews

CACHE_CONTROL = "private, max-age=3600"
_VARY = "Authorization, X-Auth-Token, X-Project-Id, X-Target-Project-Id, X-API-Key, X-Goog-Api-Key"


def _matching(if_none_match: str | None, etags: set[str]) -> str | None:
    """The first listed validator that names a current representation (weak comparison)."""
    for candidate in (if_none_match or "").split(","):
        value = candidate.strip().removeprefix("W/")
        if value in etags:
            return value
    return None


def _cache_headers(etag: str) -> dict[str, str]:
    return {"Cache-Control": CACHE_CONTROL, "ETag": etag, "Vary": _VARY}


async def image_response(
    asset: ChatAsset, *, variant: str | None, if_none_match: str | None, headers: dict[str, str],
    disposition: str | None = None,
) -> Response:
    """304 without touching storage, or the bytes of the requested representation.

    ``disposition`` is a format string receiving the percent-encoded served filename.
    """
    # A lasting fallback (animation) serves the original under a variant URL with the original's validator.
    matched = _matching(if_none_match, {image_previews.etag(asset, variant), image_previews.etag(asset)})
    if matched is not None:
        return Response(status_code=304, headers={**headers, **_cache_headers(matched)})
    opened = await image_previews.open_image(asset, variant)
    download = opened.download
    response_headers = {**headers, "Content-Length": str(download.size_bytes), "X-Content-Type-Options": "nosniff"}
    response_headers.update(_cache_headers(opened.etag) if opened.stable else {"Cache-Control": "private, no-store"})
    if disposition is not None:
        response_headers["Content-Disposition"] = disposition.format(name=quote(download.name, safe=""))
    return StreamingResponse(download.chunks(), media_type=download.mime_type, headers=response_headers)
