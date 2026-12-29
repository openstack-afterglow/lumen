from types import SimpleNamespace

import pytest

from lumen.services.model_display_order import automatic_model_key, order_provider_models, ranked_model_rows
from lumen.services.native_catalog import native_catalog

OPENAI = [
    "gpt-image-2.6-sunburst",
    "gpt-image-2.6-flare",
    "gpt-image-2.5-sunburst",
    "gpt-image-2.5-flare",
    "gpt-image-2",
]
GOOGLE = [
    "gemini-nano-banana-2.1",
    "gemini-nano-banana-3",
    "gemini-3.1-flash-image",
    "gemini-3.1-flash-lite-image",
    "gemini-3-pro-image",
    "gemini-2.5-flash-image",
]


def provider(kind, row_id=1):
    return SimpleNamespace(id=row_id, provider_type=kind, api_base=None)


def models(ids):
    return [
        SimpleNamespace(id=i, model_name=name, sort_order=0, display_name="Editable") for i, name in enumerate(ids, 1)
    ]


@pytest.mark.parametrize(
    ("kind", "screenshot", "ordered"),
    [
        ("openai", OPENAI, OPENAI),
        ("gemini", GOOGLE, [GOOGLE[i] for i in (4, 1, 0, 2, 5, 3)]),
    ],
)
def test_screenshot_models(kind, screenshot, ordered):
    catalog = native_catalog()["providers"][kind]["models"]
    assert set(screenshot) <= {entry["id"] for entry in catalog if entry["kind"] == "image"}
    rows = models(screenshot)
    assert [row.model_name for row in order_provider_models(rows, provider(kind))] == ordered
    assert [row.model_name for row in order_provider_models(reversed(rows), provider(kind))] == ordered


def test_stored_order_preserves_legacy_zero_and_applies_before_filtering():
    first, second = provider("gemini", 20), provider("openai", 10)
    image, pro, inactive = models([GOOGLE[3], GOOGLE[4], "inactive"])
    inactive.sort_order = 5
    inactive.is_active = False
    newer, older = models(["gpt-5", "gpt-4"])
    rows = [(image, first), (pro, first), (inactive, first), (older, second), (newer, second)]
    assert [(row.model_name, group.id, rank) for row, group, rank in ranked_model_rows(rows)] == [
        (GOOGLE[3], 20, 1),
        (GOOGLE[4], 20, 2),
        ("inactive", 20, 3),
        ("gpt-5", 10, 1),
        ("gpt-4", 10, 2),
    ]


def test_automatic_order_uses_tier_numeric_version_and_snapshot_date():
    ids = ["gemini-10-flash", "gemini-2-pro", "gemini-2-flash-lite", "gemini-2.9-flash", "gemini-10-flash-2026-10-01"]
    assert sorted(ids, key=automatic_model_key, reverse=True) == [ids[i] for i in (1, 4, 0, 3, 2)]
    assert automatic_model_key("model-2-2026-10-01") > automatic_model_key("model-2-20260901")


@pytest.mark.parametrize("ids", [
    ["claude-fable-5", "claude-opus-5-5", "claude-opus-5", "claude-opus-4-8", "claude-opus-4-5-20251101",
     "claude-sonnet-5", "claude-sonnet-4-6", "claude-sonnet-4-5-20250929", "claude-haiku-5-5"],
    ["gpt-6-astra", "gpt-5.5-pro", "gpt-6-sol", "gpt-4o", "gpt-6-terra", "gpt-4o-mini", "gpt-6-luna", "gpt-5.4-nano"],
    ["gemini-4-carbon", "gemini-3.1-pro-preview", "gemini-4-hydrogen", "gemini-3.8-flash", "gemini-3.5-flash-lite"],
])
def test_family_tiers_and_hyphenated_versions(ids):
    assert sorted(reversed(ids), key=automatic_model_key, reverse=True) == ids
