"""Offline master-key rotation on SQLite copies of the ledger schema: formats, refusals, interruption, rerun."""

from __future__ import annotations

import json
import logging
import os
import re
import shutil
from base64 import b64encode
from datetime import timedelta
from pathlib import Path

import pytest
import rotation_fixtures as fx
import sqlalchemy as sa
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

import lumen
from lumen.config import get_settings
from lumen.scripts import rotate_master_key as tool

pytestmark = pytest.mark.crypto


def _connect(directory: Path) -> dict[str, sa.Engine]:
    return {name: sa.create_engine(f"sqlite:///{directory / name}.sqlite") for name in tool.DATABASES}


@pytest.fixture(scope="module")
def templates(tmp_path_factory):
    """Database files built once: an empty ledger schema and the same schema with every location filled."""
    root = tmp_path_factory.mktemp("rotation")
    (root / "empty").mkdir()
    engines = _connect(root / "empty")
    fx.create_sqlite_schema(engines["mariadb"])
    fx.create_sqlite_checkpoints(engines["checkpoints"])
    fx.create_sqlite_memory_index(engines["memory_index"])
    shutil.copytree(root / "empty", root / "seeded")
    engines = _connect(root / "seeded")
    data = fx.seed_mariadb(engines["mariadb"])
    fx.seed_sqlite_checkpoints(engines["checkpoints"])
    fx.seed_sqlite_memory_index(engines["memory_index"], data.digest)
    return root, data


@pytest.fixture
def engines(templates, tmp_path, request):
    source = "seeded" if "seeded" in request.fixturenames else "empty"
    shutil.copytree(templates[0] / source, tmp_path / "db")
    created = _connect(tmp_path / "db")
    yield created
    for engine in created.values():
        engine.dispose()


@pytest.fixture
def seeded(templates):
    return templates[1]


def rotate(engines, mode, old=fx.OLD, new=fx.NEW, **options):
    return tool.Rotation(engines, old, new, tool.Options(**options)).run(mode)


def everything(engines) -> dict:
    return {
        (name, table): fx.dump(engine, table)
        for name, engine in engines.items() for table in sa.inspect(engine).get_table_names()
    }


def execute(engine, statement, **values):
    with engine.begin() as conn:
        conn.execute(sa.text(statement), values)


# ── inventory ───────────────────────────────────────────────────────────────

# Text columns that hold no key-bound data. A new column fails this test until someone decides which kind it is.
_NOT_KEY_BOUND = {
    "chat_agents": {"params", "mcp_ids", "tool_ids", "skill_ids", "execution_policy", "delegable_agent_ids",
                    "plugin_tool_ids", "plugin_skill_ids"},
    "chat_api_keys": {"scopes"},
    "chat_assets": {"media_metadata"},
    "chat_batch_items": {"pricing_snapshot", "required_scopes"},
    "chat_batches": {"metadata", "validation_errors"},
    "chat_code_workspaces": {"runtime_capabilities"},
    "chat_commands": {"skill_ids"},
    "chat_context_checkpoints": {"source_hashes", "source_message_ids", "context_metadata"},
    "chat_custom_tools": {"params_schema"},
    "chat_jobs": {"progress"},
    "chat_mcp_servers": {"headers", "oauth_scopes", "tool_effect_overrides", "auth_requirements", "tool_catalog"},
    "chat_memory_outbox": {"required_generations", "applied_generations"},
    "chat_run_interactions": {"response_schema"},
    "chat_runs": {"pricing_snapshot", "policy_snapshot", "reservation_snapshot"},
    "chat_runtime_resources": {"api_counter_snapshot", "pending_certificate_pem"},
    "chat_tool_approvals": {"tool_name", "arguments"},
    "chat_usage_logs": {"pricing_snapshot", "usage_components"},
    "chat_worker_registrations": {"protocol_versions", "workload_classes"},
    "domain_credit_ledger": {"note"},
    "llm_models": {"price_metadata", "capabilities", "media_pricing"},
    "llm_provider_accounts": {"allowed_model_ids", "allowed_capabilities"},
    "llm_provider_credentials": {"allowed_model_ids", "allowed_capabilities"},
    "memory_vault_notes": {"metadata"},
    "memory_vault_projects": {"metadata"},
    "memory_vault_revisions": {"metadata"},
}


