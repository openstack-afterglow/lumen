"""Offline rotation of Lumen's at-rest master key (``lumen_encryption_key``).

Three modes, one inventory (``MARIADB``, ``CHECKPOINTS``, ``MEMORY_INDEX`` below):

``--check``   read-only: open every value with the old (or new) key, count per location, list bad rows by id;
``--apply``   the same check over every database first, then re-encrypt, one transaction per database;
``--verify``  read-only: everything opens with the new key and nothing is left under the old one.

A row already under the new key is recognised by authenticated decryption and skipped, so an interrupted
run converges when repeated, and swapping the two keys reverses it. MariaDB and PostgreSQL commit
separately. Keyed digests (HMACs) are recomputed only when the stored value matches the old key: a value
that matches neither key is reported and left alone, never re-signed.

Run it from the image of the stopped services (docs/master-key-rotation.md). Keys come from private files or
``ROTATION_OLD_KEY``/``ROTATION_NEW_KEY``, never from argv. Output holds counts and row ids only.

    python -m lumen.scripts.rotate_master_key --check --old-key-file /run/rot/old --new-key-file /run/rot/new
    python -m lumen.scripts.rotate_master_key --apply --writers-stopped --old-key-file ... --new-key-file ...
    python -m lumen.scripts.rotate_master_key --verify --old-key-file ... --new-key-file ...
"""

from __future__ import annotations

import argparse
import binascii
import hashlib
import hmac
import json
import logging
import operator
import os
import re
import stat
import sys
import time
import uuid
import warnings
from base64 import b64decode, b64encode
from collections import Counter
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from afterglow_crypto.aesgcm import derive_encryption_subkey
from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from sqlalchemy import (
    JSON,
    LargeBinary,
    MetaData,
    String,
    Table,
    and_,
    bindparam,
    case,
    create_engine,
    func,
    inspect,
    literal,
    or_,
    select,
    text,
    tuple_,
    type_coerce,
    update,
)
from sqlalchemy.engine import Connection, Engine, make_url
from sqlalchemy.exc import DBAPIError, SAWarning

from lumen import crypto

OLD, NEW = 0, 1
_KEY_RE = re.compile(r"[0-9a-fA-F]{64}")
_LOCK_NAME = "lumen_master_key_rotation"
_LOCK_ID = 82171403  # 82171402 is the pgvector schema lock.
_SESSION_NAME = f"lumen_rotate_{uuid.uuid4().hex}"  # Tells this process's PostgreSQL sessions from any other.
_ROUTE_KEY = "config_version_hash"
_HEARTBEAT_SECONDS = 120
_MAX_LISTED = 1000
# A sealed v3 value is at least 28 bytes; prose that merely starts with "v3:" does not match.
_SUSPECT = f'(^|")v3:[A-Za-z0-9+/]{{37}}|"{_ROUTE_KEY}"'


class Undecryptable(Exception):
    """The value opens under neither key. Carries no data."""


class RotationError(Exception):
    """Fixed, secret-free operator message."""


# ── keys and ciphertext formats ─────────────────────────────────────────────


@contextmanager
def _service_key(key: bytes) -> Iterator[None]:
    """Run the service's own HMAC builders under an explicit key. This process serves nothing else."""
    original = crypto._get_key
    crypto._get_key = lambda: key
    try:
        yield
    finally:
        crypto._get_key = original


class Keys:
    """The old and new master key with their derived ciphers cached. Never rendered."""

    def __init__(self, old: bytes, new: bytes) -> None:
        self._masters = (old, new)
        self._subkeys: dict[tuple[int, bytes], bytes] = {}
        self._ciphers: dict[tuple[int, bytes | None], AESGCM] = {}

    def subkey(self, which: int, domain: bytes) -> bytes:
        if (which, domain) not in self._subkeys:
            self._subkeys[which, domain] = derive_encryption_subkey(self._masters[which], domain)
        return self._subkeys[which, domain]

    def cipher(self, which: int, domain: bytes | None) -> AESGCM:
        """``None`` is the master key itself, used only by the pre-v3 formats."""
        if (which, domain) not in self._ciphers:
            key = self._masters[which] if domain is None else self.subkey(which, domain)
            self._ciphers[which, domain] = AESGCM(key)
        return self._ciphers[which, domain]

    def macs(self, build: Callable[[int], str]) -> tuple[str, str]:
        """(old, new) digest from a service function that reads the process key."""
        pair = []
        for which in (OLD, NEW):
            with _service_key(self._masters[which]):
                pair.append(build(which))
        return pair[OLD], pair[NEW]


@dataclass(frozen=True)
class Sealed:
    """afterglow_crypto.aesgcm text: ``v3:`` (HKDF sub-key, AAD=domain), ``v2:`` and prefix-less legacy."""

    domain: bytes
    # chat_content was introduced with v3, so the service reads any other value as pre-encryption plaintext.
    plaintext_passthrough: bool = False
    # Rewrites key-bound material inside the plaintext (ciphertext within ciphertext, frozen route digests).
    nested: Callable[[Rotation, bytes, str], bytes] | None = None

    def is_plaintext(self, value: Any, row: dict) -> bool:
        return self.plaintext_passthrough and not value.startswith("v3:")

    def open(self, keys: Keys, which: int, value: str, row: dict) -> tuple[bytes, bool]:
        """Return the plaintext and whether the value is in the current format."""
        try:
            if value.startswith("v3:"):
                raw = b64decode(value[3:])
                return keys.cipher(which, self.domain).decrypt(raw[:12], raw[12:], self.domain), True
            if value.startswith("v2:"):
                raw = b64decode(value[3:])
                return keys.cipher(which, None).decrypt(raw[:12], raw[12:], self.domain), False
            raw = b64decode(value)
            return keys.cipher(which, None).decrypt(raw[:12], raw[12:], None), False
        except (InvalidTag, ValueError, binascii.Error):
            raise Undecryptable from None

    def seal(self, keys: Keys, plaintext: bytes, row: dict) -> str:
        nonce = os.urandom(12)
        sealed = keys.cipher(NEW, self.domain).encrypt(nonce, plaintext, self.domain)
        return "v3:" + b64encode(nonce + sealed).decode()


@dataclass(frozen=True)
class CheckpointBlob:
    """LangGraph EncryptedSerializer bytes: ``type`` is ``<serde>+afterglow-aesgcm-v1``, value is nonce+ciphertext."""

    nested: None = None

    def is_plaintext(self, value: Any, row: dict) -> bool:
        return "+" not in (row["type"] or "")

    @staticmethod
    def _cipher(keys: Keys, which: int):
        from lumen.services import checkpointer

        return checkpointer.ChatCheckpointCipher(keys.subkey(which, checkpointer._DOMAIN))

    def open(self, keys: Keys, which: int, value: bytes, row: dict) -> tuple[bytes, bool]:
        try:
            return self._cipher(keys, which).decrypt(row["type"].split("+", 1)[1], bytes(value)), True
        except (InvalidTag, ValueError):
            raise Undecryptable from None

    def seal(self, keys: Keys, plaintext: bytes, row: dict) -> bytes:
        return self._cipher(keys, NEW).encrypt(plaintext)[1]


