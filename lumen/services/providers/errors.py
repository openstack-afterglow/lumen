"""Provider-domain exceptions."""


class ChatStorageUnavailable(RuntimeError):
    """chat DB 미구성/장애 — fail-closed(503)."""


class ProviderNotFoundError(LookupError):
    """프로바이더/모델 미존재 — 404."""


class ModelOrderConflictError(RuntimeError):
    """Provider model membership or display order changed before a reorder."""


class ProviderValidationError(ValueError):
    """입력 검증 실패/제약 위반 — 400."""


class UnsupportedProviderTypeError(ProviderValidationError):
    """Unsupported provider adapter — 422 with compatible-API registration guidance."""

    code = "unsupported_provider_type"

    def __init__(self):
        super().__init__(
            "unsupported_provider_type: 추론 provider_type은 openai, anthropic, gemini, perplexity와 "
            "기존 chatgpt device 인증을 지원하며, 관리형 검색 유형도 지원합니다. "
            "타사 추론 API는 openai 또는 anthropic과 custom api_base로 등록하세요."
        )


class ImagePricingNotReady(ProviderValidationError):
    """An active image model needs a priced, executable choice — 409 with the readiness detail."""

    code = "image_pricing_not_ready"

    def __init__(self, readiness: dict):
        self.reason = readiness["reason"]
        self.unsupported_variants = list(readiness["unsupported_variants"])
        super().__init__(f"image_pricing_not_ready: {self.reason}")

    def detail(self) -> dict:
        return {"code": self.code, "reason": self.reason, "unsupported_variants": self.unsupported_variants,
                "message": "활성 이미지 모델에는 실행 가능한 가격 variant가 필요합니다"}


class AmbiguousModelRouteError(RuntimeError):
    """More than one active route exposes the requested public model/provider pair."""


class ProviderConfigurationChangedError(RuntimeError):
    """Active execution route changed before its durable snapshot was committed."""


class ActiveRunConfigurationConflict(RuntimeError):
    """An admin mutation would alter a nonterminal run's executor route."""


class ProviderAuthAttemptConflict(RuntimeError):
    """Another administrator owns the active provider-auth attempt."""


_SUBSCRIPTION_MESSAGES = {
    "subscription_auth_required": "구독 인증이 필요합니다",
    "subscription_upstream_unavailable": "구독 인증 공급자에 연결할 수 없습니다",
    "subscription_rate_limited": "구독 인증 요청이 제한되었습니다",
    "subscription_auth_invalid_response": "구독 인증 공급자의 응답을 확인할 수 없습니다",
    "subscription_output_budget_unsupported": "이 구독 연결은 명시적 출력 토큰 한도를 지원하지 않습니다",
    "subscription_sampling_unsupported": "이 구독 연결은 명시적 sampling 설정을 지원하지 않습니다",
    "subscription_protocol_unsupported": "이 구독 연결은 요청한 프로토콜을 지원하지 않습니다",
    "subscription_native_web_search_unsupported": "이 구독 연결은 native 웹 검색을 지원하지 않습니다",
}


class ProviderSubscriptionError(RuntimeError):
    """Safe subscription failure with a stable client-facing code and status."""

    def __init__(self, code: str, status_code: int, *, fallback_eligible: bool = False):
        if code not in _SUBSCRIPTION_MESSAGES:
            raise ValueError("unknown provider subscription error code")
        self.code = code
        self.status_code = status_code
        self.fallback_eligible = fallback_eligible
        self.retry_after: int | None = None
        self.message = _SUBSCRIPTION_MESSAGES[code]
        super().__init__(self.message)
