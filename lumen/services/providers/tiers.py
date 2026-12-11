"""Administrator model tiers: ordered fallback chains per tier and one default model per non-chat role."""

from __future__ import annotations

from typing import Literal

ModelTier = Literal["exp", "slow", "default", "smol"]
# Specialist, advanced, default and small. Each tier is an ordered chain; position 1 is its primary model.
MODEL_TIERS: tuple[ModelTier, ...] = ("exp", "slow", "default", "smol")
MODEL_ROLES = ("search", "image", "tts", "stt", "realtime", "embedding", "decision")
MAX_TIER_MODELS = 16
