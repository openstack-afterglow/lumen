"""Deterministic Drover/Keystone HTTP contracts; no cloud access or credentials."""
from __future__ import annotations

import asyncio
import json
import ssl
from datetime import UTC, datetime, timedelta
from uuid import UUID

import httpx
import pytest

from lumen.services.infrastructure import drover as d

PROJECT = "project-lumen"
USER = "user-lumen"
KEY = str(UUID(int=1))
CLUSTER = str(UUID(int=2))
OPERATION = str(UUID(int=3))
INTENT = {"name": "lumen-tools-g1", "agent_count": 2, "allowed_cidrs": ["192.0.2.23/24"]}
TOKEN = "sensitive-keystone-token"
PASSWORD = "sensitive-password"


class Chunks(httpx.AsyncByteStream):
    def __init__(self, *chunks, error=None, close_error=None):
        self.chunks, self.error, self.close_error = chunks, error, close_error
        self.closed = False

    async def __aiter__(self):
        for chunk in self.chunks:
            yield chunk
        if self.error:
            raise self.error

    async def aclose(self):
        self.closed = True
        if self.close_error:
            raise self.close_error


def event(**updates):
    data = {"step": "security_group", "progress": 10, "message": "private provider detail",
            "cluster_id": CLUSTER, "operation_id": OPERATION, "sequence": 1}
    data.update(updates)
    return b"data: " + json.dumps(data).encode() + b"\n\n"


def operation(**updates):
    data = {"id": OPERATION, "project_id": PROJECT, "cluster_id": CLUSTER,
            "kind": "create", "status": "WAITING_CALLBACK", "idempotency_key": KEY,
            "request_hash": d.cluster_request_hash(INTENT), "error": "private provider error"}
    data.update(updates)
    return data


class API:
    def __init__(self):
        self.calls = []
        self.auth_body = None
        self.auth_data = {"token": {
            "project": {"id": PROJECT}, "user": {"id": USER, "name": "lumen-service", "domain": {"name": "Default"}},
            "expires_at": "2099-01-01T00:00:00Z", "methods": ["password"],
        }}
        self.create_stream = Chunks(b": " + b" " * 2048 + b"\n\n", event())
        self.create_status = 200
        self.create_headers = {"content-type": "text/event-stream; charset=utf-8", "content-encoding": "identity"}
        self.operation_data = operation()
        self.operation_status = 200
        self.auth_count = 0

    async def __call__(self, request):
        self.calls.append(request)
        if request.url.host == "identity.test":
            assert request.method == "POST" and request.url.path == "/v3/auth/tokens"
            assert "x-auth-token" not in request.headers
            self.auth_count += 1
            self.auth_body = json.loads(request.content)
            return httpx.Response(201, json=self.auth_data, headers={"X-Subject-Token": TOKEN})
        assert request.url.host == "drover.test"
        assert request.headers["X-Auth-Token"] == TOKEN
        assert request.headers["Accept-Encoding"] == "identity"
        if request.method == "POST":
            assert request.url.path == "/v1/clusters/async"
            assert request.headers["Idempotency-Key"] == KEY
            assert json.loads(request.content) == d.canonical_cluster_intent(INTENT)
            return httpx.Response(self.create_status, stream=self.create_stream, headers=self.create_headers)
        assert request.method == "GET" and request.url.path == f"/v1/operations/{OPERATION}"
        return httpx.Response(self.operation_status, json=self.operation_data)


@pytest.fixture
def make_client(monkeypatch):
    context = ssl.create_default_context()
    seen_ca = []

    def verified_context(*, cafile):
        seen_ca.append(cafile)
        return context

    monkeypatch.setattr(d.ssl, "create_default_context", verified_context)

    def build(api, **updates):
        args = {"auth_url": "https://identity.test/v3", "user_id": USER,
                "password": PASSWORD, "project_id": PROJECT, "ca_file": "/controller/drover-ca.pem",
                "transport": httpx.MockTransport(api)}
        args.update(updates)
        client = d.DroverClient("https://drover.test", **args)
        assert seen_ca[-1] == "/controller/drover-ca.pem"
        assert client._http.follow_redirects is False
        assert client._http._trust_env is False
        return client

    return build