def test_every_unbounded_column_of_the_schema_is_classified():
    unclassified = []
    for table, columns in fx.snapshot_columns().items():
        if table in tool.RESERVED:
            continue
        covered = {name for store in tool.MARIADB if store.table == table for name in (*store.columns, *store.macs)}
        unbounded = {name for name, kind in columns.items() if re.match(r"\w*(text|blob|json)\b", kind)}
        unclassified += [f"{table}.{name}" for name in unbounded ^ (
            (covered & unbounded) | _NOT_KEY_BOUND.get(table, set())
        )]
    assert not unclassified, "classify in lumen/scripts/rotate_master_key.py or _NOT_KEY_BOUND"


def test_the_seeded_locations_are_exactly_the_tool_inventory():
    inventory = {
        (store.table, name) for store in tool.MARIADB
        for name, codec in store.columns.items() if isinstance(codec, tool.Sealed)
    }
    assert inventory == set(fx.SEALED)


def test_every_use_of_the_key_in_the_source_is_a_known_one():
    """A new HMAC domain or direct key use must be added to the tool and to docs/master-key-rotation.md."""
    root = Path(lumen.__file__).parent
    uses = set()
    for path in root.rglob("*.py"):
        name = str(path.relative_to(root))
        if name in {"crypto.py", "config.py", "scripts/rotate_master_key.py"}:
            continue
        source = path.read_text(encoding="utf-8")
        uses |= {(name, argument) for argument in re.findall(r"derive_encryption_subkey\(([^)]+)\)", source)}
        uses |= {(name, "master key") for _ in re.findall(r"get_lumen_encryption_key", source)}
    assert uses == {
        ("api/conversations.py", "master key"),
        ("services/checkpointer.py", "_DOMAIN"),
        ("services/durable_runs/interactions.py", "_APPROVAL_HMAC_DOMAIN"),
        ("services/memory_store.py", "_FINGERPRINT_DOMAIN"),
        ("services/memory_store.py", "_STATE_FINGERPRINT_DOMAIN"),
        ("services/providers/routing.py", 'b"chat_provider_config"'),
        ("services/vault_migration.py", 'b"agent_vault_body_hash"'),
        ("services/vault_store.py", 'b"agent_vault_body_hash"'),
    }


# ── check, apply, verify ────────────────────────────────────────────────────


def test_check_counts_every_location_and_changes_nothing(engines, seeded):
    before = everything(engines)
    report = rotate(engines, "check").as_dict()
    assert everything(engines) == before
    assert report["ok"] and not report["failures"] and not report["unverified"] and not report["uncovered"]
    assert report["totals"]["new_key"] == 0
    stores = report["databases"]["mariadb"]["stores"]
    for table, column in fx.SEALED:
        assert stores[f"{table}.{column}"]["old_key"] >= 1, (table, column)
    for digest in ("chat_tool_approvals.dispatch_hmac", "chat_tool_approvals.decision_hmac", "memory_vault_notes.body_hash",
                   "memory_vault_revisions.body_hash", "chat_memory_outbox.content_hash", "chat_memory_outbox.event_key",
                   "chat_run_providers.config_version_hash", "chat_runs.capability_snapshot#config_version_hash",
                   "chat_batch_items.capability_snapshot#config_version_hash", "chat_jobs.payload#config_version_hash",
                   "chat_run_segments.result_payload#config_version_hash",
                   "chat_extension_archives.encrypted_snapshot#nested"):
        assert stores[digest]["old_key"] >= 1, digest
    assert stores["chat_messages.content"] == {"old_key": 2, "plaintext": 1}
    assert stores["chat_run_events.payload"] == {"old_key": 7}
    assert report["databases"]["checkpoints"]["stores"] == {
        "checkpoint_blobs.blob": {"old_key": 1, "empty": 1, "plaintext": 1}, "checkpoint_writes.blob": {"old_key": 3},
    }
    assert report["databases"]["memory_index"]["stores"] == {"chat_memory_vectors.content_hash": {"old_key": 1}}


