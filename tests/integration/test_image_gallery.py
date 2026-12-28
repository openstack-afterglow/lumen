"""Mounted gallery routes against migrated SQL; object transport is synthetic."""

import io
import json
import os
from datetime import UTC, datetime
from decimal import Decimal
from uuid import uuid4

import pytest
from httpx import ASGITransport, AsyncClient

from lumen.auth import get_principal
from lumen.crypto import encrypt_chat_content
from lumen.db import close_db, get_session_factory, init_db
from lumen.main import app
from lumen.models.chat_assets import ChatAsset, ChatRunAsset
from lumen.models.chat_db import ChatUsageLog
from lumen.models.chat_runs import ChatRun
from lumen.services import assets

pytestmark = pytest.mark.integration


async def test_gallery_privacy_keyset_and_owned_output_stream(monkeypatch):
    nonce = uuid4().hex
    owner, project, domain = (f"{prefix}-{nonce}" for prefix in ("owner", "project", "domain"))
    other_project = f"other-{project}"
    runs = sorted(str(uuid4()) for _ in range(5))
    private, shared, cross_project, pending, foreign = runs
    timestamp = datetime(2026, 1, 2, tzinfo=UTC)
    output_id, input_id = str(uuid4()), str(uuid4())
    identity = {"auth_type": "keystone", "credential_class": "keystone", "roles": ["member"],
                "user_id": owner, "project_id": project, "domain_id": domain, "gallery_domain_id": domain,
                "keystone_user_name": "image-owner"}
    monkeypatch.setitem(app.dependency_overrides, get_principal, lambda: identity)
    init_db(os.environ["DATABASE_URL"], pool_size=1, max_overflow=0)
    factory = get_session_factory()

    async def open_object(row):
        assert row.id == output_id
        return assets.AssetDownload(body=io.BytesIO(b"png"), name=row.original_name, mime_type=row.mime_type, size_bytes=3)

    monkeypatch.setattr(assets, "_open_object", open_object)

    async def no_derived(*_args, **_kwargs):
        return None

    async def discard(*_args):
        return None

    monkeypatch.setattr(assets, "open_derived_object", no_derived)
    monkeypatch.setattr(assets, "write_derived_object", discard)
    try:
        async with factory() as session, session.begin():
            for run_id, user, run_project, share, status in (
                (private, owner, project, None, "completed"),
                (shared, owner, project, domain, "completed"),
                (cross_project, owner, other_project, domain, "completed"),
                (pending, owner, project, domain, "running"),
                (foreign, "another-owner", "foreign-project", "foreign-domain", "completed"),
            ):
                session.add(ChatRun(id=run_id, run_scope="image", run_kind="image", project_id=run_project,
                    user_id=user, model_name="gpt-image-2", status=status, created_at=timestamp,
                    image_share_domain_id=share, image_owner_name="image-owner", client_request_id=str(uuid4()),
                    request_fingerprint="gallery", fingerprint_version=1,
                    capability_snapshot={"model_id": 97, "image_model_display_name": "GPT Image 2"},
                    pricing_snapshot={"size": "1024x1024", "quality": "high", "count": 1},
                    request_payload=encrypt_chat_content(json.dumps({"prompt": "Draw a pear", "style": "ink"}))))
            for asset_id in (output_id, input_id):
                session.add(ChatAsset(id=asset_id, project_id=project, user_id=owner, object_key=f"gallery/{asset_id}",
                    original_name="pear.png", mime_type="image/png", size_bytes=3, sha256="0" * 64,
                    status="clean", media_metadata={"width": 1024, "height": 1024}))
            await session.flush()
            for asset_id, purpose in ((output_id, "output"), (input_id, "input")):
                session.add(ChatRunAsset(run_id=shared, asset_id=asset_id, purpose=purpose))
            session.add(ChatUsageLog(run_id=shared, event_id=f"run:{shared}", project_id=project, user_id=owner,
                model_name="gpt-image-2", prompt_tokens=10, completion_tokens=20, pricing_status="priced",
                raw_cost=Decimal("0.04"), credited_cost=Decimal("40")))
        gallery = "/v1/chat/images/gallery"
        shares = "/v1/chat/images/runs"
        output = f"{gallery}/{shared}/assets/{output_id}"
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            mine = (await client.get(gallery, params={"view": "mine"})).json()
            assert [item["run_id"] for item in mine["items"]] == [shared, private]
            assert mine["items"][1]["usage"]["cost_usd"] is None
            assert (await client.put(f"{shares}/{pending}/share", json={"shared": False})).status_code == 404
            assert (await client.put(f"{shares}/{cross_project}/share", json={"shared": False})).status_code == 404
            identity.update(user_id="viewer", project_id=other_project)
            first = (await client.get(gallery, params={"limit": 1})).json()
            assert [item["run_id"] for item in first["items"]] == [cross_project] and first["next"]
            page = (await client.get(gallery, params={"limit": 1, "before": first["next"]})).json()
            assert page["next"] is None
            item, = page["items"]
            assert item["run_id"] == shared and not item["is_mine"] and item["shared"]
            assert item["owner_name"] == "image-owner" and item["model"]["display_name"] == "GPT Image 2"
            assert item["prompt"] == "Draw a pear" and item["options"]["style"] == "ink"
            assert item["usage"]["total_tokens"] == 30 and Decimal(item["usage"]["cost_usd"]) == Decimal("0.04")
            assert [image["url"] for image in item["images"]] == [output]
            downloaded = await client.get(output)
            assert downloaded.content == b"png" and downloaded.headers["cache-control"] == "private, max-age=3600"
            cached = await client.get(output, headers={"If-None-Match": downloaded.headers["etag"]})
            assert cached.status_code == 304 and not cached.content
            # An undecodable source still serves its original bytes, which a browser must not keep.
            unrendered = await client.get(output, params={"variant": "thumb"})
            assert unrendered.content == b"png" and unrendered.headers["cache-control"] == "private, no-store"
            assert (await client.get(f"{gallery}/{shared}/assets/{input_id}")).status_code == 404
            assert (await client.get(f"{gallery}/{private}/assets/{output_id}")).status_code == 404
            assert (await client.put(f"{shares}/{shared}/share", json={"shared": False})).status_code == 404
            assert (await client.get(gallery, params={"before": "invalid"})).status_code == 422
            identity.update(domain_id="another-domain", gallery_domain_id="another-domain")
            assert (await client.get(output)).status_code == 404
            assert (await client.get(gallery)).json()["items"] == []
            identity.update(domain_id=domain, gallery_domain_id=None)
            assert (await client.get(output)).status_code == 404
            assert (await client.get(gallery)).json()["items"] == []
            identity.update(user_id=owner, project_id=project)
            assert (await client.put(f"{shares}/{private}/share", json={"shared": True})).status_code == 422
            identity.update(gallery_domain_id=domain)
            unshared = await client.put(f"{shares}/{shared}/share", json={"shared": False})
            assert unshared.status_code == 200 and not unshared.json()["shared"]
            assert (await client.get(output)).status_code == 200
            identity.update(project_id=other_project)
            assert (await client.get(output)).status_code == 404
            assert [item["run_id"] for item in (await client.get(gallery)).json()["items"]] == [cross_project]
    finally:
        await close_db()