@dataclass(frozen=True)
class RouteJson:
    """Plain JSON column that only embeds frozen route digests."""

    def rewrite(self, rotation: Rotation, value: str, store: str) -> str:
        return _nested_routes(rotation, value.encode(), store).decode()


# ── key-bound material nested in plaintext or plain JSON ────────────────────


def _nested_archive(rotation: Rotation, plaintext: bytes, store: str) -> bytes:
    """Extension archives hold whole rows, so their ``encrypted_*`` fields are ciphertext inside ciphertext."""
    try:
        snapshot = json.loads(plaintext)
    except ValueError:
        raise Undecryptable from None
    changed = False

    def walk(node: Any) -> None:
        nonlocal changed
        if isinstance(node, list):
            for item in node:
                walk(item)
        elif isinstance(node, dict):
            for name, value in node.items():
                if name.startswith("encrypted_") and isinstance(value, str) and value:
                    opened = rotation.convert(_PROVIDER, value, {}, store)
                    rotation.count(f"{store}#nested", opened.state)
                    if opened.state != "new_key":
                        node[name] = _PROVIDER.seal(rotation.keys, opened.plaintext, {})
                        changed = True
                else:
                    walk(value)

    walk(snapshot)
    return json.dumps(snapshot).encode() if changed else plaintext


def _route_nodes(document: Any) -> Iterator[dict]:
    if isinstance(document, list):
        for item in document:
            yield from _route_nodes(item)
    elif isinstance(document, dict):
        if isinstance(document.get(_ROUTE_KEY), str):
            yield document
        for value in document.values():
            yield from _route_nodes(value)


def _nested_routes(rotation: Rotation, plaintext: bytes, store: str) -> bytes:
    """Re-key ``config_version_hash`` of frozen routes; the surrounding JSON text stays byte-identical."""
    if _ROUTE_KEY.encode() not in plaintext:
        return plaintext
    try:
        document = json.loads(plaintext)
    except ValueError:
        return plaintext
    for node in _route_nodes(document):
        stored, pair = node[_ROUTE_KEY], rotation.route_macs(node)
        state = _mac_state(stored, pair)
        rotation.count(f"{store}#{_ROUTE_KEY}", state)
        if state == "old_key":
            plaintext = plaintext.replace(stored.encode(), pair[NEW].encode())
    return plaintext


def _mac_state(stored: str, pair: tuple[str, str] | None) -> str:
    if pair is None or stored not in pair:
        return "unverified"
    return "new_key" if stored == pair[NEW] else "old_key"


# ── keyed digests stored in their own column ────────────────────────────────

Row = dict[str, Any]
Plain = dict[str, bytes]
_ABSENT = ("", "")


def _load_runs(rotation: Rotation, rows: list[Row]) -> None:
    rotation.attach(rows, "run_id", "chat_runs", "id", ("user_id", "project_id"))


def _dispatch_macs(rotation: Rotation, row: Row, plain: Plain) -> tuple[str, str] | None:
    from lumen.services.durable_runs import interactions

    try:
        arguments = json.loads(plain["arguments_ciphertext"])
    except (KeyError, ValueError):
        return None
    return rotation.keys.macs(lambda _which: interactions._approval_dispatch_hmac(
        run_id=row["run_id"], owner_user_id=row["chat_runs.user_id"], project_id=row["chat_runs.project_id"],
        call_id=row["call_id"], name=row["tool_name"], arguments=arguments,
        source=row["source"] or "", effect=row["effect"] or "", tool_definition_hash=row["tool_definition_hash"] or "",
        config_fingerprint=row["config_fingerprint"], destination_origin=row["destination_origin"],
        preview_fingerprint=row["preview_fingerprint"], expires_at=row["expires_at"],
    ))


def _decision_macs(rotation: Rotation, row: Row, plain: Plain) -> tuple[str, str] | None:
    from lumen.services.durable_runs import interactions

    dispatch = _dispatch_macs(rotation, row, plain)
    decision = {"approved": "approve", "denied": "deny"}.get(row["status"])
    if dispatch is None or row["dispatch_hmac"] not in dispatch or decision is None or row["decided_at"] is None:
        return None
    return rotation.keys.macs(lambda which: interactions._approval_decision_hmac(
        dispatch_hmac=dispatch[which], owner_user_id=row["chat_runs.user_id"], project_id=row["chat_runs.project_id"],
        call_id=row["call_id"], decision=decision, decided_by_user_id=row["decided_by_user_id"],
        decided_at=row["decided_at"],
    ))


def _load_scope_keys(rotation: Rotation, rows: list[Row]) -> None:
    rotation.attach(rows, "note_id", "memory_vault_notes", "id", ("scope_key",))


def _body_macs(rotation: Rotation, row: Row, plain: Plain) -> tuple[str, str] | None:
    from lumen.services.vault_store import note_body_hash

    scope_key = row.get("scope_key", row.get("memory_vault_notes.scope_key"))
    if scope_key is None or "body_ciphertext" not in plain:
        return None
    body = plain["body_ciphertext"].decode()
    return rotation.keys.macs(lambda _which: note_body_hash(scope_key, row["revision"], body))


def _load_run_routes(rotation: Rotation, rows: list[Row]) -> None:
    rotation.attach(rows, "run_id", "chat_runs", "id", ("capability_snapshot",))


def _run_provider_macs(rotation: Rotation, row: Row, plain: Plain) -> tuple[str, str] | None:
    """The row copies a digest from its run's snapshot, whichever key that snapshot is on by now."""
    try:
        document = json.loads(row["chat_runs.capability_snapshot"] or "null")
    except ValueError:
        return None
    pairs = (rotation.route_macs(node) for node in _route_nodes(document))
    return next((pair for pair in pairs if pair and row[_ROUTE_KEY] in pair), None)


def _load_fingerprints(rotation: Rotation, rows: list[Row]) -> None:
    """Outbox and pgvector rows carry a keyed digest of a note body that lives in the vault revisions."""
    for row in rows:
        note_id = row["vault_note_id"] if row.get("vault_note_id") is not None else row["memory_id"]
        row["#pairs"] = rotation.fingerprints(note_id)


def _content_macs(rotation: Rotation, row: Row, plain: Plain) -> tuple[str, str] | None:
    return next((pair for pair in row["#pairs"] if row["content_hash"] in pair), None)