def test_apply_moves_everything_and_the_service_reads_it_with_the_new_key(engines, seeded):
    fx.assert_service_reads(engines["mariadb"], seeded, fx.OLD)
    refused = rotate(engines, "verify")
    assert refused.reason == "some values are still under the old key"

    applied = rotate(engines, "apply").as_dict()
    assert applied["ok"], applied
    assert all(database["committed"] for database in applied["databases"].values())
    fx.assert_service_reads(engines["mariadb"], seeded, fx.NEW)
    fx.assert_checkpoints_read(engines["checkpoints"], fx.NEW)
    [vector], outbox = fx.dump(engines["memory_index"], "chat_memory_vectors"), fx.dump(engines["mariadb"], "chat_memory_outbox")
    assert vector["content_hash"] == outbox[1]["content_hash"] != seeded.digest

    verified = rotate(engines, "verify").as_dict()
    assert verified["ok"] and verified["totals"]["old_key"] == verified["totals"]["unverified"] == 0


def test_a_repeated_apply_writes_nothing_and_swapped_keys_reverse_it(engines, seeded):
    rotate(engines, "apply")
    once = everything(engines)
    assert "may be swapped" in rotate(engines, "apply").reason
    again = rotate(engines, "apply", resume=True).as_dict()
    assert again["ok"] and everything(engines) == once
    assert all(database["rows_to_rewrite"] == 0 for database in again["databases"].values())

    assert rotate(engines, "apply", old=fx.NEW, new=fx.OLD).reason is None
    fx.assert_service_reads(engines["mariadb"], seeded, fx.OLD)
    fx.assert_checkpoints_read(engines["checkpoints"], fx.OLD)


@pytest.mark.parametrize("limits", [{"batch_rows": 1}, {"batch_bytes": 1}, {"batch_rows": 2, "commit_per_batch": True}])
def test_small_batches_cover_every_row_of_composite_keys(engines, seeded, limits):
    report = rotate(engines, "apply", **limits).as_dict()
    assert report["ok"]
    assert report["databases"]["mariadb"]["stores"]["chat_run_events.payload"] == {"old_key": 7}
    fx.assert_service_reads(engines["mariadb"], seeded, fx.NEW)
    fx.assert_checkpoints_read(engines["checkpoints"], fx.NEW)


# ── formats ─────────────────────────────────────────────────────────────────


def _legacy(key: bytes, plaintext: bytes) -> str:
    return b64encode(b"n" * 12 + AESGCM(key).encrypt(b"n" * 12, plaintext, None)).decode()


def _v2(key: bytes, plaintext: bytes) -> str:
    return "v2:" + b64encode(b"n" * 12 + AESGCM(key).encrypt(b"n" * 12, plaintext, b"llm_provider_key")).decode()


@pytest.mark.parametrize(("build", "key", "state"), [
    (_legacy, fx.OLD, "old_key"), (_v2, fx.OLD, "old_key"), (_legacy, fx.NEW, "old_format"), (_v2, fx.NEW, "old_format"),
], ids=["legacy-old", "v2-old", "legacy-new", "v2-new"])
def test_pre_v3_provider_ciphertext_is_upgraded(engines, build, key, state):
    engine = engines["mariadb"]
    with engine.begin() as conn:
        fx.insert(conn, "chat_mcp_oauth_connections", id=1, encrypted_tokens=build(key, b"tokens"))
    checked = rotate(engines, "check").as_dict()
    assert checked["databases"]["mariadb"]["stores"]["chat_mcp_oauth_connections.encrypted_tokens"] == {state: 1}
    assert rotate(engines, "verify").reason == "some values are still under the old key"
    assert rotate(engines, "apply").reason is None
    [row] = fx.dump(engine, "chat_mcp_oauth_connections")
    assert row["encrypted_tokens"].startswith("v3:")
    assert fx.unseal("chat_mcp_oauth_connections", "encrypted_tokens", row["encrypted_tokens"], fx.NEW) == "tokens"


def test_domains_are_not_interchangeable(engines, seeded):
    """A billing key stored in an inference column is damage, not something to re-encrypt."""
    value = fx.seal("llm_providers", "encrypted_billing_admin_key", "billing")
    execute(engines["mariadb"], "UPDATE llm_providers SET encrypted_api_key = :value", value=value)
    assert rotate(engines, "check").failures == [{"store": "llm_providers.encrypted_api_key", "row": [1]}]


# ── wrong keys and damaged rows ─────────────────────────────────────────────


def test_a_wrong_old_key_is_refused_without_changes(engines, seeded):
    before = everything(engines)
    report = rotate(engines, "apply", old=fx.OTHER)
    assert report.reason == "no value opens with either key; check that the old key is the one these databases use"
    assert everything(engines) == before


