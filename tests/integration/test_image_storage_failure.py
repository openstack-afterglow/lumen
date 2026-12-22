"""S3 refusals around a chat image: no second paid call, honest hold accounting, and a specific tool result."""

from __future__ import annotations

import json
import logging
import os
import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest
from botocore.exceptions import ClientError
from provider_fixtures import configured_provider
from sqlalchemy import select

from lumen.config import get_settings
from lumen.crypto import decrypt_chat_content
from lumen.db import close_db, get_session_factory, init_db
from lumen.models.chat_assets import ChatAsset, ChatRunAsset
from lumen.models.chat_db import ChatUsageLog, LlmModel
from lumen.models.chat_runs import ChatModelCallReservation, ChatRun, ChatRunEventRow, ChatRunSegment
from lumen.services import assets, usage_rates
from lumen.services.durable_runs import images
from lumen.services.durable_runs.common import _payload
from lumen.services.infrastructure.store import register_worker
from lumen.services.run_store import claim_queued_run
from lumen.services.tool_runtime import image_tool
from lumen.services.tool_runtime.contracts import ToolBindingSession
from lumen.services.tool_runtime.dispatch import context_execute_result
from lumen.services.tools import ToolContext
from lumen.services.worker_routing import use_read_committed

pytestmark = [pytest.mark.integration, pytest.mark.usefixtures("current_project_authority")]

_PNG = b"png"
_RAW = "raw-s3-detail-must-not-leak"


@pytest.mark.parametrize("forbidden_from, code", [
    (1, "image_storage_unavailable"),  # refused at the read-only probe, before any paid call
    (2, "image_result_storage_failed"),  # access lost between the probe and the write
])
async def test_s3_403_ends_the_child_and_the_tool_with_a_specific_code(monkeypatch, caplog, forbidden_from, code):
    nonce = uuid.uuid4().hex
    ownership = {"user_id": f"storage-user-{nonce}", "project_id": f"storage-project-{nonce}"}
    init_db(os.environ["DATABASE_URL"], pool_size=2, max_overflow=0)
    factory = get_session_factory()
    assert factory is not None
    s3_calls, provider_calls, children, counted = [], [], [], []

    class Client:
        """Any call other than HeadBucket is recorded and would fail the assertion below."""

        def head_bucket(self, *, Bucket):
            s3_calls.append("head_bucket")
            if len(s3_calls) >= forbidden_from:
                raise ClientError({"Error": {"Code": "403", "Message": _RAW},
                                   "ResponseMetadata": {"HTTPStatusCode": 403}}, "HeadBucket")

        def __getattr__(self, name):
            return lambda *_args, **_kwargs: s3_calls.append(name)

    async def clean_scan(_path):
        return None

    async def provider_call(_route, *, prompt, **_kwargs):
        provider_calls.append(prompt)
        return images.image_transport.ImageResult([(_PNG, "image/png")])

    async def run_media(run_id):
        registration = await register_worker(
            worker_identity="storage-worker", boot_id=str(uuid.uuid4()), capacity=4, protocol_versions=[1, 2],
            plugin_digest="0" * 64, schema_version=1, workload_classes=["online_media"])
        async with factory() as session, session.begin():
            await use_read_committed(session)
            run = await claim_queued_run(session, run_id, owner="storage-worker", registration_id=registration)
            assert run is not None
        children.append(run.id)
        assert await images.execute_image_run(run.id, owner=run.lease_owner, payload={**_payload(run), **ownership},
            capability_snapshot=run.capability_snapshot, pricing_snapshot=run.pricing_snapshot)

    monkeypatch.setattr(assets, "_asset_config", lambda: {"bucket": "lumen-chat-assets", "encryption": "none"})
    monkeypatch.setattr(assets, "_s3_client", lambda _config: Client())
    # The parser child needs Linux rlimits; the asset ledger and object-store path stay real.
    monkeypatch.setattr(assets, "_inspect_with_bounded_child",
                        lambda *_args, **_kwargs: ("image/png", {"width": 1, "height": 1}))
    monkeypatch.setattr(assets, "scan_file", clean_scan)
    monkeypatch.setattr(images.image_transport, "generate_images", provider_call)
    monkeypatch.setattr(images, "wake_run", run_media)
    monkeypatch.setattr(usage_rates, "record", lambda outcome, **call: counted.append((outcome, call["model"])))
    parent_id = str(uuid.uuid4())
    try:
        async with factory() as session, session.begin():
            provider = configured_provider(name=f"storage-provider-{nonce}", provider_type="openai",
                                           is_active=True, margin_multiplier=Decimal("1"))
            session.add(provider)
            await session.flush()
            model = LlmModel(provider_id=provider.id, model_name="gpt-image-1.5", model_kind="image",
                             media_pricing={"image_variants": {"1024x1024:high": "0.04"}}, is_active=True)
            session.add(model)
            await session.flush()
            model_id = model.id
            session.add(ChatRun(id=parent_id, **ownership, run_scope="temporary", run_kind="completion",
                status="running", lease_expires_at=datetime.now(UTC) + timedelta(seconds=30), model_name="text",
                capability_snapshot={"image_tool_enabled": True}, pricing_snapshot={},
                client_request_id=str(uuid.uuid4()), request_fingerprint="parent", fingerprint_version=1))
        monkeypatch.setattr(get_settings(), "chat_default_image_model_id", model_id)
        context = ToolContext(**ownership, run_id=parent_id, tool_call_id="draw", image_tool_enabled=True,
                              binding_session=ToolBindingSession(), execution_hooks=object())
        paid = code == "image_result_storage_failed"
        with caplog.at_level(logging.INFO):
            first = await context_execute_result(image_tool.NAME, {"prompt": "A violet kite"}, context)
            replay = await context_execute_result(image_tool.NAME, {"prompt": "A violet kite"}, context)
            child_id, = children  # the replay reused the terminal child
        assert first.warning_code == replay.warning_code == code
        assert first.content == replay.content == image_tool._CHILD_FAILURES[code]
        assert provider_calls == (["A violet kite"] if paid else [])
        assert counted == [("error", "gpt-image-1.5")]  # metered once, and not again by the replay
        assert s3_calls == ["head_bucket"] * forbidden_from  # nothing created, written or retried

        async with factory() as session:
            child = await session.get(ChatRun, child_id)
            terminal, = (await session.scalars(select(ChatRunEventRow).where(
                ChatRunEventRow.run_id == child_id, ChatRunEventRow.event_type == "run.failed"))).all()
            hold = await session.get(ChatModelCallReservation, (child_id, "image:1"))
            segment = await session.get(ChatRunSegment, (child_id, "image:1"))
            stored = (await session.scalars(select(ChatAsset).where(ChatAsset.user_id == ownership["user_id"]))).all()
            assert (await session.scalars(select(ChatUsageLog).where(ChatUsageLog.run_id == child_id))).all() == []
            assert (await session.scalars(select(ChatRunAsset).where(ChatRunAsset.run_id == child_id))).all() == []
        payload = json.loads(decrypt_chat_content(terminal.payload))
        assert child.status == "failed" and payload["error_code"] == code
        assert _RAW not in json.dumps(payload) + first.content + caplog.text
        if paid:
            assert hold.status == "unknown" and hold.actual_credits is None
            assert child.reserved_credits == hold.bound_credits > 0
            assert segment.status == "failed" and [row.status for row in stored] == ["failed"]
            assert "storage_status=403" in caplog.text
        else:
            assert hold is None and segment is None and stored == []
            assert child.provider_started_at is None
    finally:
        await close_db()