def _event_key_macs(rotation: Rotation, row: Row, plain: Plain) -> tuple[str, str] | None:
    """The unique event key repeats the digest between its ids; a key without one is not key-bound."""
    key = row["event_key"]
    for old, new in row["#pairs"]:
        if old in key or new in key:
            return key.replace(new, old), key.replace(old, new)
    return None if re.search(r"[0-9a-f]{64}", key) else _ABSENT


# ── inventory ───────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class Store:
    """One table: encrypted columns, keyed digests, plain columns those digests cover, and lookups."""

    table: str
    columns: dict[str, Sealed | CheckpointBlob | RouteJson] = field(default_factory=dict)
    macs: dict[str, Callable[[Rotation, Row, Plain], tuple[str, str] | None]] = field(default_factory=dict)
    context: tuple[str, ...] = ()
    load: Callable[[Rotation, list[Row]], None] | None = None

    @property
    def names(self) -> tuple[str, ...]:
        return tuple(dict.fromkeys((*self.columns, *self.macs, *self.context)))


_CHAT = Sealed(b"chat_content", plaintext_passthrough=True)
_CHAT_ROUTES = Sealed(b"chat_content", plaintext_passthrough=True, nested=_nested_routes)
_PROVIDER = Sealed(b"llm_provider_key")
_BILLING = Sealed(b"llm_provider_billing_admin_key")
_ARCHIVE = Sealed(b"extension_archive", nested=_nested_archive)
_ROUTES = RouteJson()

MARIADB = (
    # Provider and extension secrets.
    Store("llm_providers", {
        "encrypted_api_key": _PROVIDER, "encrypted_subscription_tokens": _PROVIDER,
        "encrypted_billing_admin_key": _BILLING,
    }),
    Store("llm_provider_credentials", {"encrypted_api_key": _PROVIDER, "encrypted_subscription_tokens": _PROVIDER}),
    Store("llm_provider_auth_attempts", {"encrypted_payload": _PROVIDER}),
    Store("chat_mcp_servers", {"encrypted_headers": _PROVIDER, "encrypted_oauth_client_secret": _PROVIDER}),
    Store("chat_mcp_credentials", {"encrypted_values": _PROVIDER}),
    Store("chat_mcp_oauth_connections", {"encrypted_tokens": _PROVIDER}),
    Store("chat_mcp_oauth_requests", {"encrypted_payload": _PROVIDER}),
    Store("chat_extension_archives", {"encrypted_snapshot": _ARCHIVE}),
    Store("chat_plugin_bindings", {"encrypted_config": _CHAT}),
    Store("chat_git_credentials", {"token_ciphertext": _CHAT}),
    # Agents, skills and workspaces.
    Store("chat_agents", {"instructions": _CHAT}),
    Store("chat_skills", {"instructions": _CHAT}),
    Store("chat_workspaces", {"instructions": _CHAT}),
    Store("chat_commands", {"prompt_template_ciphertext": _CHAT}),
    Store("chat_extension_packages", {"manifest_ciphertext": _CHAT}),
    # Conversations.
    Store("chat_conversations", {"title": _CHAT}),
    Store("chat_messages", dict.fromkeys(
        ("content", "tool_calls", "citations", "reasoning", "attachments", "parts"), _CHAT,
    )),
    Store("chat_temp_threads", {"history": _CHAT}),
    Store("chat_context_checkpoints", {"summary_ciphertext": _CHAT}),
    Store("chat_input_derivations", {"content": _CHAT}),
    # Durable run journal.
    Store("chat_runs", {"request_payload": _CHAT_ROUTES, "capability_snapshot": _ROUTES}),
    Store("chat_run_providers", macs={_ROUTE_KEY: _run_provider_macs}, context=("run_id",), load=_load_run_routes),
    Store("chat_run_events", {"payload": _CHAT_ROUTES}),
    Store("chat_run_segments", {"result_payload": _CHAT_ROUTES, "usage_payload": _CHAT_ROUTES}),
    Store("chat_run_interactions", {"request_ciphertext": _CHAT, "response_ciphertext": _CHAT}),
    Store(
        "chat_tool_approvals", {"arguments_ciphertext": _CHAT},
        macs={"dispatch_hmac": _dispatch_macs, "decision_hmac": _decision_macs},
        context=("run_id", "call_id", "tool_name", "source", "effect", "tool_definition_hash", "config_fingerprint",
                 "destination_origin", "preview_fingerprint", "expires_at", "status", "decided_by_user_id", "decided_at"),
        load=_load_runs,
    ),
    Store("chat_delegation_calls", {"result_payload": _CHAT_ROUTES}),
    Store("chat_jobs", {"payload": _CHAT_ROUTES}),
    Store("chat_batch_items", {
        "request_ciphertext": _CHAT_ROUTES, "result_ciphertext": _CHAT_ROUTES, "capability_snapshot": _ROUTES,
    }),
    # Memory.
    Store("chat_memories", {"content": _CHAT}),
    Store("memory_vault_notes", {"body_ciphertext": _CHAT}, macs={"body_hash": _body_macs},
          context=("scope_key", "revision")),
    Store("memory_vault_revisions", {"body_ciphertext": _CHAT}, macs={"body_hash": _body_macs},
          context=("note_id", "revision"), load=_load_scope_keys),
    Store("chat_memory_outbox", macs={"content_hash": _content_macs, "event_key": _event_key_macs},
          context=("vault_note_id", "memory_id"), load=_load_fingerprints),
)
CHECKPOINTS = (
    Store("checkpoint_blobs", {"blob": CheckpointBlob()}, context=("type",)),
    Store("checkpoint_writes", {"blob": CheckpointBlob()}, context=("type",)),
)
MEMORY_INDEX = (
    Store("chat_memory_vectors", macs={"content_hash": _content_macs}, context=("memory_id",), load=_load_fingerprints),
)
DATABASES = {"mariadb": MARIADB, "checkpoints": CHECKPOINTS, "memory_index": MEMORY_INDEX}

# Migration 040 tables no released code writes. Their digests have no known construction, so rows block the run.
RESERVED = frozenset({"memory_vault_reviews", "memory_vault_feedback", "memory_vault_weekly_exports"})


# ── report ──────────────────────────────────────────────────────────────────