def test_an_undecryptable_row_aborts_every_database_until_it_is_listed(engines, seeded, tmp_path):
    foreign = fx.seal("chat_messages", "content", "other key", fx.OTHER)
    with engines["mariadb"].begin() as conn:
        fx.insert(conn, "chat_messages", id=99, role="user", content=foreign, parts=fx.seal("chat_messages", "parts", "[9]"))
    before = everything(engines)
    report = rotate(engines, "apply").as_dict()
    assert report["reason"] == "some values open under neither key; see failures"
    assert report["failures"] == [{"store": "chat_messages.content", "row": [99]}]
    assert everything(engines) == before

    listing = tmp_path / "accepted.jsonl"
    listing.write_text("\n".join(json.dumps(entry) for entry in report["failures"]) + "\n")
    accepted = tool._accepted(str(listing))
    applied = rotate(engines, "apply", accepted=accepted).as_dict()
    assert applied["ok"] and applied["totals"]["accepted"] == 1
    row = fx.dump(engines["mariadb"], "chat_messages")[-1]
    assert row["content"] == foreign
    assert fx.unseal("chat_messages", "parts", row["parts"], fx.NEW) == "[9]"
    fx.assert_service_reads(engines["mariadb"], seeded, fx.NEW)
    assert rotate(engines, "verify").reason == "some values open under neither key; see failures"
    assert rotate(engines, "verify", accepted=accepted).reason is None


def test_damage_inside_an_archive_names_the_archive(engines, seeded):
    snapshot = {"extension": {"encrypted_headers": fx.seal("chat_mcp_servers", "encrypted_headers", "x", fx.OTHER)}}
    value = fx.seal("chat_extension_archives", "encrypted_snapshot", json.dumps(snapshot))
    execute(engines["mariadb"], "UPDATE chat_extension_archives SET encrypted_snapshot = :value", value=value)
    assert rotate(engines, "check").failures == [{"store": "chat_extension_archives.encrypted_snapshot", "row": [1]}]


def test_checkpoint_ciphertext_of_another_cipher_is_a_failure(engines, seeded):
    execute(engines["checkpoints"], "UPDATE checkpoint_blobs SET type = 'msgpack+aes' WHERE version = '1'")
    report = rotate(engines, "check")
    assert report.failures == [{"store": "checkpoint_blobs.blob", "row": [fx.THREAD, "", "messages", "1"]}]


@pytest.mark.parametrize(("statement", "store"), [
    ("UPDATE chat_tool_approvals SET tool_name = 'rm_rf' WHERE call_id = 'call-1'", "chat_tool_approvals.dispatch_hmac"),
    ("UPDATE memory_vault_notes SET revision = 3", "memory_vault_notes.body_hash"),
    ("UPDATE llm_models SET input_price = 9", "chat_run_providers.config_version_hash"),
    ("UPDATE chat_memory_outbox SET content_hash = 'x' WHERE change_seq = 1", "chat_memory_outbox.content_hash"),
])
def test_a_digest_that_does_not_match_the_old_key_is_reported_and_never_signed(engines, seeded, statement, store):
    """Re-signing would turn a tampered or outdated record into a valid one."""
    execute(engines["mariadb"], statement)
    table, column = store.split(".")
    before = [row[column] for row in fx.dump(engines["mariadb"], table)]
    report = rotate(engines, "apply")
    assert report.reason is None
    listed = [entry for entry in report.unverified if entry["store"] == store]
    assert listed
    after = [row[column] for row in fx.dump(engines["mariadb"], table)]
    assert sum(old == new and old is not None for old, new in zip(before, after, strict=True)) == len(listed)


# ── interruption and rerun ──────────────────────────────────────────────────


def _fail_after(monkeypatch, name, calls):
    """Kill the process (as far as the database can tell) on the n-th batch written to one database."""
    real, seen = tool.Rotation._store, []

    def store(self, *args):
        real(self, *args)
        if self._database == name:
            seen.append(args)
            if len(seen) == calls:
                raise KeyboardInterrupt

    monkeypatch.setattr(tool.Rotation, "_store", store)


def test_an_interrupted_transaction_leaves_the_old_state(engines, seeded, monkeypatch):
    before = everything(engines)
    with monkeypatch.context() as patch:
        _fail_after(patch, "mariadb", 30)
        report = rotate(engines, "apply")
    assert (report.reason, report.error_type) == ("rotation stopped", "KeyboardInterrupt")
    assert everything(engines) == before


