"""WebP renditions and cacheable image responses; object storage is an in-memory fake."""

from __future__ import annotations

import io
import subprocess
from types import SimpleNamespace

import pytest
from botocore.exceptions import ClientError
from fastapi import FastAPI
from fastapi.testclient import TestClient
from PIL import Image

from lumen.api import assets as asset_api
from lumen.auth import get_principal
from lumen.service_authority import SERVICE_CAPABILITIES
from lumen.services import assets, image_previews

_ASSET_ID = "f6d18ec7-c8d8-4db8-9bd7-2dceb0f0f68e"
_URL = f"/api/v1/chat/assets/{_ASSET_ID}/download"


def _encoded(image: Image.Image, image_format: str, **options) -> bytes:
    output = io.BytesIO()
    image.save(output, image_format, **options)
    return output.getvalue()


def _png(size=(1536, 1024), color=(200, 30, 30)) -> bytes:
    return _encoded(Image.new("RGB", size, color), "PNG")


class Store:
    """The S3 calls the service makes, with the bucket as a dict."""

    def __init__(self, objects: dict[str, bytes]):
        self.objects = dict(objects)
        self.gets: list[str] = []
        self.puts: list[dict] = []
        self.fail_put = False

    def get_object(self, *, Bucket, Key):
        self.gets.append(Key)
        if Key not in self.objects:
            raise ClientError({"Error": {"Code": "NoSuchKey"}}, "GetObject")
        return {"Body": io.BytesIO(self.objects[Key]), "ContentLength": len(self.objects[Key])}

    def put_object(self, *, Bucket, Key, Body, **params):
        if self.fail_put:
            raise ClientError({"Error": {"Code": "AccessDenied"}}, "PutObject")
        self.puts.append({"Bucket": Bucket, "Key": Key, **params})
        self.objects[Key] = Body


def _asset(data: bytes, mime_type="image/png", name="image-1.png"):
    return SimpleNamespace(
        id=_ASSET_ID, user_id="user-1", project_id="project-1", status="clean", object_key="chat-assets/one",
        bucket_name="bucket-1", mime_type=mime_type, size_bytes=len(data), sha256="a" * 64,
        **{"original_name": name},
    )


@pytest.fixture
def stored(monkeypatch):
    def install(data: bytes, **kwargs):
        asset = _asset(data, **kwargs)
        store = Store({asset.object_key: data})
        monkeypatch.setattr(assets, "_asset_config", lambda: {"bucket": "fallback", "encryption": "AES256"})
        monkeypatch.setattr(assets, "_s3_client", lambda _config: store)

        async def owned(*, asset_id, user_id, project_id, lock=False):
            if (asset_id, user_id, project_id) != (asset.id, asset.user_id, asset.project_id):
                raise assets.AssetError("asset forbidden")
            return asset

        monkeypatch.setattr(assets, "_owned_asset", owned)
        return asset, store

    return install


@pytest.fixture
def principal():
    return {"user_id": "user-1", "project_id": "project-1", "auth_type": "keystone",
            "roles": ["member", *sorted(SERVICE_CAPABILITIES)], "is_system_admin": False}


@pytest.fixture
def client(principal):
    app = FastAPI()
    app.include_router(asset_api.router, prefix="/api/v1/chat")
    app.dependency_overrides[get_principal] = lambda: principal
    return TestClient(app)


async def _body(opened: image_previews.ImageDownload) -> bytes:
    return b"".join([chunk async for chunk in opened.download.chunks()])


def test_child_renders_bounded_webp_without_enlarging_and_keeps_transparency():
    rendered = image_previews._render(_png(), ("thumb", "preview"))
    sizes = {name: Image.open(io.BytesIO(data)) for name, data in rendered.items()}
    assert {name: (image.format, image.size) for name, image in sizes.items()} == {
        "thumb": ("WEBP", (512, 341)), "preview": ("WEBP", (1536, 1024))}

    clear = _encoded(Image.new("RGBA", (40, 20), (0, 0, 0, 0)), "PNG")
    thumb = Image.open(io.BytesIO(image_previews._render(clear, ("thumb",))["thumb"]))
    assert thumb.size == (40, 20) and thumb.convert("RGBA").getpixel((0, 0))[3] == 0


def test_child_applies_camera_orientation_and_leaves_animation_alone():
    exif = Image.Exif()
    exif[274] = 6  # rotate a quarter turn
    jpeg = _encoded(Image.new("RGB", (60, 30), "white"), "JPEG", exif=exif.tobytes())
    assert Image.open(io.BytesIO(image_previews._render(jpeg, ("thumb",))["thumb"])).size == (30, 60)

    frames = [Image.new("RGB", (8, 8), color) for color in ("red", "blue")]
    animated = _encoded(frames[0], "WEBP", save_all=True, append_images=frames[1:], duration=100)
    assert image_previews._render(animated, ("thumb", "preview")) == {}