@dataclass
class Report:
    mode: str
    databases: dict[str, dict[str, Any]] = field(default_factory=dict)
    failures: list[dict] = field(default_factory=list)
    unverified: list[dict] = field(default_factory=list)
    missing: list[str] = field(default_factory=list)
    uncovered: list[str] = field(default_factory=list)
    other_writers: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    keys: dict[str, str] = field(default_factory=dict)
    reason: str | None = None
    error_type: str | None = None

    def add(self, listing: list[dict], store: str, ident: tuple) -> None:
        if len(listing) < _MAX_LISTED:
            listing.append({"store": store, "row": list(ident)})

    def total(self, state: str) -> int:
        return sum(counts[state] for database in self.databases.values() for counts in database["stores"].values())

    def as_dict(self) -> dict[str, Any]:
        states = ("old_key", "old_format", "new_key", "plaintext", "failed", "accepted", "unverified")
        return {
            "mode": self.mode,
            "ok": self.reason is None,
            "reason": self.reason,
            "error_type": self.error_type,
            "keys": self.keys,
            "totals": {state: self.total(state) for state in states},
            "databases": {
                name: {**database, "stores": {key: dict(counts) for key, counts in database["stores"].items()}}
                for name, database in self.databases.items()
            },
            "failures": self.failures,
            "unverified": self.unverified,
            "listing_truncated": max(self.total("failed"), self.total("unverified")) > _MAX_LISTED,
            "missing_tables_or_columns": self.missing,
            "uncovered": self.uncovered,
            "other_writers": self.other_writers,
            "notes": self.notes,
        }


@dataclass(frozen=True)
class Converted:
    state: str  # old_key | old_format | new_key
    plaintext: bytes  # with nested material already on the new key


@dataclass(frozen=True)
class Options:
    batch_rows: int = 500
    batch_bytes: int = 32 * 1024 * 1024
    commit_per_batch: bool = False
    allow_other_sessions: bool = False
    allow_uncovered: bool = False
    resume: bool = False
    accepted: frozenset[tuple[str, tuple[str, ...]]] = frozenset()
    progress: Callable[[str], None] = lambda _line: None


# ── engine ──────────────────────────────────────────────────────────────────


def _compare(conn: Connection, keys: list, values: tuple, order: Callable, bound: Callable):
    """Lexicographic key comparison. PostgreSQL indexes row values, MariaDB needs the expanded form."""
    if conn.dialect.name == "postgresql":
        row = tuple_(*(bindparam(None, value, type_=key.type) for key, value in zip(keys, values, strict=True)))
        return bound(tuple_(*keys), row)
    clause = bound(keys[-1], values[-1])
    for key, value in zip(reversed(keys[:-1]), reversed(values[:-1]), strict=True):
        clause = or_(order(key, value), and_(key == value, clause))
    return clause