@pytest.mark.parametrize("stopped_at", ["checkpoints", "memory_index"])
def test_an_interruption_between_the_databases_converges_on_rerun(engines, seeded, monkeypatch, stopped_at):
    with monkeypatch.context() as patch:
        _fail_after(patch, stopped_at, 1)
        report = rotate(engines, "apply")
    assert "committed so far: mariadb" in report.reason and "run the same command again" in report.reason
    fx.assert_service_reads(engines["mariadb"], seeded, fx.NEW)
    if stopped_at == "checkpoints":
        fx.assert_checkpoints_read(engines["checkpoints"], fx.OLD)
    assert rotate(engines, "verify").reason == "some values are still under the old key"

    resumed = rotate(engines, "apply").as_dict()
    assert resumed["ok"] and resumed["databases"]["mariadb"]["rows_to_rewrite"] == 0
    assert rotate(engines, "verify").reason is None
    fx.assert_service_reads(engines["mariadb"], seeded, fx.NEW)
    fx.assert_checkpoints_read(engines["checkpoints"], fx.NEW)


@pytest.mark.parametrize("batches", [1, 25, 44])
def test_per_batch_commits_resume_from_any_point(engines, seeded, monkeypatch, batches):
    with monkeypatch.context() as patch:
        _fail_after(patch, "mariadb", batches)
        report = rotate(engines, "apply", batch_rows=1, commit_per_batch=True)
    assert report.error_type == "KeyboardInterrupt"
    if batches > 1:
        assert "committed so far: some batches" in report.reason
    mixed = rotate(engines, "check").as_dict()
    assert mixed["ok"] and not mixed["unverified"], "a half-rotated database must stay fully readable to the tool"
    assert mixed["totals"]["old_key"]
    assert rotate(engines, "apply", batch_rows=1, commit_per_batch=True).reason is None
    fx.assert_service_reads(engines["mariadb"], seeded, fx.NEW)
    assert rotate(engines, "verify").reason is None


@pytest.mark.parametrize("damage", ["wrong key", "wrong text", "last row"])
def test_a_bad_write_is_caught_by_the_read_back(engines, seeded, monkeypatch, damage):
    before = everything(engines)
    seal = tool.Sealed.seal

    def broken(self, keys, plaintext, row):
        if damage == "wrong key":
            return fx.seal("chat_agents", "instructions", plaintext.decode(), fx.OLD)
        if damage == "last row" and plaintext.decode() != fx.BODY:
            return seal(self, keys, plaintext, row)
        return fx.seal("chat_agents", "instructions", "?", fx.OTHER) if damage == "last row" else seal(self, keys, b"?", row)

    monkeypatch.setattr(tool.Sealed, "seal", broken)
    report = rotate(engines, "apply")
    assert report.reason == "verification of a rewritten row failed"
    assert everything(engines) == before


# ── gates ───────────────────────────────────────────────────────────────────


def test_ciphertext_outside_the_inventory_stops_the_run(engines, seeded):
    engine = engines["mariadb"]
    execute(engine, "UPDATE chat_conversations SET model_name = 'v3: not ciphertext'")
    assert rotate(engines, "check").reason is None
    nested = json.dumps({"note": fx.seal("chat_agents", "instructions", "stray")})
    execute(engine, "UPDATE chat_runs SET policy_snapshot = :value", value=nested)
    with engine.begin() as conn:
        fx.insert(conn, "memory_vault_reviews", id=1)
    report = rotate(engines, "apply")
    assert report.uncovered == ["chat_runs.policy_snapshot", "memory_vault_reviews"]
    assert report.reason == "ciphertext or reserved rows outside the inventory; see uncovered"
    assert rotate(engines, "apply", allow_uncovered=True).reason is None


def test_a_galera_cluster_requires_batch_commits(engines, seeded, monkeypatch):
    limits = [("wsrep_on", "ON")]
    monkeypatch.setattr(tool.Rotation, "_galera_limits", staticmethod(lambda conn: limits))
    before = everything(engines)
    assert "use --commit-per-batch" in rotate(engines, "apply").reason
    assert everything(engines) == before
    assert rotate(engines, "apply", commit_per_batch=True).reason is None


def test_a_missing_table_stops_the_run(engines, seeded):
    execute(engines["mariadb"], "DROP TABLE chat_jobs")
    execute(engines["checkpoints"], "ALTER TABLE checkpoint_blobs RENAME COLUMN blob TO data")
    report = rotate(engines, "apply")
    assert report.missing == ["mariadb: chat_jobs", "checkpoints: checkpoint_blobs.blob"]
    assert "missing" in report.reason and not report.databases