def test_child_refuses_bytes_that_are_not_a_supported_image():
    with pytest.raises(subprocess.CalledProcessError):
        image_previews._render(b"not an image", ("thumb",))


async def test_missing_rendition_is_rendered_once_then_served_from_storage(stored):
    asset, store = stored(_png())

    first = await image_previews.open_image(asset, "thumb")
    content = await _body(first)
    key = "chat-assets/one.thumb-v1.webp"

    assert store.objects[key] == content and Image.open(io.BytesIO(content)).size == (512, 341)
    assert store.puts == [{"Bucket": "bucket-1", "Key": key, "ContentType": "image/webp",
                           "ServerSideEncryption": "AES256"}]
    assert (first.download.mime_type, first.download.name, first.download.size_bytes) == (
        "image/webp", "image-1.webp", len(content))
    assert first.stable and first.etag == f'"{"a" * 64}-thumb-v1"'

    store.gets.clear()
    second = await image_previews.open_image(asset, "thumb")
    assert await _body(second) == content and store.gets == [key] and len(store.puts) == 1


async def test_store_failure_still_serves_the_rendition(stored):
    asset, store = stored(_png())
    store.fail_put = True

    opened = await image_previews.open_image(asset, "preview")

    assert opened.download.mime_type == "image/webp" and len(await _body(opened)) == opened.download.size_bytes


async def test_render_failure_serves_the_source_and_forbids_keeping_it(stored):
    asset, _store = stored(b"not an image")

    opened = await image_previews.open_image(asset, "thumb")

    assert await _body(opened) == b"not an image"
    assert not opened.stable and opened.etag == f'"{"a" * 64}"'


async def test_vector_images_are_never_rasterized(stored):
    asset, store = stored(b"<svg/>", mime_type="image/svg+xml", name="image-1.svg")

    opened = await image_previews.open_image(asset, "thumb")

    assert await _body(opened) == b"<svg/>" and store.gets == ["chat-assets/one"] and not store.puts


async def test_prewarm_stores_every_rendition_and_never_raises(stored):
    asset, store = stored(_png())

    await image_previews.prewarm([(asset.id, _png())], user_id="user-1", project_id="project-1")
    assert sorted(store.objects) == [
        "chat-assets/one", "chat-assets/one.preview-v1.webp", "chat-assets/one.thumb-v1.webp"]
    assert "chat-assets/one" not in store.gets  # rendered from the bytes in memory

    await image_previews.prewarm([(asset.id, b"broken")], user_id="user-1", project_id="project-1")
    await image_previews.prewarm([(asset.id, _png())], user_id="someone-else", project_id="project-1")


def test_download_caches_privately_and_revalidates_without_reading_storage(stored, client):
    data = _png()
    _asset_row, store = stored(data)

    response = client.get(_URL)

    assert response.content == data
    assert response.headers["cache-control"] == "private, max-age=3600"
    assert response.headers["etag"] == f'"{"a" * 64}"'
    assert "Authorization" in response.headers["vary"] and "X-Project-Id" in response.headers["vary"]
    assert response.headers["content-length"] == str(len(data))
    assert response.headers["x-content-type-options"] == "nosniff"
    assert response.headers["content-disposition"].endswith("filename*=UTF-8''image-1.png")

    thumb = client.get(_URL, params={"variant": "thumb"})
    assert thumb.headers["content-type"] == "image/webp" and len(thumb.content) < len(data)
    assert thumb.headers["content-disposition"].endswith("filename*=UTF-8''image-1.webp")
    assert thumb.headers["etag"] != response.headers["etag"]

    store.gets.clear()
    for variant, etag in ((None, response.headers["etag"]), ("thumb", f'W/{thumb.headers["etag"]}')):
        cached = client.get(_URL, params={"variant": variant} if variant else None,
                            headers={"If-None-Match": f'"other", {etag}'})
        assert cached.status_code == 304 and not cached.content
        assert cached.headers["cache-control"] == "private, max-age=3600"
    assert store.gets == []

    stale = client.get(_URL, params={"variant": "preview"}, headers={"If-None-Match": thumb.headers["etag"]})
    assert stale.status_code == 200 and stale.headers["content-type"] == "image/webp"


def test_validator_never_bypasses_ownership(stored, client, principal):
    stored(_png())
    etag = client.get(_URL).headers["etag"]
    principal["user_id"] = "someone-else"

    response = client.get(_URL, headers={"If-None-Match": etag})

    assert response.status_code == 403 and "etag" not in response.headers


def test_unknown_variant_is_rejected(stored, client):
    stored(_png())

    assert client.get(_URL, params={"variant": "huge"}).status_code == 422
