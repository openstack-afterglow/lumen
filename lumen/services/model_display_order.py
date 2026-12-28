"""Provider-local display order, separate from routing tiers and stored ranks."""

from __future__ import annotations

import re
from functools import cache
from itertools import groupby
from operator import attrgetter

# A dated snapshot suffix is a release identifier, unlike the catalog's `verified_at`.
_SNAPSHOT = re.compile(r"-(20\d{2}-\d{2}-\d{2}|20\d{6})$")
_VERSION = re.compile(r"v?([1-9]\d?(?:\.\d+)*)o?")  # 5.4, 4o, v4
_MINOR = re.compile(r"\d{1,2}")  # the second half of claude-opus-4-8
_O_SERIES = re.compile(r"o([1-9])")
# Family words in model IDs; everything else is the standard tier (2). Codename ranks
# (fable/mythos, astra/sol/terra/luna, carbon/neon/argon) follow the catalog's token prices.
_TIERS = (
    (0, {"lite", "nano", "haiku", "luna"}),
    (1, {"flash", "mini", "small", "terra"}),
    (4, {"fable", "mythos"}),
    (3, {"pro", "ultra", "opus", "astra", "carbon", "neon", "argon"}),
)


def _version(model_id: str) -> tuple[int, ...]:
    tokens = model_id.rsplit("/", 1)[-1].split("-")
    for i, token in enumerate(tokens):
        if match := _VERSION.fullmatch(token):
            parts = [int(part) for part in match[1].split(".")]
            for minor in tokens[i + 1:]:
                if not _MINOR.fullmatch(minor):
                    break
                parts.append(int(minor))
            while parts[-1] == 0:
                parts.pop()
            return tuple(parts)
    match = _O_SERIES.fullmatch(tokens[0])
    return (int(match[1]),) if match else ()


def automatic_model_key(model_id: str) -> tuple:
    """Higher tier, then newer version and snapshot. Never inspect an editable display name."""
    model_id = model_id.lower().removeprefix("models/")
    snapshot = _SNAPSHOT.search(model_id)
    if snapshot:
        model_id = model_id[:snapshot.start()]
    # Nano Banana is the product family, not a nano-tier suffix.
    tokens = set(re.split(r"[-/.]", model_id.replace("nano-banana", "banana")))
    tier = next((rank for rank, names in _TIERS if names & tokens), 2)
    return tier, _version(model_id), snapshot[1].replace("-", "") if snapshot else ""


def order_catalog_entries(entries: list[dict]) -> list[dict]:
    return sorted(entries, key=lambda entry: automatic_model_key(entry["id"]), reverse=True)


def order_provider_models(models, provider):
    from lumen.services.provider_metadata import native_catalog_entry

    # Zero is both the legacy default and legacy drag position #1. A nonzero
    # anywhere (even on a hidden row) means preserve the *entire* stored order.
    rows = sorted(models, key=attrgetter("sort_order", "id"))
    if any(model.sort_order for model in rows):
        return rows

    def key(model):
        entry = native_catalog_entry(model.model_name, provider.provider_type, provider.api_base)
        canonical = entry.get("id", model.model_name)
        # Same-generation variants use the reviewed catalog order, then stable row ID.
        positions = _catalog_positions(provider.provider_type) if entry else {}
        return (*automatic_model_key(canonical), -positions.get(canonical, 0))

    return sorted(rows, key=key, reverse=True)


@cache
def _catalog_positions(provider_type: str) -> dict[str, int]:
    from lumen.services.native_catalog import native_catalog

    entries = native_catalog()["providers"].get(provider_type, {}).get("models", [])
    return {entry["id"]: i + 1 for i, entry in enumerate(entries)}


def ranked_model_rows(rows):
    """Rank once against the complete provider list, before any view-specific filters."""
    for _, group in groupby(rows, key=lambda pair: pair[1].id):
        pairs = list(group)
        provider = pairs[0][1]
        for rank, model in enumerate(order_provider_models((model for model, _ in pairs), provider), 1):
            yield model, provider, rank