@pytest.mark.parametrize("sign_of_life", ["heartbeat", "run lease", "job lease"])
def test_apply_refuses_while_a_worker_is_alive(engines, seeded, sign_of_life):
    now = fx.naive_utc()
    with engines["mariadb"].begin() as conn:
        beat = now if sign_of_life == "heartbeat" else now - timedelta(minutes=10)
        fx.insert(conn, "chat_worker_registrations", id="worker-1", worker_identity="w", heartbeat_at=beat)
        if sign_of_life == "run lease":
            conn.execute(sa.text("UPDATE chat_runs SET lease_expires_at = :at"), {"at": now + timedelta(minutes=1)})
        if sign_of_life == "job lease":
            conn.execute(sa.text("UPDATE chat_jobs SET lease_expires_at = :at"), {"at": now + timedelta(minutes=1)})
    before = everything(engines)
    report = rotate(engines, "apply", allow_other_sessions=True)
    assert report.reason.startswith("a worker is still alive")
    assert everything(engines) == before
    checked = rotate(engines, "check")
    assert checked.reason is None and len(checked.other_writers) == 1


# ── command line ────────────────────────────────────────────────────────────


@pytest.fixture
def cli(engines, seeded, monkeypatch, capsys):
    for name in ("OLD_KEY", "NEW_KEY", "DATABASE_URL", "CHECKPOINT_URL", "MEMORY_INDEX_URL"):
        monkeypatch.delenv(f"ROTATION_{name}", raising=False)
    monkeypatch.setattr(tool, "_engines", lambda args: engines)
    monkeypatch.setattr(get_settings(), "lumen_encryption_key", fx.OLD.hex())

    def run(*argv, old=fx.OLD, new=fx.NEW):
        for name, key in (("OLD", old), ("NEW", new)):
            if key is not None:
                monkeypatch.setenv(f"ROTATION_{name}_KEY", key.hex() if isinstance(key, bytes) else key)
        code = tool.main(list(argv))
        output = capsys.readouterr()
        return code, json.loads(output.out), output.out + output.err

    return run


def test_the_whole_procedure_from_the_command_line_prints_no_secret(engines, seeded, cli):
    level = logging.root.manager.disable
    outputs = []
    for argv, code in ((["--check"], 0), (["--verify"], 1), (["--apply", "--writers-stopped"], 0), (["--verify"], 0)):
        result, report, output = cli(*argv)
        assert (result, report["ok"]) == (code, code == 0), report
        outputs.append(output)
    fx.assert_service_reads(engines["mariadb"], seeded, fx.NEW)
    assert logging.root.manager.disable == level
    printed = "".join(outputs)
    assert "v3:" not in printed and fx.OLD.hex() not in printed and fx.NEW.hex() not in printed
    assert not [value for value in seeded.plaintexts.values() if len(value) > 4 and value in printed]


@pytest.mark.parametrize(("argv", "keys", "reason"), [
    (["--apply"], {}, "--apply needs --writers-stopped"),
    (["--check"], {"new": fx.OLD}, "old and new keys are the same"),
    (["--check"], {"new": bytes(range(32))}, "new key: is not random"),
    (["--check"], {"new": bytes.fromhex("0123456789abcdef" * 4)}, "new key: is not random"),
    (["--check"], {"new": b"correct horse battery staple 123"}, "new key: is not random"),
    (["--check"], {"new": b"\0" * 32}, "new key: is not random"),
    (["--check"], {"new": "abcd"}, "new key: must be exactly 64 hexadecimal characters"),
    (["--check"], {"old": None}, "old key: set ROTATION_OLD_KEY"),
    (["--check", "--batch-rows", "0"], {}, "batch limits must be positive"),
    (["--check", "--allow-undecryptable-file", "/nonexistent"], {}, "undecryptable list"),
])
def test_unsafe_invocations_are_refused(engines, cli, argv, keys, reason):
    before = everything(engines)
    code, report, _output = cli(*argv, **keys)
    assert code == 2 and report["reason"].startswith(reason)
    assert everything(engines) == before