class Rotation:
    def __init__(self, engines: dict[str, Engine], old: bytes, new: bytes, options: Options | None = None) -> None:
        self.engines = engines
        self.keys = Keys(old, new)
        self.options = options or Options()
        self.conns: dict[str, Connection] = {}
        self._tables: dict[tuple[str, str], Table] = {}
        self._touched: dict[str, tuple[str, ...]] = {}
        self._routes: tuple[dict, dict] | None = None
        self._route_cache: dict[str, tuple[str, str] | None] = {}
        self._fingerprints: dict[int, list[tuple[str, str]]] = {}
        self._report = Report("")
        self._database = ""
        self._partial = False

    # -- public --

    def run(self, mode: str) -> Report:
        report = self._report = Report(mode)
        try:
            for name, engine in self.engines.items():
                conn = engine.connect()
                self.conns[name] = conn.execution_options(isolation_level="AUTOCOMMIT")
                if mode == "apply":
                    self._lock(conn)
            self._inspect(report)
            if not report.missing:
                for name, conn in self.conns.items():
                    report.other_writers += [f"{name}: {found}" for found in self._writers(conn)]
                if mode == "apply":
                    self._refuse_writers(report)
                if "mariadb" in self.conns:
                    report.uncovered += self._uncovered(self.conns["mariadb"])
                for name in self.engines:
                    self._scan(name, write=False)
            report.reason = report.reason or self._blocked(mode)
            if mode == "apply" and report.reason is None:
                for name in self.engines:
                    self._write(name)
        except RotationError as exc:
            report.reason = str(exc)
        except (Exception, KeyboardInterrupt) as exc:
            # Driver errors can carry SQL parameters or row data; keep the class name only.
            report.reason, report.error_type = "rotation stopped", type(exc).__name__
        finally:
            for conn in self.conns.values():
                conn.close()
            self.conns = {}
        committed = [name for name, item in report.databases.items() if item.get("rows_rewritten")]
        if mode == "apply" and report.reason and (committed or self._partial):
            report.reason += f"; committed so far: {', '.join(committed) or 'some batches'}; run the same command again"
        return report

    # -- safety gates --

    def _lock(self, conn: Connection) -> None:
        """One rotation at a time; the lock lives as long as this connection."""
        held = True
        if conn.dialect.name == "postgresql":
            conn.execute(text("SET lock_timeout = '30s'"))
            held = conn.execute(select(func.pg_try_advisory_lock(_LOCK_ID))).scalar()
            if not held:  # The checkpoint and vector tables may share one database: our own lock is fine.
                held = not conn.execute(text(
                    "SELECT COUNT(*) FROM pg_locks l JOIN pg_stat_activity a ON a.pid = l.pid "
                    "WHERE l.locktype = 'advisory' AND l.granted AND l.objid = :id "
                    "AND l.database = (SELECT oid FROM pg_database WHERE datname = current_database()) "
                    "AND a.application_name IS DISTINCT FROM :name"
                ), {"id": _LOCK_ID, "name": _SESSION_NAME}).scalar()
        elif conn.dialect.name != "sqlite":
            try:
                held = conn.execute(select(func.get_lock(_LOCK_NAME, 0))).scalar() == 1
            except DBAPIError:
                # Some Galera releases reject GET_LOCK. A second run still shows up as another session.
                conn.rollback()
                self._report.notes.append("the database has no named locks; make sure only one rotation runs")
        if not held:
            raise RotationError("another rotation is running against this database")

    @staticmethod
    def _writers(conn: Connection) -> list[str]:
        found = []
        if conn.dialect.name == "mysql":
            sessions = conn.execute(text(
                "SELECT COUNT(*) FROM information_schema.processlist WHERE db = DATABASE() AND id <> CONNECTION_ID()"
            )).scalar()
            if sessions:
                found.append(f"{sessions} other database sessions")
        elif conn.dialect.name == "postgresql":
            sessions = conn.execute(text(
                "SELECT COUNT(*) FROM pg_stat_activity WHERE datname = current_database() "
                "AND backend_type = 'client backend' AND application_name IS DISTINCT FROM :name"
            ), {"name": _SESSION_NAME}).scalar()
            if sessions:
                found.append(f"{sessions} other database sessions")
        if conn.dialect.name != "postgresql" and inspect(conn).has_table("chat_worker_registrations"):
            now = datetime.now(UTC).replace(tzinfo=None)
            since = now - timedelta(seconds=_HEARTBEAT_SECONDS)
            for label, sql, moment in (
                ("workers with a recent heartbeat",
                 "SELECT COUNT(*) FROM chat_worker_registrations WHERE heartbeat_at > :moment", since),
                ("runs with an unexpired lease", "SELECT COUNT(*) FROM chat_runs WHERE lease_expires_at > :moment", now),
                ("jobs with an unexpired lease", "SELECT COUNT(*) FROM chat_jobs WHERE lease_expires_at > :moment", now),
            ):
                count = conn.execute(text(sql), {"moment": moment}).scalar()
                if count:
                    found.append(f"{count} {label}")
        return found

    def _refuse_writers(self, report: Report) -> None:
        sessions = [item for item in report.other_writers if item.endswith("database sessions")]
        if len(sessions) < len(report.other_writers):
            raise RotationError("a worker is still alive (recent heartbeat or lease); stop it and retry in 2 minutes")
        if sessions and not self.options.allow_other_sessions:
            raise RotationError(
                "other database sessions are open; stop every Lumen writer, or pass --allow-other-sessions "
                "if they are only idle proxy pool connections"
            )

    def _inspect(self, report: Report) -> None:
        """Every inventoried table and column must exist."""
        for name, conn in self.conns.items():
            if not getattr(conn.dialect, "is_mariadb", True):
                raise RotationError("only MariaDB is supported")
            inspector = inspect(conn)
            for store in DATABASES[name]:
                if not inspector.has_table(store.table):
                    report.missing.append(f"{name}: {store.table}")
                    continue
                table = self._tables[name, store.table] = self._reflect(conn, store.table)
                report.missing += [f"{name}: {store.table}.{item}" for item in store.names if item not in table.c]
                if conn.dialect.name == "mysql":
                    self._touched[store.table] = tuple(conn.execute(text(
                        "SELECT column_name FROM information_schema.columns WHERE table_schema = DATABASE() "
                        "AND table_name = :name AND extra LIKE '%on update%'"
                    ), {"name": store.table}).scalars())

    @staticmethod
    def _reflect(conn: Connection, name: str) -> Table:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", SAWarning)  # pgvector's column type
            return Table(name, MetaData(), autoload_with=conn, resolve_fks=False)

    def _uncovered(self, conn: Connection) -> list[str]:
        """Key-bound data outside the inventory. Scans values: many ciphertext columns have ordinary names."""
        found = []
        covered = {store.table: {*store.columns, *store.macs} for store in MARIADB}
        for name in sorted(inspect(conn).get_table_names()):
            table = self._reflect(conn, name)
            if name in RESERVED:
                if conn.execute(select(literal(1)).select_from(table).limit(1)).first():
                    found.append(name)
                continue
            columns = [
                item for item in table.c
                if isinstance(item.type, String | LargeBinary | JSON) and item.name not in covered.get(name, ())
                and (getattr(item.type, "length", None) or 1 << 20) >= 40
            ]
            if not columns:
                continue
            hits = conn.execute(select(*(
                func.max(case((type_coerce(item, String).regexp_match(_SUSPECT), 1), else_=0)) for item in columns
            ))).one()
            found += [f"{name}.{item.name}" for item, hit in zip(columns, hits, strict=True) if hit]
        return found

    def _blocked(self, mode: str) -> str | None:
        report, options = self._report, self.options
        if report.missing:
            return "tables or columns are missing; use the image version that matches this schema"
        if report.total("failed"):
            if not report.total("old_key") and not report.total("new_key"):
                return "no value opens with either key; check that the old key is the one these databases use"
            return "some values open under neither key; see failures"
        if report.uncovered and not options.allow_uncovered:
            return "ciphertext or reserved rows outside the inventory; see uncovered"
        if mode == "verify" and report.total("old_key") + report.total("old_format"):
            return "some values are still under the old key"
        if mode == "apply":
            # Swapped key files look exactly like a finished rotation: everything already opens with "new".
            if report.total("new_key") and not report.total("old_key") + report.total("old_format") and not options.resume:
                return ("nothing is under the old key: the key files may be swapped; compare the fingerprints, "
                        "and pass --resume only if an earlier --apply already finished")
            # The size of a Galera writeset cannot be predicted reliably; a late refusal would cost the whole run.
            if not options.commit_per_batch and "mariadb" in self.conns \
                    and dict(self._galera_limits(self.conns["mariadb"])).get("wsrep_on", "OFF").upper() == "ON":
                return "this is a Galera cluster; use --commit-per-batch"
        return None

    @staticmethod
    def _galera_limits(conn: Connection) -> list[tuple[str, str]]:
        if conn.dialect.name != "mysql":
            return []
        return [tuple(row) for row in conn.execute(text(
            "SHOW GLOBAL VARIABLES WHERE Variable_name = 'wsrep_on'"
        ))]

    # -- walking a database --

    def count(self, store: str, state: str, amount: int = 1) -> None:
        stores = self._report.databases[self._database]["stores"]
        stores.setdefault(store, Counter())[state] += amount

    def _chunks(self, conn: Connection, table: Table, columns: list) -> Iterator[tuple[tuple, tuple]]:
        """Contiguous primary-key ranges bounded by row count and by stored bytes."""
        keys = list(table.primary_key.columns)
        size = sum((func.coalesce(func.length(item), 0) for item in columns), literal(0))
        last: tuple | None = None
        while True:
            query = select(*keys, size).order_by(*keys).limit(self.options.batch_rows)
            if last is not None:
                query = query.where(_compare(conn, keys, last, operator.gt, operator.gt))
            page = conn.execute(query).all()
            first, used = None, 0
            for *key, length in page:
                key = tuple(key)
                if first is not None and used + int(length) > self.options.batch_bytes:
                    yield first, last
                    first, used = None, 0
                first, last, used = first if first is not None else key, key, used + int(length)
            if first is not None:
                yield first, last
            if len(page) < self.options.batch_rows:
                return

    def _scan(self, name: str, *, write: bool) -> None:
        conn = self.conns[name]
        self._database = name
        database = self._report.databases.setdefault(
            name, {"stores": {}, "rows": 0, "rows_to_rewrite": 0, "bytes_to_rewrite": 0, "seconds": 0.0},
        )
        started = time.monotonic()
        for store in DATABASES[name]:
            table = self._tables[name, store.table]
            keys = list(table.primary_key.columns)
            wanted = [table.c[item] for item in dict.fromkeys((*(key.name for key in keys), *store.names))]
            rows = 0
            for first, last in self._chunks(conn, table, [table.c[item] for item in store.columns]):
                query = select(*wanted).where(
                    _compare(conn, keys, first, operator.gt, operator.ge),
                    _compare(conn, keys, last, operator.lt, operator.le),
                )
                batch = [dict(row) for row in conn.execute(query.with_for_update() if write else query).mappings()]
                if store.load is not None:
                    store.load(self, batch)
                pending = []
                for row in batch:
                    ident = tuple(row[key.name] for key in keys)
                    changes, plain = self._plan(store, row, ident, write=write)
                    if changes:
                        pending.append((ident, changes, plain))
                        database["rows_to_rewrite"] += 1
                        database["bytes_to_rewrite"] += sum(len(row[item] or "") for item in store.columns)
                rows += len(batch)
                if write:
                    self._store(conn, store, table, keys, query, pending)
                    if self.options.commit_per_batch and pending:
                        conn.commit()
                        self._partial = True
            database["rows"] += rows
            if rows:
                self.options.progress(f"{'apply' if write else 'read'} {name} {store.table}: {rows} rows")
        database["seconds"] = round(time.monotonic() - started, 1)

    def _plan(self, store: Store, row: Row, ident: tuple, *, write: bool) -> tuple[dict[str, Any], Plain]:
        """Classify one row; return the columns to replace and the row's plaintexts. Seals only with ``write``."""
        plain: Plain = {}
        changes: dict[str, Any] = {}
        for name, codec in store.columns.items():
            label, value = f"{store.table}.{name}", row[name]
            if value is None or not len(value):
                self.count(label, "empty")
                continue
            if isinstance(codec, RouteJson):
                rewritten = codec.rewrite(self, value, label)
                if rewritten != value:
                    changes[name] = rewritten
                continue
            if codec.is_plaintext(value, row):
                self.count(label, "plaintext")
                plain[name] = value if isinstance(value, bytes) else value.encode()
                continue
            try:
                converted = self.convert(codec, value, row, label)
            except Undecryptable:
                accepted = (label, tuple(map(str, ident))) in self.options.accepted
                self.count(label, "accepted" if accepted else "failed")
                if not accepted:
                    self._report.add(self._report.failures, label, ident)
                continue
            self.count(label, converted.state)
            plain[name] = converted.plaintext
            if converted.state != "new_key":
                changes[name] = codec.seal(self.keys, converted.plaintext, row) if write else value
        for name, build in store.macs.items():
            label, value = f"{store.table}.{name}", row[name]
            pair = build(self, row, plain) if value else _ABSENT
            if pair == _ABSENT:
                self.count(label, "empty")
                continue
            state = _mac_state(value, pair)
            self.count(label, state)
            if state == "old_key":
                changes[name] = pair[NEW]
            elif state == "unverified":
                self._report.add(self._report.unverified, label, ident)
        return changes, plain

    def convert(self, codec: Sealed | CheckpointBlob, value: Any, row: dict, label: str) -> Converted:
        """Try both keys; the AEAD tag decides. Nested material is moved to the new key on the way."""
        for which in (OLD, NEW):
            try:
                plaintext, current = codec.open(self.keys, which, value, row)
            except Undecryptable:
                continue
            inner = codec.nested(self, plaintext, label) if codec.nested else plaintext
            if which == OLD or inner != plaintext:
                return Converted("old_key", inner)
            return Converted("new_key" if current else "old_format", inner)
        raise Undecryptable

    # -- writing --

    def _write(self, name: str) -> None:
        """One transaction (or one per batch); any surprise rolls the open transaction back."""
        report, database = self._report, self._report.databases[name]
        if not database["rows_to_rewrite"]:
            database["committed"] = True
            return
        conn = self.conns[name]
        conn.rollback()
        conn.execution_options(isolation_level="REPEATABLE READ" if conn.dialect.name != "sqlite" else "SERIALIZABLE")
        self._report = Report("apply")
        try:
            self._scan(name, write=True)
            conn.commit()
            database["committed"] = True
            database["rows_rewritten"] = self._report.databases[name]["rows_to_rewrite"]
            database["apply_seconds"] = self._report.databases[name]["seconds"]
        finally:
            self._report = report
            conn.rollback()
            conn.execution_options(isolation_level="AUTOCOMMIT")

    def _store(self, conn: Connection, store: Store, table: Table, keys: list, query, pending: list) -> None:
        if self._report.failures:
            raise RotationError("a row stopped opening between the check and the write; nothing in this transaction kept")
        if not pending:
            return
        for ident, changes, _plain in pending:
            # Rotation is not an edit: keep ON UPDATE timestamps, which order lists for users.
            untouched = {item: table.c[item] for item in self._touched.get(store.table, ())}
            result = conn.execute(
                update(table).where(*(key == value for key, value in zip(keys, ident, strict=True)))
                .values({**changes, **untouched})
            )
            if result.rowcount != 1:
                raise RotationError("a row changed while it was being rotated")
        expected = {ident: (changes, plain) for ident, changes, plain in pending}
        stored = [dict(row) for row in conn.execute(query).mappings()]
        if store.load is not None:
            store.load(self, stored)
        for row in stored:
            ident = tuple(row[key.name] for key in keys)
            if ident not in expected:
                continue
            changes, plain = expected.pop(ident)
            # Bytes landed as sent; opened again, the row holds the same plaintexts and nothing left to change.
            if any(row[item] != value for item, value in changes.items()) or self._plan(
                store, row, ident, write=False,
            ) != ({}, plain) or self._report.failures:
                raise RotationError("verification of a rewritten row failed")
        if expected:
            raise RotationError("verification of a rewritten row failed")

    # -- lookups for keyed digests --

    def attach(self, rows: list[Row], local: str, table: str, key: str, fields: tuple[str, ...]) -> None:
        """Copy fields of a parent row in as ``<table>.<field>`` (``None`` when the parent is gone)."""
        source = self.conns["mariadb"]
        parent = self._tables["mariadb", table]
        query = select(parent.c[key], *(parent.c[item] for item in fields)).where(
            parent.c[key].in_({row[local] for row in rows}),
        )
        parents = {row[0]: row[1:] for row in source.execute(query)}
        for row in rows:
            values = parents.get(row[local], (None,) * len(fields))
            row.update({f"{table}.{item}": value for item, value in zip(fields, values, strict=True)})

    def fingerprints(self, note_id: int | None) -> list[tuple[str, str]]:
        """(old, new) content digests of every revision of one note, or of a pre-vault memory row."""
        from lumen.services.memory_store import memory_content_fingerprint

        if note_id is None:
            return []
        if note_id not in self._fingerprints:
            source, pairs, last = self.conns["mariadb"], [], 0
            revisions = self._tables["mariadb", "memory_vault_revisions"]
            memories = self._tables["mariadb", "chat_memories"]
            while True:
                page = source.execute(
                    select(revisions.c.revision, revisions.c.body_ciphertext)
                    .where(revisions.c.note_id == note_id, revisions.c.revision > last)
                    .order_by(revisions.c.revision).limit(50)
                ).all()
                pairs += [self._content_pair(body, memory_content_fingerprint) for _revision, body in page]
                if len(page) < 50:
                    break
                last = page[-1][0]
            if not pairs:
                body = source.execute(select(memories.c.content).where(memories.c.id == note_id)).scalar()
                pairs.append(self._content_pair(body, memory_content_fingerprint))
            if len(self._fingerprints) >= 10_000:
                self._fingerprints.clear()
            self._fingerprints[note_id] = [pair for pair in dict.fromkeys(pairs) if pair is not None]
        return self._fingerprints[note_id]

    def _content_pair(self, body: str | None, build: Callable[[str], str]) -> tuple[str, str] | None:
        if not body:
            return None
        try:
            plaintext = (
                body if _CHAT.is_plaintext(body, {}) else self.convert(_CHAT, body, {}, "").plaintext.decode()
            )
        except Undecryptable:
            return None
        return self.keys.macs(lambda _which: build(plaintext))

    def route_macs(self, node: dict) -> tuple[str, str] | None:
        """Digest of the live provider configuration a frozen route points at, under both keys."""
        from lumen.services.providers import routing

        ref = node.get("provider_auth")
        provider_id, model_id = node.get("provider_id"), node.get("model_id")
        if not isinstance(ref, dict) or not isinstance(provider_id, int) or not isinstance(model_id, int | None):
            return None
        cache_key = json.dumps([provider_id, model_id, ref], sort_keys=True)
        if cache_key not in self._route_cache:
            providers, models = self._live_routes()
            provider, model = providers.get(provider_id), models.get(model_id)
            pair = None
            if provider is not None and (model_id is None or (model is not None and model.provider_id == provider_id)):
                try:
                    pair = self.keys.macs(lambda _which: (
                        routing._resolved_provider(provider, ref=ref) if model_id is None
                        else routing._resolved_model(model, provider, ref=ref)
                    )[_ROUTE_KEY])
                except Exception:
                    # Not resolvable by this image, so the service refuses this snapshot under any key.
                    pair = None
            self._route_cache[cache_key] = pair
        return self._route_cache[cache_key]

    def _live_routes(self) -> tuple[dict, dict]:
        if self._routes is None:
            from sqlalchemy.orm import Session

            import lumen.models  # noqa: F401 — configure every mapper
            from lumen.models.chat_db import LlmModel, LlmProvider

            # A second connection: ORM session teardown must not touch the rotation transaction.
            with self.engines["mariadb"].connect() as conn, Session(bind=conn) as session:
                providers = {row.id: row for row in session.scalars(select(LlmProvider))}
                models = {row.id: row for row in session.scalars(select(LlmModel))}
                session.expunge_all()
            for provider in providers.values():
                for account in provider.accounts:
                    # Eligibility (cooldown, expiry, environment keys) gates execution but is not part of the
                    # digest. Neutralise it on these detached copies; a digest still has to match to be re-keyed.
                    for item in (account, *account.credentials):
                        item.is_active, item.allowed_model_ids, item.allowed_capabilities = True, None, None
                    for credential in account.credentials:
                        credential.expires_at = credential.cooldown_until = credential.subscription_expires_at = None
                        credential.subscription_status = "configured"
                        credential.encrypted_api_key = credential.encrypted_subscription_tokens = "present"
            self._routes = providers, models
        return self._routes


