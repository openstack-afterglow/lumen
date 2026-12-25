"""One vocabulary for usage limits: the numbers a check compared and the refusal a caller sees.

``credit`` builds a ``LimitStatus`` for every ceiling it enforces and the limits view returns the same
objects, so a displayed number always explains a refusal. Codes and header names are public contract.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import UTC, datetime
from decimal import Decimal

LIMIT_SOURCE_HEADER = "X-Lumen-Limit-Source"
PROVIDER_RATE_LIMITED = "provider_rate_limited"
DOMAIN_CREDIT_INSUFFICIENT = "domain_credit_insufficient"

_NAMES = {
    "api_key_monthly": "this API key's monthly credit limit",
    "api_key_weekly": "this API key's weekly credit limit",
    "user_monthly": "the user's monthly credit limit",
    "user_weekly": "the user's weekly credit limit",
}
REFUSAL_CODES = frozenset({*(f"{kind}_limit" for kind in _NAMES), DOMAIN_CREDIT_INSUFFICIENT})
MAX_RETRY_AFTER_SECONDS = 86_400


@dataclass(frozen=True)
class LimitStatus:
    """One credit ceiling as the reservation check sees it. ``limit=None`` means unlimited."""

    kind: str
    used: Decimal
    reserved: Decimal
    limit: Decimal | None
    resets_at: datetime | None
    api_key_id: int | None = None
    label: str | None = None
    active: bool = True

    @property
    def blocked(self) -> bool:
        return not self.active or (self.limit is not None and self.used + self.reserved >= self.limit)

    def named(self, label: str | None) -> LimitStatus:
        return replace(self, label=label)

    def public(self) -> dict:
        return {
            "kind": self.kind, "api_key_id": self.api_key_id, "label": self.label,
            "used": float(self.used), "reserved": float(self.reserved),
            "limit": float(self.limit) if self.limit is not None else None,
            "unit": "credits", "resets_at": iso(self.resets_at), "blocked": self.blocked,
        }


def iso(value: datetime | None) -> str | None:
    if value is None:
        return None
    value = value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)
    return value.isoformat(timespec="seconds").replace("+00:00", "Z")


def _credits(value: Decimal) -> str:
    text = format(value.quantize(Decimal("0.01")), "f")
    return text.rstrip("0").rstrip(".") if "." in text else text


def refusal_message(code: str | None, status: LimitStatus | None, *, requested: Decimal | None = None) -> str | None:
    """Public English text of a Lumen credit refusal, or ``None`` when the refusal has no known limit.

    A domain pool refusal never carries numbers: most callers may not see the pool's balance.
    """
    if code == DOMAIN_CREDIT_INSUFFICIENT:
        return (f"Lumen usage limit reached ({code}): the organization's credit pool cannot cover this request. "
                "Ask an organization manager. This is not a provider rate limit.")
    if status is None or status.limit is None:
        return None
    needs = f", and this request holds up to {_credits(requested)}" if requested else ""
    reset = iso(status.resets_at)
    return (f"Lumen usage limit reached ({code}): {_NAMES[status.kind]}. Used {_credits(status.used)}, reserved "
            f"{_credits(status.reserved)}, limit {_credits(status.limit)} credits{needs}."
            + (f" Resets at {reset}." if reset else "") + " This is not a provider rate limit.")


def retry_after_seconds(value: object) -> int | None:
    """A provider wait time in whole seconds, at most a day; anything else is dropped."""
    if isinstance(value, str) and value.isdecimal() and len(value) <= len(str(MAX_RETRY_AFTER_SECONDS)):
        value = int(value)
    return value if type(value) is int and 0 <= value <= MAX_RETRY_AFTER_SECONDS else None


def limit_source(code: str | None) -> str | None:
    if code in REFUSAL_CODES:
        return "lumen"
    return "provider" if code == PROVIDER_RATE_LIMITED else None


def refusal_headers(code: str | None, retry_after: int | None = None) -> dict[str, str]:
    """Only a provider wait time is ever sent as ``Retry-After``: a credit limit has a reset, not a retry time."""
    source = limit_source(code)
    headers = {LIMIT_SOURCE_HEADER: source} if source else {}
    if source == "provider" and (seconds := retry_after_seconds(retry_after)) is not None:
        headers["Retry-After"] = str(seconds)
    return headers


def provider_refusal_message(retry_after: int | None) -> str:
    wait = f" Retry after {retry_after} seconds." if retry_after is not None else ""
    return ("The model provider is rate limiting this model (provider_rate_limited)."
            f"{wait} This is not a Lumen usage limit.")