def test_keys_are_read_only_from_private_files_or_the_environment(cli, tmp_path, monkeypatch, capsys):
    path = tmp_path / "old.key"
    path.write_text(fx.OLD.hex() + "\n")
    path.chmod(0o644)
    code, report, _output = cli("--check", "--old-key-file", str(path), old=None)
    assert code == 2 and "mode 0600" in report["reason"]
    path.chmod(0o600)
    assert cli("--check", "--old-key-file", str(path), old=None)[0] == 0
    monkeypatch.setenv("ROTATION_OLD_KEY", fx.OLD.hex())
    code, report, _output = cli("--check", "--old-key-file", str(path))
    assert code == 2 and "not both" in report["reason"]

    with pytest.raises(SystemExit) as exit_info:
        tool.main(["--check", "--old-key", fx.OLD.hex()])
    assert exit_info.value.code == 2
    assert fx.OLD.hex() not in "".join(capsys.readouterr())


def test_an_unconfigured_postgresql_must_be_ruled_out_explicitly(monkeypatch):
    settings = get_settings()
    for name in ("database_url", "chat_checkpointer_postgres_url", "chat_memory_pgvector_url"):
        monkeypatch.setattr(settings, name, "")
    for name in ("DATABASE_URL", "CHECKPOINT_URL", "MEMORY_INDEX_URL"):
        monkeypatch.delenv(f"ROTATION_{name}", raising=False)

    def engines(*argv):
        return tool._engines(tool._parser().parse_args(["--check", *argv]))

    with pytest.raises(tool.RotationError, match="ROTATION_DATABASE_URL"):
        engines()
    monkeypatch.setenv("ROTATION_DATABASE_URL", "postgresql://user@localhost/lumen")
    with pytest.raises(tool.RotationError, match="only MariaDB"):
        engines()
    monkeypatch.setattr(settings, "database_url", "mysql+aiomysql://user@localhost/lumen")
    monkeypatch.delenv("ROTATION_DATABASE_URL")
    with pytest.raises(tool.RotationError, match="--no-checkpoints if it was never used"):
        engines()
    with pytest.raises(tool.RotationError, match="--no-memory-index if it was never used"):
        engines("--no-checkpoints")
    assert list(engines("--no-checkpoints", "--no-memory-index")) == ["mariadb"]
    monkeypatch.setattr(settings, "chat_checkpointer_postgres_url", "postgresql://user@localhost/lumen")
    assert list(engines("--no-memory-index")) == ["mariadb", "checkpoints"]


def test_driver_errors_do_not_leak_connection_details(monkeypatch, capsys):
    monkeypatch.setattr(get_settings(), "lumen_encryption_key", fx.OLD.hex())
    def broken(args):
        raise RuntimeError("mysql://lumen:hunter2@db/lumen")

    monkeypatch.setattr(tool, "_engines", broken)
    monkeypatch.setitem(os.environ, "ROTATION_OLD_KEY", fx.OLD.hex())
    monkeypatch.setitem(os.environ, "ROTATION_NEW_KEY", fx.NEW.hex())
    assert tool.main(["--check"]) == 1
    output = capsys.readouterr()
    assert json.loads(output.out)["error_type"] == "RuntimeError"
    assert "hunter2" not in output.out + output.err


def test_swapped_key_files_are_refused_and_visible(engines, seeded, cli):
    before = everything(engines)
    swapped = {"old": fx.NEW, "new": fx.OLD}
    for argv in (["--check"], ["--apply", "--writers-stopped"]):
        code, report, _output = cli(*argv, **swapped)
        assert code == 2 and "may be swapped" in report["reason"]
    # Even with the configuration check skipped, finding nothing to convert is not success.
    code, report, _output = cli("--apply", "--writers-stopped", "--rollback", **swapped)
    assert code == 1 and "nothing is under the old key" in report["reason"]
    assert everything(engines) == before
    _code, report, output = cli("--verify", **swapped)
    assert report["keys"] == {
        "old": tool.fingerprint(fx.NEW), "new": tool.fingerprint(fx.OLD), "service_configuration": "new",
    }
    assert fx.OLD.hex() not in str(output) and fx.NEW.hex() not in str(output)


def test_going_back_to_a_weak_key_needs_the_rollback_flag(engines, cli):
    weak = b"0123456789abcdefghijklmnopqrstuv"
    code, report, _output = cli("--check", old=fx.OLD, new=weak)
    assert code == 2 and "is not random" in report["reason"]
    assert cli("--check", "--rollback", old=fx.OLD, new=weak)[0] == 0