# ── command line ────────────────────────────────────────────────────────────


class _Parser(argparse.ArgumentParser):
    def error(self, message: str) -> None:
        # argparse quotes the offending argument, which may be a key someone passed by mistake.
        self.exit(2, "invalid arguments; keys and URLs are only read from files or the environment (see --help)\n")


def _secret(label: str, path: str | None, env: str) -> str | None:
    """Read one secret from a private file or the environment, never from argv."""
    from_env = os.environ.get(env, "").strip()
    if path and from_env:
        raise RotationError(f"{label}: give either a file or {env}, not both")
    if not path:
        return from_env or None
    target = Path(path)
    try:
        mode = target.stat().st_mode
        if not stat.S_ISREG(mode) or mode & 0o077:
            raise RotationError(f"{label}: file must be a regular file with mode 0600 or stricter")
        return target.read_text(encoding="utf-8").strip() or None
    except (OSError, UnicodeError):
        raise RotationError(f"{label}: file is not readable") from None


def _key(label: str, path: str | None, env: str) -> bytes:
    value = _secret(label, path, env)
    if value is None:
        raise RotationError(f"{label}: set {env} or pass the matching --*-key-file option")
    if not _KEY_RE.fullmatch(value):
        raise RotationError(f"{label}: must be exactly 64 hexadecimal characters")
    return bytes.fromhex(value)