def assert_sanitized(error):
    assert PASSWORD not in str(error) and TOKEN not in str(error)
    assert "private" not in str(error)
    assert error.__suppress_context__


def test_canonical_intent_matches_committed_drover_request_hash():
    expected = {"name": "lumen-tools-g1", "agent_count": 2, "agent_flavor_id": None,
                "network_id": None, "key_name": None, "os_type": "ubuntu",
                "allowed_cidrs": ["192.0.2.0/24"], "template_id": None,
                "master_count": 1, "stampede_enabled": True}
    assert d.canonical_cluster_intent(INTENT) == expected
    # Computed from compute_request_hash(CreateK3sClusterRequest(...)) at Drover
    # dc8dbe57359989f686da9db39343c3b1bf676ea4, not from Lumen's defaults.
    assert d.cluster_request_hash(INTENT) == "87e85cf6e684f974fa4dcfbbf6d604129f3646e5c6294c6ed3eaf8d656e7a9c5"
    assert INTENT["allowed_cidrs"] == ["192.0.2.23/24"]


@pytest.mark.parametrize("intent", [
    {}, {"name": ""},
    {"name": "tools", "unexpected": "ignored-by-upstream"}, {"name": "tools", "agent_count": True},
    {"name": "tools", "agent_count": 11}, {"name": "tools", "master_count": 2},
    {"name": "tools", "allowed_cidrs": ["not-cidr"]}, {"name": "tools", "stampede_enabled": "true"},
    {"name": "tools", "network_id": "../../admin"}, {"name": "tools", "allowed_cidrs": ["::/0"] * 21},
])
def test_invalid_intent_fails_before_io(intent):
    with pytest.raises(d.DroverError, match="drover_invalid_intent"):
        d.canonical_cluster_intent(intent)


async def test_create_receipt_detaches_and_observe_binds_durable_identity(make_client):
    api = API()
    async with make_client(api) as client:
        receipt = await client.create_cluster(INTENT, idempotency_key=KEY)
        assert receipt == d.DroverCreateReceipt(CLUSTER, OPERATION)
        assert api.create_stream.closed
        observed = await client.observe_operation(OPERATION, idempotency_key=KEY, cluster_id=CLUSTER,
                                                   request_hash=d.cluster_request_hash(INTENT))
        assert observed.status == "WAITING_CALLBACK" and not observed.terminal
        assert "private" not in repr(observed)
        assert api.auth_count == 1
        assert client._token is not None and TOKEN not in repr(client._token)
    assert client._token is None and client._password == ""
    assert api.auth_body == {"auth": {"identity": {"methods": ["password"], "password": {
        "user": {"id": USER, "password": PASSWORD},
    }}, "scope": {"project": {"id": PROJECT}}}}


async def test_username_password_auth_has_project_scope_and_domain(make_client):
    api = API()
    async with make_client(api, user_id=None, username="lumen-service") as client:
        await client.create_cluster(INTENT, idempotency_key=KEY)
    user = api.auth_body["auth"]["identity"]["password"]["user"]
    assert user == {"name": "lumen-service", "domain": {"name": "Default"}, "password": PASSWORD}
    assert api.auth_body["auth"]["scope"] == {"project": {"id": PROJECT}}


@pytest.mark.parametrize("changes", [
    {"project": {"id": "other-project"}}, {"user": {"id": "other-user"}},
    {"expires_at": "2000-01-01T00:00:00Z"}, {"expires_at": "2099-01-01T00:00:00"},
    {"system": {"all": True}}, {"domain": {"id": "domain"}}, {"methods": ["token"]},
    {"expires_at": {"private": PASSWORD}},
])
async def test_auth_response_must_match_service_identity_before_create(make_client, changes):
    api = API()
    api.auth_data["token"].update(changes)
    async with make_client(api) as client:
        with pytest.raises(d.DroverError) as raised:
            await client.create_cluster(INTENT, idempotency_key=KEY)
    assert len(api.calls) == 1
    assert_sanitized(raised.value)


