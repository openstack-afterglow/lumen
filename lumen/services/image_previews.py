"""Smaller WebP renditions of clean image assets, kept beside the original object.

A rendition is derived data: it has no database row, its key follows from the
original's key, and it is rendered again whenever it is missing. Authorization is
always decided on the original asset before any of these functions run.
"""

from __future__ import annotations

import asyncio
import io
import logging
import subprocess
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from lumen.models.chat_assets import ChatAsset
from lumen.services import assets
from lumen.services.safe_trace import safe_exception_trace

logger = logging.getLogger(__name__)

Variant = Literal["thumb", "preview"]
# name -> (longest edge in pixels, WebP quality). Changing either needs a new _VERSION.
VARIANTS: dict[str, tuple[int, int]] = {"thumb": (512, 80), "preview": (1600, 85)}
_VERSION = 1
SOURCE_MIMES = frozenset({"image/png", "image/jpeg", "image/webp"})
MIME = "image/webp"
_CHILD_TIMEOUT_SECONDS = 20
_PREWARM_TIMEOUT_SECONDS = 20
# Bounds the decoded images held at once when a page asks for many missing renditions.
_RENDER_SLOTS = asyncio.Semaphore(2)


@dataclass
class ImageDownload:
    """One representation of an image asset; ``stable`` marks bytes a client may keep."""

    download: assets.AssetDownload
    etag: str
    stable: bool = True


def has_renditions(asset: ChatAsset) -> bool:
    return asset.mime_type in SOURCE_MIMES


def variant_key(object_key: str, variant: str) -> str:
    return f"{object_key}.{variant}-v{_VERSION}.webp"


def etag(asset: ChatAsset, variant: str | None = None) -> str:
    """Strong validator known without reading storage: an asset's bytes never change."""
    if variant is not None and has_renditions(asset):
        return f'"{asset.sha256}-{variant}-v{_VERSION}"'
    return f'"{asset.sha256}"'


def filename(asset: ChatAsset, mime_type: str) -> str:
    if mime_type == asset.mime_type:
        return asset.original_name
    return f"{asset.original_name.rsplit('.', 1)[0]}.webp"


def _render(data: bytes, variants: tuple[str, ...]) -> dict[str, bytes]:
    """Run the bounded child; an empty result means the original has to be served."""
    with tempfile.TemporaryDirectory(prefix="lumen-preview-") as directory:
        source = Path(directory) / "source"
        source.write_bytes(data)
        outputs = {name: Path(directory) / f"{name}.webp" for name in variants}
        arguments = [value for name, path in outputs.items()
                     for value in (str(path), str(VARIANTS[name][0]), str(VARIANTS[name][1]))]
        subprocess.run(
            [sys.executable, "-m", "lumen.services.image_preview_child", str(source), *arguments],
            check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=_CHILD_TIMEOUT_SECONDS,
        )
        return {name: path.read_bytes() for name, path in outputs.items() if path.is_file()}


async def _render_and_store(asset: ChatAsset, data: bytes, variants: tuple[str, ...]) -> dict[str, bytes]:
    async with _RENDER_SLOTS:
        rendered = await asyncio.to_thread(_render, data, variants)
    for name, content in rendered.items():
        try:
            await assets.write_derived_object(asset, variant_key(asset.object_key, name), content, MIME)
        except assets.AssetUnavailable as exc:
            # The bytes are still served; the next request renders them again.
            logger.warning("image preview not stored asset_id=%s trace=%s", asset.id, safe_exception_trace(exc))
    return rendered


def _memory_download(asset: ChatAsset, content: bytes) -> assets.AssetDownload:
    return assets.AssetDownload(body=io.BytesIO(content), name=filename(asset, MIME), mime_type=MIME,
                                size_bytes=len(content))


async def open_image(asset: ChatAsset, variant: str | None = None) -> ImageDownload:
    """Open the original or one rendition of an already authorized clean asset.

    A rendition that cannot be produced falls back to the original bytes, so a
    viewer still sees the image; only a lasting fallback is marked stable.
    """
    if variant is None or not has_renditions(asset):
        return ImageDownload(await assets.open_object(asset), etag(asset))
    stored = await assets.open_derived_object(asset, variant_key(asset.object_key, variant),
                                              name=filename(asset, MIME), mime_type=MIME)
    if stored is not None:
        return ImageDownload(stored, etag(asset, variant))
    original = await assets.open_object(asset)
    data = b"".join([chunk async for chunk in original.chunks()])
    try:
        rendered = await _render_and_store(asset, data, (variant,))
    except (OSError, subprocess.SubprocessError) as exc:
        logger.warning("image preview failed asset_id=%s trace=%s", asset.id, safe_exception_trace(exc))
        return ImageDownload(await assets.open_object(asset), etag(asset), stable=False)
    if variant not in rendered:  # animated: the original is the only faithful rendition
        return ImageDownload(await assets.open_object(asset), etag(asset))
    return ImageDownload(_memory_download(asset, rendered[variant]), etag(asset, variant))


async def prewarm(outputs: list[tuple[str, bytes]], *, user_id: str, project_id: str) -> None:
    """Render every rendition of freshly generated outputs from the bytes in memory.

    Best effort and bounded: a failure only means the first viewer renders them.
    """

    async def one(asset_id: str, data: bytes) -> None:
        try:
            asset = await assets.find_download_asset(asset_id=asset_id, user_id=user_id, project_id=project_id)
            if has_renditions(asset):
                await _render_and_store(asset, data, tuple(VARIANTS))
        except Exception as exc:
            logger.warning("image preview prewarm failed asset_id=%s trace=%s", asset_id, safe_exception_trace(exc))

    async def all_outputs() -> None:
        for asset_id, data in outputs:
            await one(asset_id, data)

    try:
        await asyncio.wait_for(all_outputs(), _PREWARM_TIMEOUT_SECONDS)
    except TimeoutError:
        logger.warning("image preview prewarm timed out outputs=%d", len(outputs))