def require_strong_key(key: bytes) -> None:
    """Reject keys that were typed, patterned or derived from text. 32 random bytes fail about once in 10^10."""
    steps = {(after - before) % 256 for before, after in zip(key, key[1:], strict=False)}
    if len(set(key)) < 20 or len(steps) < 8 or all(0x20 <= item < 0x7F for item in key):
        raise RotationError("new key: is not random; generate it with `openssl rand -hex 32`")


def fingerprint(key: bytes) -> str:
    """Safe to print: a truncated digest under its own domain, used for nothing else."""
    return hashlib.sha256(b"lumen master key rotation fingerprint\0" + key).hexdigest()[:12]


def _service_key_role(old: bytes, new: bytes) -> str:
    """Which of the two keys the service configuration holds: old, new, other or unset."""
    from lumen.config import get_settings

    value = get_settings().lumen_encryption_key.strip()
    if not _KEY_RE.fullmatch(value):
        return "unset"
    live = bytes.fromhex(value)
    return "old" if hmac.compare_digest(live, old) else "new" if hmac.compare_digest(live, new) else "other"


def _no_core_dumps() -> None:
    try:
        import resource

        resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    except (ImportError, OSError, ValueError):
        pass


def _database_url(label: str, path: str | None, env: str, setting: str) -> str | None:
    """An explicit URL wins; otherwise use the configuration the stopped service itself was started with."""
    from lumen.config import get_settings

    return _secret(label, path, env) or getattr(get_settings(), setting) or None


def _mariadb_engine(url: str) -> Engine:
    parsed = make_url(url)
    if parsed.get_backend_name() not in {"mysql", "mariadb"}:
        raise RotationError("database URL: only MariaDB is supported")
    return create_engine(parsed.set(drivername="mysql+pymysql"), hide_parameters=True)


def _postgres_engine(dsn: str) -> Engine:
    import psycopg

    # Hand the DSN to libpq unchanged, as the service does, instead of reparsing it.
    return create_engine(
        "postgresql+psycopg://", hide_parameters=True,
        creator=lambda: psycopg.connect(dsn, application_name=_SESSION_NAME),
    )