async def test_auth_renewal_serializes_and_replaces_expiring_token(make_client):
    api = API()
    async with make_client(api) as client:
        await asyncio.gather(*(client.observe_operation(OPERATION, idempotency_key=KEY) for _ in range(5)))
        assert api.auth_count == 1
        client._token = d._Token(TOKEN, datetime.now(UTC) + timedelta(seconds=30))
        await client.observe_operation(OPERATION, idempotency_key=KEY)
        assert api.auth_count == 2


@pytest.mark.parametrize("status", [301, 307, 400, 401, 403, 409, 422, 429, 500, 503])
async def test_create_http_failure_is_unknown_without_retry_or_redirect(make_client, status):
    api = API()
    api.create_status = status
    api.create_headers["location"] = "https://untrusted.test/steal"
    async with make_client(api) as client:
        with pytest.raises(d.DroverOutcomeUnknown) as raised:
            await client.create_cluster(INTENT, idempotency_key=KEY)
    assert len(api.calls) == 2 and raised.value.status == status and raised.value.receipt is None
    assert_sanitized(raised.value)


@pytest.mark.parametrize("stream", [
    Chunks(error=httpx.ReadTimeout("private " + PASSWORD)),
    Chunks(event()[:-1]),
    Chunks(event(operation_id=None)),
    Chunks(event(cluster_id="../../private")),
    Chunks(b"data: {\"operation_id\":\"private\",\"operation_id\":null}\n\n"),
    Chunks(b"data: []\n\n"),
    Chunks(b"data: {\"x\":NaN}\n\n"),
    Chunks(b"data: " + b"x" * (d._MAX_EVENT + 1)),
    Chunks(b": heartbeat\n\n" * (d._MAX_BODY // 10)),
    Chunks(b"not-sse\n\n"),
])
async def test_dropped_malformed_or_oversize_stream_never_fabricates_receipt(make_client, stream):
    api = API()
    api.create_stream = stream
    async with make_client(api) as client:
        with pytest.raises(d.DroverOutcomeUnknown) as raised:
            await client.create_cluster(INTENT, idempotency_key=KEY)
    assert raised.value.receipt is None and len(api.calls) == 2
    assert stream.closed
    assert_sanitized(raised.value)


async def test_sse_accepts_crlf_multiline_and_split_network_chunks(make_client):
    api = API()
    body = (b": heartbeat\r\n\r\nevent: progress\r\nid: 1\r\n"
            + b"data: {\"cluster_id\": \"" + CLUSTER.encode() + b"\",\r\n"
            + b"data: \"operation_id\": \"" + OPERATION.encode() + b"\"}\r\n\r\n")
    api.create_stream = Chunks(*(body[index:index + 3] for index in range(0, len(body), 3)))
    async with make_client(api) as client:
        assert await client.create_cluster(INTENT, idempotency_key=KEY) == d.DroverCreateReceipt(CLUSTER, OPERATION)


async def test_close_failure_after_receipt_preserves_exact_identifiers(make_client):
    api = API()
    api.create_stream = Chunks(event(), close_error=httpx.ReadError("private " + TOKEN))
    async with make_client(api) as client:
        with pytest.raises(d.DroverOutcomeUnknown) as raised:
            await client.create_cluster(INTENT, idempotency_key=KEY)
    assert raised.value.receipt == d.DroverCreateReceipt(CLUSTER, OPERATION)
    assert_sanitized(raised.value)


async def test_transport_failure_before_response_remains_unknown(make_client):
    api = API()

    async def handler(request):
        if request.url.host == "drover.test":
            api.calls.append(request)
            raise httpx.ConnectError("private " + PASSWORD, request=request)
        return await api(request)

    async with make_client(handler) as client:
        with pytest.raises(d.DroverOutcomeUnknown) as raised:
            await client.create_cluster(INTENT, idempotency_key=KEY)
    assert len(api.calls) == 2
    assert_sanitized(raised.value)


async def test_whole_stream_deadline_bounds_heartbeat_wait(make_client):
    api = API()

    class NeverReceipt(Chunks):
        async def __aiter__(self):
            yield b": heartbeat\n\n"
            await asyncio.Event().wait()

    api.create_stream = NeverReceipt()
    async with make_client(api, create_timeout=0.01) as client:
        with pytest.raises(d.DroverOutcomeUnknown):
            await client.create_cluster(INTENT, idempotency_key=KEY)
    assert api.create_stream.closed


@pytest.mark.parametrize("changes", [
    {"id": str(UUID(int=99))}, {"cluster_id": str(UUID(int=99))},
    {"project_id": "another-project"}, {"idempotency_key": "different-key"},
    {"request_hash": "0" * 64}, {"kind": "delete"}, {"status": "ACTIVE"},
    {"status": ["SUCCEEDED"]}, {"cluster_id": None}, {"request_hash": None},
])
async def test_operation_identity_mismatch_fails_closed(make_client, changes):
    api = API()
    api.operation_data.update(changes)
    async with make_client(api) as client:
        with pytest.raises(d.DroverError):
            await client.observe_operation(OPERATION, idempotency_key=KEY, cluster_id=CLUSTER,
                                           request_hash=d.cluster_request_hash(INTENT))
    assert all(request.method == "GET" for request in api.calls[1:])


async def test_recovery_without_operation_id_never_posts_or_authenticates(make_client):
    api = API()
    async with make_client(api) as client:
        with pytest.raises(d.DroverOutcomeUnknown) as raised:
            await client.recover_create(operation_id=None, idempotency_key=KEY, cluster_id=CLUSTER)
    assert api.calls == [] and raised.value.receipt is None


async def test_recovery_known_operation_only_gets_and_accepts_terminal_failure(make_client):
    api = API()
    api.operation_data["status"] = "FAILED"
    async with make_client(api) as client:
        recovered = await client.recover_create(operation_id=OPERATION, idempotency_key=KEY,
                                                cluster_id=CLUSTER, request_hash=d.cluster_request_hash(INTENT))
    assert recovered.terminal and recovered.status == "FAILED"
    assert [request.method for request in api.calls] == ["POST", "GET"]
    assert "error" not in recovered.__dict__


async def test_missing_operation_is_not_absence_proof_or_create_permission(make_client):
    api = API()
    api.operation_status = 404
    async with make_client(api) as client:
        with pytest.raises(d.DroverError, match="drover_operation_unavailable"):
            await client.recover_create(operation_id=OPERATION, idempotency_key=KEY)
    assert len(api.calls) == 2


@pytest.mark.parametrize("headers", [
    {"content-type": "application/json"},
    {"content-type": "text/event-stream", "content-encoding": "gzip"},
])
async def test_create_rejects_wrong_media_type_or_compression(make_client, headers):
    api = API()
    api.create_headers = headers
    async with make_client(api) as client:
        with pytest.raises(d.DroverOutcomeUnknown):
            await client.create_cluster(INTENT, idempotency_key=KEY)


@pytest.mark.parametrize("endpoint", [
    "http://drover.test", "https://user:private@drover.test", "https://drover.test/private",
    "https://drover.test?secret=private", "https://drover.test/#private", "https://drover.test:0",
    "https://drover.test\\private", "https://drover.test/\n",
])
def test_only_explicit_https_service_origins_are_accepted(endpoint):
    with pytest.raises(d.DroverError, match="drover_invalid_endpoint"):
        d.DroverClient(endpoint, auth_url="https://identity.test/v3", user_id=USER,
                       password=PASSWORD, project_id=PROJECT, ca_file="unused")


@pytest.mark.parametrize("key", ["", "contains whitespace", "../private", "x" * 129, "x\r\nHeader: private"])
async def test_invalid_idempotency_keys_never_reach_network(make_client, key):
    api = API()
    async with make_client(api) as client:
        with pytest.raises(d.DroverError, match="drover_invalid_idempotency_key"):
            await client.create_cluster(INTENT, idempotency_key=key)
    assert not api.calls


@pytest.mark.parametrize("status", [301, 401, 403, 429, 500, 503])
async def test_auth_refusal_never_sends_create_or_retries(make_client, status):
    calls = []

    async def refused(request):
        calls.append(request)
        return httpx.Response(status, json={"private": PASSWORD},
                              headers={"Location": "https://untrusted.test/private"})

    async with make_client(refused) as client:
        with pytest.raises(d.DroverError) as raised:
            await client.create_cluster(INTENT, idempotency_key=KEY)
    assert not isinstance(raised.value, d.DroverOutcomeUnknown)
    assert raised.value.status == status and len(calls) == 1
    assert PASSWORD not in str(raised.value)


@pytest.mark.parametrize("body", [
    b'{"token": {}, "token": {}}', b'{"token": NaN}', b'[]',
    b'{"token":' + b'[' * 1500 + b']' * 1500 + b'}',
    b"x" * (d._MAX_BODY + 1),
])
async def test_auth_json_is_strict_and_bounded_before_create(make_client, body):
    calls = []

    async def malformed(request):
        calls.append(request)
        return httpx.Response(201, content=body, headers={
            "Content-Type": "application/json", "X-Subject-Token": TOKEN,
        })

    async with make_client(malformed) as client:
        with pytest.raises(d.DroverError):
            await client.create_cluster(INTENT, idempotency_key=KEY)
    assert len(calls) == 1


async def test_revoked_cached_token_is_cleared_without_request_retry(make_client):
    api = API()
    async with make_client(api) as client:
        await client.observe_operation(OPERATION, idempotency_key=KEY)
        api.operation_status = 401
        with pytest.raises(d.DroverError):
            await client.observe_operation(OPERATION, idempotency_key=KEY)
        assert client._token is None
        assert api.auth_count == 1 and len(api.calls) == 3
        api.operation_status = 200
        await client.observe_operation(OPERATION, idempotency_key=KEY)
        assert api.auth_count == 2 and len(api.calls) == 5


async def test_operation_json_rejects_oversize_body(make_client):
    api = API()

    async def handler(request):
        if request.url.host == "identity.test":
            return await api(request)
        return httpx.Response(200, content=b" " * (d._MAX_BODY + 1),
                              headers={"Content-Type": "application/json"})

    async with make_client(handler) as client:
        with pytest.raises(d.DroverError, match="drover_response_too_large"):
            await client.observe_operation(OPERATION, idempotency_key=KEY)


def test_explicit_ca_load_failure_is_sanitized(monkeypatch):
    def invalid_ca(**_kwargs):
        raise OSError("private " + PASSWORD)

    monkeypatch.setattr(d.ssl, "create_default_context", invalid_ca)
    with pytest.raises(d.DroverError, match="drover_invalid_tls_material") as raised:
        d.DroverClient("https://drover.test", auth_url="https://identity.test/v3", user_id=USER,
                       password=PASSWORD, project_id=PROJECT, ca_file="/controller/missing.pem")
    assert_sanitized(raised.value)


async def test_create_admission_has_separate_longer_deadline(make_client):
    api = API()

    async def delayed_admission(request):
        if request.url.host == "drover.test":
            assert request.extensions["timeout"]["read"] == 5
            await asyncio.sleep(0.25)
        return await api(request)

    async with make_client(delayed_admission, timeout=0.2, create_timeout=5) as client:
        receipt = await client.create_cluster(INTENT, idempotency_key=KEY)
    assert receipt == d.DroverCreateReceipt(CLUSTER, OPERATION)
    assert len(api.calls) == 2


@pytest.mark.parametrize("key_name", [
    None, "operator-owned-key", "operator key.with+punctuation/@:=", "연구실-operator-key", "k" * 255,
])
def test_operator_key_name_remains_an_exact_opaque_intent_field(key_name):
    intent = INTENT | {"key_name": key_name}
    canonical = d.canonical_cluster_intent(intent)
    assert canonical["key_name"] == key_name
    assert intent["key_name"] == key_name
    if key_name is not None:
        assert d.cluster_request_hash(intent) != d.cluster_request_hash(INTENT)


@pytest.mark.parametrize("key_name", [
    "", " ", " leading", "trailing ", "k" * 256, "key\ninjected", "key\rheader",
    "key\x00secret", "key\x7f", "key\u200bhidden", 1, True, [], {},
])
async def test_invalid_operator_key_name_never_reaches_authentication(make_client, key_name):
    api = API()
    async with make_client(api) as client:
        with pytest.raises(d.DroverError, match="drover_invalid_intent"):
            await client.create_cluster(INTENT | {"key_name": key_name}, idempotency_key=KEY)
    assert not api.calls


@pytest.mark.parametrize("status", [200, 403])
async def test_operator_key_selection_is_sent_once_and_drover_policy_remains_authoritative(make_client, status):
    api = API()
    intent = INTENT | {"key_name": "operator-owned-key"}

    async def handler(request):
        if request.url.host == "identity.test":
            return await api(request)
        api.calls.append(request)
        assert request.method == "POST" and request.url.path == "/v1/clusters/async"
        assert json.loads(request.content) == d.canonical_cluster_intent(intent)
        assert PASSWORD.encode() not in request.content
        if status == 403:
            return httpx.Response(403, json={"detail": "private policy refusal"})
        return httpx.Response(200, stream=Chunks(event()), headers={"Content-Type": "text/event-stream"})

    async with make_client(handler) as client:
        if status == 200:
            assert await client.create_cluster(intent, idempotency_key=KEY) == d.DroverCreateReceipt(CLUSTER, OPERATION)
        else:
            with pytest.raises(d.DroverOutcomeUnknown) as raised:
                await client.create_cluster(intent, idempotency_key=KEY)
            assert raised.value.status == 403
            assert_sanitized(raised.value)
    assert len(api.calls) == 2


async def test_public_authentication_warmup_returns_no_token_and_reuses_identity(make_client):
    api = API()
    async with make_client(api) as client:
        assert await client.ensure_authenticated() is None
        assert len(api.calls) == 1 and api.auth_count == 1
        receipt = await client.create_cluster(INTENT, idempotency_key=KEY)
        assert receipt == d.DroverCreateReceipt(CLUSTER, OPERATION)
        assert len(api.calls) == 2 and api.auth_count == 1


async def test_failed_create_authentication_is_explicitly_proven_unsent(make_client):
    calls = []

    async def refused(request):
        calls.append(request)
        return httpx.Response(503, json={"detail": "private " + PASSWORD})

    async with make_client(refused) as client:
        with pytest.raises(d.DroverNotSubmitted) as raised:
            await client.create_cluster(INTENT, idempotency_key=KEY)
    assert raised.value.code == "drover_authentication_rejected" and raised.value.status == 503
    assert not isinstance(raised.value, d.DroverOutcomeUnknown)
    assert len(calls) == 1 and calls[0].url.host == "identity.test"
    assert_sanitized(raised.value)


async def test_auth_expiry_after_warmup_still_preserves_proven_unsent_boundary(make_client):
    api = API()
    refuse_auth = False

    async def handler(request):
        if refuse_auth:
            assert request.url.host == "identity.test"
            api.calls.append(request)
            return httpx.Response(401, json={"detail": "private revoked identity"})
        return await api(request)

    async with make_client(handler) as client:
        await client.ensure_authenticated()
        client._token = d._Token(TOKEN, datetime.now(UTC) + timedelta(seconds=30))
        refuse_auth = True
        with pytest.raises(d.DroverNotSubmitted) as raised:
            await client.create_cluster(INTENT, idempotency_key=KEY)
    assert raised.value.status == 401
    assert len(api.calls) == 2 and all(request.url.host == "identity.test" for request in api.calls)
    assert_sanitized(raised.value)