def _accepted(path: str | None) -> frozenset[tuple[str, tuple[str, ...]]]:
    """JSON lines copied from ``failures``: {"store": "table.column", "row": [key, ...]}."""
    if not path:
        return frozenset()
    try:
        entries = [json.loads(line) for line in Path(path).read_text(encoding="utf-8").splitlines() if line.strip()]
        return frozenset((entry["store"], tuple(map(str, entry["row"]))) for entry in entries)
    except (OSError, ValueError, KeyError, TypeError):
        raise RotationError("undecryptable list: expected one failures entry per line as JSON") from None


def _parser() -> argparse.ArgumentParser:
    parser = _Parser(
        prog="python -m lumen.scripts.rotate_master_key", allow_abbrev=False,
        description="Move Lumen's encrypted data to a new lumen_encryption_key (services stopped)",
    )
    mode = parser.add_mutually_exclusive_group(required=True)
    for name, text_ in (
        ("check", "Read-only: decrypt everything, count per location, list undecryptable rows by id"),
        ("apply", "Check every database, then re-encrypt; one transaction per database"),
        ("verify", "Read-only: everything opens with the new key and nothing is left under the old one"),
    ):
        mode.add_argument(f"--{name}", dest="mode", action="store_const", const=name, help=text_)
    parser.add_argument("--old-key-file", help="0600 file with the current 64-hex key (or ROTATION_OLD_KEY)")
    parser.add_argument("--new-key-file", help="0600 file with the new 64-hex key (or ROTATION_NEW_KEY)")
    parser.add_argument("--database-url-file", help="0600 file (or ROTATION_DATABASE_URL); default: Lumen config")
    parser.add_argument("--checkpoint-url-file", help="0600 file (or ROTATION_CHECKPOINT_URL); default: Lumen config")
    parser.add_argument("--memory-index-url-file", help="0600 file (or ROTATION_MEMORY_INDEX_URL); default: Lumen config")
    parser.add_argument("--no-checkpoints", action="store_true", help="No PostgreSQL checkpointer was ever used")
    parser.add_argument("--no-memory-index", action="store_true", help="No pgvector memory index was ever used")
    parser.add_argument("--writers-stopped", action="store_true",
                        help="Required for --apply: every Lumen API, worker, controller and guest is stopped")
    parser.add_argument("--allow-other-sessions", action="store_true",
                        help="Proceed although other sessions are open on the database (idle proxy pools only)")
    parser.add_argument("--allow-uncovered", action="store_true",
                        help="Proceed although `uncovered` lists columns; review each one first")
    parser.add_argument("--allow-undecryptable-file",
                        help="File of `failures` entries (JSON lines) to leave untouched instead of aborting")
    parser.add_argument("--commit-per-batch", action="store_true",
                        help="Commit each batch (Galera or very large tables); an interrupted run is resumed, not rolled back")
    parser.add_argument("--resume", action="store_true",
                        help="An earlier --apply already moved everything; accept that nothing is left to do")
    parser.add_argument("--rollback", action="store_true",
                        help="Going back to the previous key: skip the configuration match and the new-key strength check")
    parser.add_argument("--batch-rows", type=int, default=500)
    parser.add_argument("--batch-mib", type=int, default=32)
    return parser


def _engines(args: argparse.Namespace) -> dict[str, Engine]:
    url = _database_url("database URL", args.database_url_file, "ROTATION_DATABASE_URL", "database_url")
    if url is None:
        raise RotationError("database URL: set ROTATION_DATABASE_URL or run with the service configuration")
    engines = {"mariadb": _mariadb_engine(url)}
    for name, skip, path, env, setting, flag in (
        ("checkpoints", args.no_checkpoints, args.checkpoint_url_file, "ROTATION_CHECKPOINT_URL",
         "chat_checkpointer_postgres_url", "--no-checkpoints"),
        ("memory_index", args.no_memory_index, args.memory_index_url_file, "ROTATION_MEMORY_INDEX_URL",
         "chat_memory_pgvector_url", "--no-memory-index"),
    ):
        if skip:
            continue
        dsn = _database_url(f"{name} URL", path, env, setting)
        if dsn is None:
            # Silence here would leave data behind that nothing can read after the switch.
            raise RotationError(f"{name} URL: not configured; set {env}, or pass {flag} if it was never used")
        engines[name] = _postgres_engine(dsn)
    return engines


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    # Library log lines could quote rows; this command reports only what Report holds.
    level = logging.root.manager.disable
    logging.disable(logging.CRITICAL)
    try:
        return _main(args)
    finally:
        logging.disable(level)


def _main(args: argparse.Namespace) -> int:
    _no_core_dumps()
    try:
        old = _key("old key", args.old_key_file, "ROTATION_OLD_KEY")
        new = _key("new key", args.new_key_file, "ROTATION_NEW_KEY")
        if old == new:
            raise RotationError("old and new keys are the same")
        if not args.rollback:
            require_strong_key(new)
        role = _service_key_role(old, new)
        if args.mode != "verify" and role != "old" and not args.rollback:
            raise RotationError(
                f"the old key is not the one in the service configuration (configuration holds: {role}); "
                "the key files may be swapped"
            )
        if args.mode == "apply" and not args.writers_stopped:
            raise RotationError("--apply needs --writers-stopped: stop every Lumen API, worker, controller and guest first")
        if args.batch_rows < 1 or args.batch_mib < 1:
            raise RotationError("batch limits must be positive")
        options = Options(
            batch_rows=args.batch_rows, batch_bytes=args.batch_mib * 1024 * 1024,
            commit_per_batch=args.commit_per_batch, allow_other_sessions=args.allow_other_sessions,
            allow_uncovered=args.allow_uncovered, resume=args.resume, accepted=_accepted(args.allow_undecryptable_file),
            progress=lambda line: print(line, file=sys.stderr, flush=True),
        )
        engines = _engines(args)
        try:
            report = Rotation(engines, old, new, options).run(args.mode)
            report.keys = {"old": fingerprint(old), "new": fingerprint(new), "service_configuration": role}
            try:
                require_strong_key(old)
            except RotationError:
                report.notes.append("the old key looks non-random; going back to it needs --rollback")
        finally:
            for engine in engines.values():
                engine.dispose()
    except RotationError as exc:
        print(json.dumps({"mode": args.mode, "ok": False, "reason": str(exc)}, ensure_ascii=False))
        return 2
    except Exception as exc:
        # Configuration and driver errors can quote URLs. Print the type only.
        print(json.dumps({"mode": args.mode, "ok": False, "reason": "rotation failed", "error_type": type(exc).__name__}))
        return 1
    print(json.dumps(report.as_dict(), indent=2, default=str))
    return 0 if report.reason is None else 1


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
