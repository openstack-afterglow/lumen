# Afterglow & Third-Party Service Integration Specification

본 문서는 Afterglow BFF(Backend-for-Frontend) 및 제3자 서비스가 Lumen 채팅 엔진과 연동할 때 따라야 하는 연동 규격(Specification)을 정의합니다.

> **0.6.10 candidate integration — unverified, not deployed.** New account/private-runtime/probe/settled-relay behavior is source-defined here. All retained dated CLI/provider/test receipts belong only to their original published or local source/runtime and do not validate this candidate. No checks were run for this documentation integration.

---

## 1. 연동 프로필 개요

Lumen은 목적과 권한 수준에 따라 3가지 연동 프로필을 제공합니다.

| 프로필 | 주요 용도 | 주요 엔드포인트 | 인증 및 Scope |
| --- | --- | --- | --- |
| **OpenAI Compatible** | provider model ID로 stateless Chat Completions 또는 Responses 중계(개인·서비스 키의 `model="lumen"`은 403 `model_not_allowed_for_key`) | `POST /v1/chat/completions`<br>`POST /v1/responses`<br>`GET /v1/models` | `models:read`<br>`compat:completions:write` (API Key 전용) |
| **Anthropic Native** | Anthropic SDK와 Claude Code direct API-key Messages request/response/SSE, tool continuation, token counting | `POST /v1/messages`<br>`POST /v1/messages/count_tokens` | `models:read`<br>`compat:completions:write` (ordinary API Key 전용) |
| **Legacy Lumen Device API** | Lumen custom one-time device grant 뒤 24시간 project-bound credential로 Anthropic-native 호출 | configured `/v1/claude-gateway` base의 OAuth/device, Messages, models, managed settings | Custom device credential 전용; current Claude Apps Gateway login과 호환되지 않음 |
| **Native Durable** | Afterglow 영속 대화, 서버 관리형 Tool/Skill/Memory, Replay, 승인 및 사용량 추적 | `POST /v1/conversations/{id}/completions`<br>`POST /v1/temp-completions`<br>`GET /v1/runs/{id}/events` | Native least-privilege scope (Keystone Token 전용; 0.6.21 API 키는 모델 API 전용) |

> **선택 기준**: API 키로는 특정 provider model ID를 지정해 stateless completion 중계를 사용합니다. 가상 `model="lumen"`(백엔드 durable worker)은 0.6.21부터 개인·서비스 키에서 거절되고 legacy Claude Gateway 자격 증명만 사용할 수 있습니다. 대화 이력 영속화, 서버 관리형 도구/스킬/메모리, 중단-승인(Human-in-the-loop) 및 복구가 필요한 경우 Keystone 세션으로 Native Durable 프로필을 사용합니다.

### Current private transport/account cutover (0.6.10 candidate, unverified integration)

Public endpoint, caller authentication, model ID/provider selector, scope and durable replay contracts remain Lumen-owned. Runtime LiteLLM has been replaced by `provider_client` (request/stream/error ownership), `provider_metadata` (offline pricing/token estimates), `bifrost_runtime` (authenticated per-process loopback child) and pinned Apache-2.0 Bifrost **converters with Lumen-owned one-send HTTP**, not the stock gateway. Native Responses/Messages/count_tokens preserve native body/SSE fidelity; official OpenAI chat-shaped requests retain the Responses bridge and custom OpenAI bases retain Chat Completions. Same-request retries, shadows, fallback, engine switches and key/account rotation are not permitted; unknown results keep their holds/checkpoints.

Admission selects one endpoint-owned account/credential using explicit/priority/weighted policy and freezes the full secret-free provider/account/credential/generation/auth-mode/model/operation reference. Current enabled state, expiry/cooldown and model/operation policy are checked at every new I/O against that same identity. `allowed_capabilities` are operation tags (`chat,responses,messages,count_tokens,embeddings,search,image,tts,stt,realtime`); `null` is unrestricted and `[]` denies all. Callers do not pick private accounts or submit provider secrets in inference requests. Direct media/search/Codex retain explicit backend labels (`lumen-media-direct:1`, `lumen-search-http:1`, `lumen-codex-http:1`); text converter identity is `bifrost` plus the pinned version. All allocations share the one customer debit transaction; historical missing identity remains unknown.

Afterglow's administrator `ProviderAccountsPanel` calls `/api/v1/chat/admin/providers/{provider_id}/accounts...`; the authenticated BFF preserves caller/project and forwards `/v1/admin/providers/{provider_id}/accounts...`. Native human system-admin authority remains final. CRUD, account usage, endpoint policy, credential token upload/disconnect and credential-specific device start/poll/cancel are documented in [API reference](api-reference.md#provider-account-and-credential-administration) and [native SDK](sdk.md#keystone-administrator-accountcredential-methods). Provider BFF responses and handled failures are no-store; safe metadata never reads back key/token/ciphertext. The nine-locale administrator UI clears transient secrets/device polling on close, provider/auth/project/session changes and destruction, and fences stale asynchronous responses. API-key/environment, subscription OAuth and organization billing-admin credentials remain separate. Consumer subscription protocol support is not provider permission for public multi-user pooling.

The account ID identifies a credential group; the credential ID identifies an individual key within it. Use the credential's `created_at` for registration and its `month_raw_cost` from account `/usage` for cost allocated by Lumen in the current UTC calendar month, not a provider invoice. An omitted credential row means no allocations only after a successful response that includes monthly usage. On older servers without the new fields, show unknown rather than a guessed date or zero cost.

Credential connection testing is an explicit potentially paid `POST .../accounts/{account_id}/credentials/{credential_id}/probe` with strict `{model_id,generation}` from the currently selected registered active text model and credential metadata. It is one exact credential send, bounded to32 output tokens/30 seconds, not automatic testing on key save or inventory refresh. Render only the typed status/reason/mode/timing/model/generation/UTC result; do not display raw upstream text/error/URL. Structured mode requires advertised `structured_output:true`; otherwise use plain ping from the outset, never retry after a format error. Native authority is rechecked before send and disclosure;409 means refresh changed configuration, not rotate or retry another key. Configured/saved is not tested-connected and a previous successful probe is not future health. Native missing accounts/probe support must be shown as unavailable rather than switching to the legacy provider pool.

`GET .../accounts/{account_id}/credentials/{credential_id}/relays?limit=10&before_id=...` is the exact credential's **settled_usage** page, with1–50 items maximum per request and a nullable next ledger cursor. Display actual historical transport `endpoint`/`model`/`operation`/status/timestamp only from matching persisted dispatch receipts; `dispatches:null` means unknown. Do not reconstruct a missing endpoint/model from current provider configuration, infer online health, or call this an all-send journal. Failed, unsettled, probe-only and unknown-held requests can be absent. Endpoint userinfo/query/fragment and secrets are excluded; no-store and selected provider/account/credential/auth/project generation fences still apply. Full response shapes and error boundaries are in the [API reference](api-reference.md#provider-account-and-credential-administration).

“LiteLLM catalog” below means the bundled byte-identical **1.93.0 historical metadata** asset used offline by `provider_metadata`, not installed runtime code or live price discovery. Existing `litellm` price-source labels and MIT license/NOTICE are retained; manual/stored models.dev values keep precedence. Bundled tiktoken assets never download at admission and context estimates are not observed usage/cache hits. Deployment requires a matching native Go binary, stopped-writer backup, reconciled forward migration and coordinated API/worker cutover; follow [operations](operations.md), not the older branch's conflicting migration027/rerun instructions. Historical CLI/provider receipts below qualify only their original source/runtime, never this unverified0.6.10 candidate; [testing](testing.md) owns source-specific acceptance evidence.


---

## 2. Origin 및 Base URL 규칙

Lumen SDK 및 외부 AI SDK 설정 시 `base_url` 규칙을 엄격히 준수해야 합니다.

### 2.1 프로필별 Base URL 규칙

1. **OpenAI 호환 SDK (`openai.OpenAI` 등)**
   - `base_url`은 반드시 `/v1` 접미사를 포함해야 합니다.
   - 예: `https://lumen.example.com/v1` 또는 `http://localhost:8012/v1`
   - SDK 내부에서 `/chat/completions`, `/models` 경로를 결합합니다.

2. **Anthropic 호환 SDK (`anthropic.Anthropic` 등)**
   - `base_url`은 `/v1`이 **없는** Origin 형태여야 합니다.
   - 예: `https://lumen.example.com` 또는 `http://localhost:8012`
   - SDK 내부에서 자체적으로 `/v1/messages` 경로를 결합합니다.

3. **Lumen Native SDK (`lumen_sdk.Client`)**
   - `base_url`은 `/v1`이 **없는** Origin 형태여야 합니다. (Client 내부에서 `/v1/*` 엔드포인트를 호출하므로 `/v1`을 덧붙이지 않음)
   - 예: `https://lumen.example.com` 또는 `http://localhost:8012`


4. **Codex custom model provider**
   - `base_url`은 `/v1` 접미사를 포함한 Responses API root여야 합니다.
   - 예: `https://lumen.example.com/v1`; Codex가 최종적으로 `POST /v1/responses`를 호출합니다.
   - ordinary Lumen API key를 `env_key`로 전달합니다. Anthropic-only Claude Gateway credential/base는 Codex Responses provider로 사용할 수 없습니다.

### 2.2 독립형 Compose 네트워크 및 Manifest

독립형 Docker Compose 환경에서는 `lumen-connection` 컨테이너 서비스를 이용해 매니페스트를 조회할 수 있습니다:

```bash
docker compose run --rm --no-deps -T lumen-connection
```

* **외부 호스트 접근 (`base_url`)**: `http://127.0.0.1:8012/v1` (OpenAI 호환, `/v1` 포함)
* **동일 Compose 네트워크 접근 (`container_base_url`)**: `http://lumen-api:8012/v1` (OpenAI 호환, `/v1` 포함)
* **Native SDK / Anthropic SDK 연동 시**: 수신한 Base URL에서 `/v1`을 제거한 Origin (`http://127.0.0.1:8012` 또는 `http://lumen-api:8012`)을 사용하거나, `GET /v1/compat` 디스커버리 응답의 `endpoints.anthropic.sdk_base_url`를 활용합니다.

---

## 3. 디스커버리 및 호스트 은닉 (Host Gate)

### 3.1 디스커버리 엔드포인트

* `GET /` 및 `GET /v1/`: 인증이 필요 없는 서비스/버전 디스커버리 응답입니다. 각 버전의 `links`에 `rel=self`와 `rel=models`를 제공하며, `rel=models`는 OpenAI 형식 `GET /v1/models`를 가리킵니다. 해당 모델 목록을 조회할 때는 `models:read` scope를 가진 API key가 필요합니다.
* `GET /v1/compat`: 인증이 필요 없는(Public) 외부 API 디스커버리 엔드포인트입니다.
  * OpenAI Chat Completions/Responses, Anthropic Messages/count_tokens, Native API, Claude Gateway base/device metadata와 SDK별 `sdk_base_url`을 제공합니다.
* `GET /openapi.json`: 서버의 런타임 OpenAPI 스펙입니다. 각 엔드포인트별 요구 Scope(`x-required-api-key-scopes`) 및 `ChatRunEvent` 판별 유니온 구조가 기재되어 있습니다.

### 3.2 Host Gate (CHAT_API_HOSTS)

Lumen 서버 설정에 `CHAT_API_HOSTS`가 설정된 경우(예: `CHAT_API_HOSTS=api.lumen.example`), 허용되지 않은 `Host` 헤더로 들어오는 호환 API 요청(`GET /v1/compat`, `GET /v1/models`, `GET /v1/cli/models`, `POST /v1/chat/completions`, `POST /v1/responses`, `POST /v1/messages`, Claude Gateway 등)은 보안 목적으로 **HTTP 404 (Not Found)**를 반환하여 경로 존재 자체를 은닉합니다.

---

## 4. 인증 헤더 및 Scope 규격

### 4.1 인증 헤더 상충 배제 및 엔드포인트별 허용 자격 증명

Lumen 요청 시 다음 3가지 인증 헤더 중 **정확히 1개**만 전달해야 합니다. 유일한 예외로 동일한 API key를 `X-API-Key`와 `Authorization: Bearer`에 같이 담아 보내는 것은 허용됩니다(Claude Code 기본 동작).

1. `Authorization: Bearer <API_KEY_OR_TOKEN>` (`sk-afgl-`로 시작하면 API Key, 그 외는 Keystone Token)
2. `X-API-Key: <API_KEY>`
3. `X-Auth-Token: <KEYSTONE_TOKEN>` (Keystone 전용)

**엔드포인트별 허용 자격 증명 제약**:
* **Compat 호환 엔드포인트 (`/v1/models`, `/v1/cli/models`, `POST /v1/chat/completions`, `POST /v1/responses`, `POST /v1/messages`, `POST /v1/messages/count_tokens`)**:
  - **API Key만 허용**됩니다 (`Authorization: Bearer sk-afgl-...` 또는 `X-API-Key`). Claude Gateway base는 device flow가 발급한 `credential_kind="claude_gateway"` key만 허용합니다.
  - Keystone Token (`X-Auth-Token` 또는 Keystone Bearer) 전달 시 **HTTP 401 Unauthorized**를 반환합니다.
* **Native 엔드포인트 (`/v1/conversations`, `/v1/temp-completions`, `/v1/runs` 등)**:
  - Keystone Token 또는 해당 범위의 Scoped API Key 모두 허용됩니다.

규칙:
* 한 요청에 2개 이상의 인증 헤더를 동시 전달 시 **HTTP 400 Bad Request** (`"여러 인증 credential을 동시에 보낼 수 없습니다"`). 동일한 API key를 `X-API-Key`와 `Authorization: Bearer`에 중복 전달한 경우만 예외이며, 값이 다르면 400입니다.
* 인증 헤더 누락 시 **HTTP 401 Unauthorized**.
* `X-Project-Id` 헤더를 함께 전달할 경우, API Key 소유자의 `project_id`와 일치하지 않으면 **HTTP 403 Forbidden**.

Native와 Keystone-only 인증 dependency는 동기 Keystone 네트워크 검증을 Starlette의
제한된 threadpool에서 기다립니다. 느린 인증 중에도 API event loop가 다른 요청을
처리할 수 있지만, token rescope·target project·admin 검증과 인증 실패 응답은 그대로입니다.
인증 결과 cache나 Keystone 장애 시 허용 경로를 추가하지 않습니다.

Afterglow가 보내는 token role snapshot이나 caller role header는 Lumen service authority가 아닙니다. Lumen은 fresh enabled native user/home-domain과 target project/domain 및 exact current role IDs를 확인하고 service-local oslo.policy의 registered action을 평가합니다. Standalone `lumen_reader/user/editor/admin`은 registered defaults에서 허용하며 service inference edge나 native member/reader co-role을 추가로 요구하지 않습니다. Bare member/reader/manager는 기본 service entitlement가 아닙니다. System identity는 별도로 current raw direct/group system assignments와 검증된 native DAG에서 global admin 도달 여부를 판정하며, effective/admin-role prefilter에 완전성을 맡기지 않습니다. Partial/truncated/malformed authority collection은503으로 닫힙니다. UI는 `/v1/policy/capabilities`의 allowed action을 사용하고 role grade/leaf를 로컬에서 재구성하지 않습니다.

Project/domain `admin|manager` 및 `lumen_admin`은 system identity로 승격되지 않습니다. `/v1/admin/*`는 verified human system authority와 `system:admin` policy가 모두 필요합니다. Verified system admin의 `X-Target-Project-Id`는 logical target만 선택하며 원래 caller의 `connection_project_id`를 바꾸지 않습니다. Home project 없는 system/unscoped human은 explicit target을 보내되 빈 original connection project를 target으로 채우지 않습니다. API key는 system-admin owner라도 `is_system_admin=false`인 project-bound credential이며 stored scope와 current policy action의 교집합만 허용합니다. Foreign `X-Project-Id`/`X-Target-Project-Id`는403입니다. Restricted original token의 issued-ID ceiling은 queued run과 새 provider/tool I/O에도 보존되며 owner의 더 넓은 grade/system identity를 빌리지 않습니다. Current authority loss는 다음 요청과 새 I/O를 차단하고 lookup 장애는503입니다. Directory/service password를 tenant execution credential로 rescope하거나 자동 member grant/Trust/ambient cloud로 fallback하지 않습니다. Source-specific evidence는 [테스트 문서](testing.md)를 따르며 과거 receipt는 이 candidate 수용이 아닙니다.

### 4.2 Scope Matrix

API Key 요청 시 필요한 최소 Scope 정의:

| Scope | 사용 목적 |
| --- | --- |
| `models:read` | 모델 목록 조회 (`GET /v1/models`, `GET /v1/cli/models`, `GET /v1/chat/models`, `GET /v1/capabilities`) |
| `compat:completions:write` | Stateless 호환 completion (`POST /v1/chat/completions`, `/v1/responses`, `/v1/messages`, `/v1/messages/count_tokens`) |
| `native:conversations:read` | Native 대화 목록/상세/경로 조회 |
| `native:conversations:write` | Native 대화 생성/수정/삭제 |
| `native:runs:read` | Native run 및 이벤트 스트림 조회 (`GET /v1/runs/{id}`, `GET /v1/runs/{id}/events`) |
| `native:runs:write` | Native run 생성, 승인, 인터랙션, 취소 (`POST /v1/temp-completions`, `POST /v1/runs/...`) |
| `native:memory:read`, `native:memory:write` | 대화 메모리 읽기 및 업데이트 (`features.memory=true` 시 필수) |
| `native:tools:execute` | 서버 관리형 도구 실행 (`tool_policy.mode != "none"` 시 필수) |
| `native:extensions:read`, `native:extensions:write` | 스킬, MCP 서버, 커스텀 도구 사용 |
| `native:agents:use` | API-key native `chat` run의 소유/승인된 `agent_id` 사용 (agent 정의 관리 권한은 아님) |
| `usage:read` | 사용량 기록 및 API key 사용 현황 조회 (`GET /v1/usage/*`) |
| `native:batches:read`, `native:batches:write` | Native mixed Batch 조회 / 생성·취소 (`/v1/chat/batches*`). 생성 시 각 항목 operation scope도 필요 |
| `compat:files:read`, `compat:files:write` | OpenAI 호환 Files 조회·다운로드 / 업로드·삭제 (`/v1/files*`, purpose `batch`) |
| `compat:batches:read`, `compat:batches:write` | OpenAI 호환 Batch 조회 / 생성·취소 (`/v1/batches*`). 생성 시 endpoint scope(`compat:completions:write` 또는 `compat:images:write`)도 필요 |

> **Native Default Features 주의사항**:
> Native Completion 요청(`CompletionRequest`, `TempCompletionRequest`)의 기본 옵션(`features`)은 `memory=true`, `tool_policy.mode="agent_default"`를 포함합니다. `native:memory:*` 및 `native:tools:execute` scope가 없는 최소 권한 API Key를 사용하는 경우, 요청 body에 `features: {"memory": false, "tool_policy": {"mode": "none"}}`를 명시적으로 전달해야 HTTP 403 거절을 방지할 수 있습니다.

> **Batch 주의사항**: Batch/Files는 서버 `batch_enabled`가 켜진 배포에서만 열리며 꺼져 있으면 503 `batch_unavailable`입니다. 위 6개 scope는 기본 발급 scope가 아니므로 명시적으로 부여해야 합니다. 지원 범위·한도·오류 형식은 `GET /v1/compat`의 `batches` 필드와 [API 참조](api-reference.md#batch-api)를 따릅니다.

### 4.3 API Key 프로비저닝 (Credential Provisioning)

프로덕션 환경의 API Key 생성 및 프로비저닝 규칙은 다음과 같습니다.

1. **발급 엔드포인트 및 인증 규칙**:
   - `POST /v1/api-keys` (HTTP 201 Created) 엔드포인트를 사용합니다.
   - 반드시 **정확히 1개의 Keystone Token 자격 증명**(`X-Auth-Token` 또는 Keystone Bearer 토큰)으로 호출해야 합니다 (Keystone-only). API Key 자격 증명(Bearer `sk-afgl-...` 또는 `X-API-Key`)으로 관리 route 호출 시 **HTTP 401 Unauthorized**를 반환합니다.
2. **요청 Body 구조**:
   - Body: `{"name": "...", "scopes": [...], "monthly_credit_limit": "100.00000000"}`
   - `scopes` 파라미터를 생략할 경우 기본 스코프는 `["models:read", "compat:completions:write"]`로 지정됩니다 (Stateless completion 호환 전용).
3. **Native Scope 명시적 요구**:
   - Afterglow Native 연동(대화 및 Native run 실행, 이벤트 수신, 승인 처리 등)을 위한 API Key는 발급 요청 시 `scopes` 배열에 필요한 Native Scope(`native:runs:write`, `native:runs:read`, `native:conversations:read`, `native:conversations:write`, `native:memory:read`, `native:memory:write`, `native:tools:execute`, `native:extensions:read`, `usage:read` 등)을 **명시적으로 요구(request)**해야 합니다.
4. **평문 Key의 1회성 노출**:
   - 발급 성공 응답(201 Created) 객체의 `key` 필드에서만 1회성 평문(`sk-afgl-...`)이 반환됩니다. DB에는 SHA-256 해시만 저장되므로, 이후 `GET /v1/api-keys` 목록 조회나 어떠한 HTTP 엔드포인트에서도 평문 `key`는 절대로 다시 반환되지 않습니다.
5. **독립형 Standalone Compose 로컬 키 획득**:
   - 독립형 Compose 환경의 시드 키는 모드 `0600` 매니페스트 파일에 저장되며, 오직 `docker compose run --rm --no-deps -T lumen-connection` CLI 명령어로만 확인할 수 있습니다. 생성된 로컬 키를 반환하거나 조회하는 HTTP 엔드포인트는 존재하지 않습니다.

### 4.4 Claude Code direct Anthropic API

Claude Code는 discovery의 Anthropic SDK base와 ordinary Lumen API key를 사용합니다. 현재 CLI가 `/v1/messages`를 결합하므로 base에 `/v1`을 직접 추가하지 않습니다. 발급 목록의 마스킹된 key prefix는 인증에 사용할 수 없으므로 발급 직후 저장한 전체 key를 사용하거나 새로 발급합니다. 모델 선택창에서 **활성 Anthropic Messages 호환 모델**의 공개 API ID를 선택하고 아래 placeholder를 바꿉니다.

먼저 이 한 줄만 셸에서 실행합니다. 표시되지 않는 프롬프트에 전체 키를 입력한 뒤 Enter를 누릅니다. 아래 명령까지 한 번에 붙여 넣으면 다음 명령이 키 값으로 들어갈 수 있습니다.

```bash
printf 'Lumen API key: '; read -rs LUMEN_API_KEY; printf '\n'; export LUMEN_API_KEY
```

그다음 placeholder를 실제 활성 모델 ID로 바꾸고 같은 셸에서 실행합니다.

```bash
export LUMEN_MODEL="replace-with-active-Anthropic-model-ID"
export ANTHROPIC_BASE_URL="https://lumen.example"
export ANTHROPIC_AUTH_TOKEN="$LUMEN_API_KEY"
export ANTHROPIC_MODEL="$LUMEN_MODEL"
export ANTHROPIC_DEFAULT_SONNET_MODEL="$LUMEN_MODEL"
export ANTHROPIC_DEFAULT_OPUS_MODEL="$LUMEN_MODEL"
export ANTHROPIC_DEFAULT_HAIKU_MODEL="$LUMEN_MODEL"
# 동일 public model ID가 여러 provider에 있을 때만:
# export ANTHROPIC_CUSTOM_HEADERS="X-Lumen-Provider: provider-id"
claude
```

Header 대신 `GET /v1/cli/models`에서 `protocols`에 `messages`가 있는 행의 `lumen/<provider_id>/<model_id>` token을 각 `ANTHROPIC_DEFAULT_*_MODEL` 값으로 쓰면 같은 공개 ID라도 role마다 다른 provider/model로 정확히 실행됩니다. 이 token에도 `X-Lumen-Provider`를 보내면 선택자가 일치해야 하며, 다르면 다른 route로 대체하지 않고 404입니다.

Claude Code 2.1.278의 direct stream과 local `Bash` tool→native `tool_result` continuation을 격리된 실제 CLI process에서 확인했습니다. Lumen은 현재 client의 명시적 `context_management`와 `output_config`, native tool/thinking block, bounded `anthropic-*` protocol-header namespace를 보존합니다. Caller `Authorization`과 `x-api-key`는 provider credential로 전달하지 않습니다.

Auto mode의 Claude Code는 server-side classifier review용 top-level `safeguards`와 `dangerous-tool-use-*` beta를 보냅니다. Lumen의 public Messages schema는 이 확장 계약을 지원하지 않아 `400 invalid_request_error`(`safeguards: Extra inputs are not permitted`)로 거부합니다. Claude Code는 같은 세션에서 두 값을 빼고 새 요청을 보낸 뒤 자체 classifier를 일반 Messages 호출로 실행합니다. 이는 Lumen의 same-request provider 재시도가 아닙니다. 2026-10-07 과거 LiteLLM transport에서 실제 Claude Code2.1.287/2.1.292의400→새 요청→classifier→Bash→최종 응답을 synthetic upstream으로 확인했습니다. Classifier model은 각각 session model/claude-sonnet-5였으므로 해당 model도 활성이어야 합니다. 새 converter의 CLI acceptance와는 별개입니다.

Configured `/v1/claude-gateway` device routes는 Lumen custom protocol입니다. Current Claude Apps Gateway login은 administrator-managed `forceLoginGatewayUrl`, official `/protocol`, OIDC device authorization, refresh session을 요구하므로 이 custom route를 Claude Code `/login` 대체로 광고하지 않습니다. 기존 grant는 10분, custom credential은 24시간이고 one-time consume·fixed scopes·Redis/MariaDB fail-closed 보안 계약은 그대로 유지됩니다.

### 4.5 Codex CLI direct Responses provider

Codex CLI의 custom provider는 Responses wire만 지원합니다. 사용자 `~/.codex/config.toml`에 아래 **provider block만** 추가하고 기존 기본 `model_provider`/`model`은 보존합니다. 프로젝트 `.codex/config.toml`로는 provider redirect/auth 설정을 대체하지 않습니다.

```toml
[model_providers.lumen]
name = "Lumen Responses"
base_url = "https://lumen.example/v1"
env_key = "LUMEN_API_KEY"
wire_api = "responses"
requires_openai_auth = false
supports_websockets = false
```

`replace-with-active-Responses-model-ID`에는 활성 모델의 공개 `GET /v1/models` ID를 사용합니다. 같은 ID가 여러 provider에 있어 409가 날 수 있으면 provider를 추정하지 말고 해당 provider block에 비밀이 아닌 고정 selector를 추가합니다. 또는 `GET /v1/cli/models`가 `protocols`에 `responses`를 포함해 반환한 `lumen/<provider_id>/<model_id>` route token을 model로 쓰면 header 없이 그 provider/model 하나로만 실행됩니다.

Custom OpenAI-compatible base는 native Responses endpoint 존재를 보장하지 않아 CLI catalog가 `messages`만 광고합니다. 따라서 자동 Codex role 후보에는 나오지 않지만 Claude role에는 사용할 수 있습니다. 이미 native Responses가 가능한 custom base로 보내던 명시 `/v1/responses` 호출은 기존 transport 그대로 유지하며 catalog 수정 때문에 Chat Completions로 바꾸거나 재시도하지 않습니다. Catalog는 upstream readiness probe가 아니며 real role session smoke는 별도로 필요합니다.

```toml
http_headers = { "X-Lumen-Provider" = "replace-with-provider-id" }
```

`LUMEN_API_KEY`에는 `models:read`와 `compat:completions:write` scope가 필요합니다. 실제 key를 TOML에 넣지 않습니다. 먼저 아래 한 줄만 실행하고 보이지 않는 프롬프트에 발급 시 확인한 전체 key를 입력해 Enter를 누릅니다. 다음 명령과 한 번에 붙여 넣으면 다음 명령이 key로 입력될 수 있습니다.

```bash
printf 'Lumen API key: '; read -rs LUMEN_API_KEY; printf '\n'; export LUMEN_API_KEY
```

그다음 현재 활성 Responses 호환 공개 모델 ID로 placeholder를 바꿔 같은 셸에서 실행합니다. CLI override는 이번 실행에만 적용되어 앱과 다른 CLI 기본값을 보존합니다.

```bash
codex --strict-config -c model_provider=lumen -m "replace-with-active-Responses-model-ID"
codex exec --strict-config -c model_provider=lumen -m "replace-with-active-Responses-model-ID" 'Inspect this repository and report one concrete finding'
```

`env_key`는 **현재 Codex 프로세스 환경**에서 읽으므로 key가 없는 셸은 `Missing environment variable: LUMEN_API_KEY`로 실패합니다. `GET /v1/models`의 목록과 실제 provider 호출 권한은 별도로 확인합니다.

Standalone Compose의 로컬 key를 셸에서만 꺼내 쓰는 예시(출력·TOML·Git에 key를 남기지 않음):

```bash
docker compose up -d --wait lumen-api lumen-worker
export LUMEN_API_KEY="$(docker compose run --rm --no-deps -T lumen-connection | python3 -c 'import json,sys; print(json.load(sys.stdin)["api_key"])')"
codex exec --strict-config -c model_provider=lumen \
  -c 'model_providers.lumen.base_url="http://127.0.0.1:8012/v1"' \
  -m gpt-4.1-mini 'Use exec_command to print CODEX_TOOL_OK, then report the result'
```

`gpt-4.1-mini`는 로컬 기본 text route의 예시이며 `model_reasoning_effort` 설정이 있어도 reasoning 모델이 아닙니다. 고유 host port를 쓰면 `base_url`도 같은 port로 바꿉니다. 원격 Lumen의 key는 별도로 발급받아야 하며 로컬 seed key는 그 배포에 사용할 수 없습니다.

`gpt-6-luna`를 사용하는 로컬 격리 테스트에서는 기존 8012 포트의 다른 Lumen을 건드리지 않고 다음처럼 별도 Compose project/port를 사용합니다. `.env`의 `OPENAI_API_KEY`가 실제 해당 모델에 접근할 수 있어야 합니다.

```bash
LUMEN_API_PORT=18012 LUMEN_LOCAL_MODEL=gpt-6-luna \
  LUMEN_LOCAL_INPUT_PRICE_PER_MILLION=0.1 LUMEN_LOCAL_OUTPUT_PRICE_PER_MILLION=0.5 \
  docker compose -p lumen-provider-smoke-20260928 up -d --build --wait lumen-api lumen-worker
export LUMEN_API_KEY="$(docker compose -p lumen-provider-smoke-20260928 run --rm --no-deps -T lumen-connection | python3 -c 'import json,sys; print(json.load(sys.stdin)["api_key"])')"
codex exec --strict-config -c model_provider=lumen \
  -c 'model_providers.lumen.base_url="http://127.0.0.1:18012/v1"' \
  -m gpt-6-luna 'Use exec_command to print LUNA_TOOL_OK, then report the result'
```

위 USD/million 단가는 이 격리 테스트에서 exact LiteLLM catalog를 참고해 입력한 **로컬 smoke 값**으로, 공급자 청구서나 운영 가격 검증이 아닙니다. 이미 등록된 모델의 가격은 seed가 덮어쓰지 않으므로 운영 DB에 이 명령을 적용하지 않습니다. 셸 환경에 key를 노출하는 범위는 해당 셸 세션으로 제한하고, 원격 Lumen에는 해당 배포가 발급한 별도 key를 사용합니다.

원격 `lumen.dmslab.re.kr`에서는 **해당 배포가 발급한** `LUMEN_API_KEY`를 Codex 프로세스에 export하고 사용자 provider block의 `base_url = "https://lumen.dmslab.re.kr/v1"`을 사용합니다. 이 macOS 환경의 Codex CLI 0.159.0은 기본 인증서 설정으로 해당 호스트에 TCP 연결한 뒤 TLS 단계에서 `Connection failed: error sending request`를 반환했습니다. 같은 요청에 Codex 전용 CA 번들 경로를 지정하면 성공합니다(이 환경에서 확인한 PEM 경로; 다른 호스트에서는 실제 신뢰 번들 경로를 사용):

```bash
CODEX_CA_CERTIFICATE=/private/etc/ssl/cert.pem \
  codex exec --strict-config --ephemeral --sandbox read-only \
    -c model_provider=lumen -m gpt-6-luna \
    'Use exec_command to run printf REMOTE_LUNA_TOOL_OK in the shell; after receiving its output, reply exactly REMOTE_LUNA_CODEX_OK.'
```

이 설정은 Codex 호출에만 적용하며 기본 provider/model을 변경하지 않습니다. 사용자 기본값이 `codex-lb`/`gpt-6-sol`이면 `-c model_provider=lumen -m gpt-6-luna` 둘 다 필요합니다. `CODEX_CA_CERTIFICATE`는 Codex 공식 환경 변수이며 `SSL_CERT_FILE`보다 우선합니다. API key 값이나 사설 인증서를 repository/TOML에 기록하지 않습니다.

매번 인증서·provider·model 옵션을 입력하지 않고 **일반 터미널에서 `codex`/`codex exec`를 그대로 사용**하려면 이 macOS 사용자 환경에서 다음처럼 CLI 전용 프로필을 한 번 설정합니다. 기존 `~/.codex/config.toml`의 `codex-lb` 기본값은 Codex 데스크톱 앱용으로 그대로 둡니다. 위 `[model_providers.lumen]` block과 해당 배포의 셸 `LUMEN_API_KEY` export가 먼저 있어야 합니다.

```toml
# ~/.codex/lumen.config.toml
model_provider = "lumen"
model = "gpt-6-luna"
```

```zsh
# ~/.zshrc (이미 export한 LUMEN_API_KEY 값은 여기서 반복하거나 기록하지 않음)
export CODEX_CA_CERTIFICATE="/private/etc/ssl/cert.pem"
codex() {
  command codex --profile lumen "$@"
}
```

새 대화형 zsh를 연 뒤 `codex` 또는 `codex exec '질문'`만 실행합니다. `CODEX_CA_CERTIFICATE`는 Codex가 신뢰할 PEM 번들을 읽도록 하는 공식 환경 변수이며, 서버 인증서 검증을 끄지 않습니다. 서버는 전체 인증서 체인을 제공하고 macOS/openssl 인증은 통과했지만 이 설치본의 Codex 기본 trust 경로는 실패했습니다. 이 경로와 셸 함수는 **이 Mac의 대화형 zsh CLI 전용**입니다. 다른 사용자는 본인 장치의 PEM 경로·셸에 맞춰 별도로 설정해야 하며, 데스크톱 앱·다른 셸·비대화형 자식 프로세스는 `.zshrc` 함수 설정을 자동으로 사용하지 않습니다. Codex의 [프로필 설정](https://learn.chatgpt.com/docs/config-file/config-advanced#profiles)과 [CA 환경 변수](https://learn.chatgpt.com/docs/config-file/environment-variables) 계약을 따릅니다.

`wire_api = "chat"`이나 `/v1/chat/completions` URL은 Codex direct provider에서 사용할 수 없습니다. Lumen의 `/v1/responses`가 text, function-call item, JSON Schema tool, `function_call_output`을 포함한 다음 full-input 요청을 native Responses 형태로 전달합니다. Codex HTTP transport는 후속 턴마다 전체 input을 다시 보내므로 Lumen은 `previous_response_id`를 구현하지 않고 stateless 상태를 유지할 수 있습니다. 실제 provider/model도 function calling과 충분한 context window를 지원해야 하며 Lumen은 Codex 도구를 대신 실행하지 않습니다.

Codex의 `prompt_cache_key`는 provider transport로 전달합니다. 로컬 installation/session/turn 식별자가 포함된 `client_metadata`는 Lumen이 호환 입력으로 소비하되 외부 model provider에는 전달하지 않습니다. 알 수 없는 다른 request field는 계속 422로 거부합니다. 모델 catalog가 없을 때 Codex의 metadata fallback 경고는 비치명적이지만, 운영 설정에는 provider가 공개한 정확한 `model_context_window` 또는 검증된 `model_catalog_json`만 사용합니다.

Codex unknown-model metadata fallback은 reasoning 지원 여부를 증명하지 않습니다. Responses는 관리자의 명시적 reasoning=false override 또는 bundled historical catalog의 **정확한 모델 ID**에서 미지원이 확인될 때만 reasoning과 reasoning.* include를 제외합니다. Unknown은 요청을 보존하고 provider400은 상세를 제거한400으로 반환하며502로 위장하지 않습니다.

2026-09-20에 설치된 `codex-cli 0.154.0`을 격리된 `CODEX_HOME`, `--strict-config`, bearer API key로 실제 containerized Lumen에 연결했습니다. Text turn이 성공했고 `exec_command` function call이 로컬에서 `CODEX_TOOL_OK`를 출력한 뒤, Codex가 `function_call_output`을 포함한 두 번째 full-input 요청을 보내 `CODEX_TOOL_CONTINUATION_OK`로 완료했습니다. 이 증거는 Lumen API와 synthetic provider의 wire/tool loop를 검증하며 live external model 품질이나 Keystone 배포를 증명하지 않습니다.

2026-09-29에는 사용자 Codex 설정의 `lumen` provider를 CLI에서 명시적으로 선택하고, 로컬 Compose scoped key 및 OpenAI `gpt-4.1-mini` route를 사용해 설치된 `codex-cli 0.159.0`을 실행했습니다. 실제 upstream을 통한 `/v1/responses` 200 두 번, 로컬 `exec_command`의 `CODEX_TOOL_OK` (exit 0), 후속 응답 `CODEX_TOOL_CONTINUATION_OK`를 확인했습니다. 이 로컬 검증은 원격 배포의 동작을 증명하지 않습니다.

같은 날 별도 Compose `127.0.0.1:18012`에서 `gpt-6-luna`를 active OpenAI text route로 등록하고 설치된 Codex CLI 0.159.0을 실제 OpenAI 계정에 연결했습니다. `/v1/models`에서 해당 공개 ID와 `openai` provider가 확인됐고, `/v1/responses` 3건이 모두 200이었습니다. `exec_command`의 `LUNA_TOOL_OK` (exit 0) 뒤 최종 응답 `LUNA_CODEX_CONTINUATION_OK`를 확인했으며 API-key 격리 usage ledger에도 `gpt-6-luna` 3건이 기록됐습니다. 로컬 smoke 단가는 vendor invoice 검증이 아닙니다.

별도 원격 검증에서 `https://lumen.dmslab.re.kr/v1/health`와 `/v1/ready`는 정상, 인증된 `/v1/models`와 `/v1/chat/models`는 `gpt-6-luna` 및 `gpt-6-sol` active OpenAI route와 provider key 구성을 반환했습니다. 인증된 `gpt-6-luna` 직접 Responses non-stream/SSE는 완료됐습니다. 위 CA 번들을 적용한 **실제 사용자 Codex 설정**의 원격 `gpt-6-luna` 턴은 `exec_command`의 `REMOTE_LUNA_TOOL_OK` (exit 0) 및 `REMOTE_LUNA_CODEX_OK`로 완료됐습니다. `-c model_provider=lumen`만 지정해 사용자 기본 모델 `gpt-6-sol`로 실행한 별도 Codex text 턴도 `REMOTE_SOL_OK.`로 완료됐습니다(`sol`의 tool continuation은 미검증). CA 번들 없이 Codex 요청은 연결 오류였으므로 이 환경에서는 override가 필요합니다. 원격 key에 `usage:read` scope가 없어 원격 원장/청구는 확인하지 않았습니다.

추가로 위 사용자 CLI 프로필/셸 설정을 적용한 뒤 별도 `-c model_provider`, `-m`, 일회성 CA 환경 변수 없이 대화형 zsh에서 `codex exec`를 실행했습니다. 원격 `POST /v1/responses` HTTP 200, `exec_command`의 `ORDINARY_LUMEN_TOOL_OK` (exit 0), 최종 `ORDINARY_LUMEN_CODEX_OK`, CLI 종료 코드 0을 관찰했습니다. 같은 셸의 `codex` TUI에서도 `GPT-6-Luna default`가 표시되고 텍스트 응답이 완료됐습니다. TUI에는 사용자 전체 설정의 `SessionStart` hook JSON 경고가 별도로 표시됐지만 모델 응답은 완료됐습니다. 이 CLI 증거를 Codex 데스크톱 앱, 다른 사용자 장치, Sol 도구 호출 또는 원격 사용량 원장의 검증으로 확장하지 않습니다.

---

## 5. 모델 디스커버리 및 Provider Credential 상태

* `GET /v1/models` (OpenAI 호환 포맷): 표준 필드(`id`, `object`, `created`, `owned_by`)에 더해 같은 공개 ID를 제공하는 활성 `api_provider` 선택자의 `providers` 배열을 반환합니다. `id`는 SDK가 보내는 공개 `model` 값이며 내부 transport route나 account/credential ID가 아닙니다.
* `GET /v1/cli/models` (coding CLI catalog, `Cache-Control: no-store`): 활성 provider의 활성 text 모델을 provider/model 순서대로 `{"models":[...]}`로 반환합니다. 각 행의 `id`는 `lumen/<provider_id>/<model_id>` exact route token이고 `api_model_name`, `display_name`, `provider`, `provider_name`, `provider_type`, `protocols`, `usable`, `disabled_reason`, effective `capabilities` 일부, nullable `input_price_per_million`/`output_price_per_million` 문자열을 포함합니다. 같은 공개 ID도 provider마다 다른 token이며, compat endpoint는 token을 그 provider/model로만 해석하고 비활성·선택자 충돌이면 404입니다. 저장소 장애는 빈 목록이 아닌 503입니다. 필드·사유 정의는 [API 참조](api-reference.md#coding-cli-catalog와-exact-route-id)를 따릅니다.
  * CLI catalog는 published configuration/metadata projection이지 live upstream probe나 account eligibility 판정이 아닙니다. `usable=true`도 current admission/send-time credential fence를 우회하지 않습니다. Custom OpenAI base는 `messages`만, 공식 direct OpenAI base는 `messages,responses`, Claude subscription은 `messages`만 광고하고 ChatGPT device subscription은 둘 다 광고하지 않습니다. 가격/capability와 disabled-reason 순서는 공개 API 계약을 유지하며, native accounts/probe/relays 부재를 legacy-pool fallback으로 해석하지 않습니다.
* `GET /v1/chat/models` (Native 상세 포맷): 각 모델의 공개 `api_model_name`, `api_provider`, 표시 `provider`, 실제 연결 `provider_type`, stable `provider_id`와 운영용 내부 `model_name`을 분리합니다. Provider `provider_sort_order`·provider ID·model `sort_order`·model ID 순으로 반환하고 `provider_api_key_configured` 및 `reasoning_none_supported`를 포함합니다. `reasoning_none_supported=false`인 모델에 `reasoning_effort="none"`을 보내면 422이므로 UI는 이 값이 true일 때만 "없음"을 노출합니다.
  * `true`: 해당 모델의 provider API Key가 Lumen 서버에 정상 설정(DB 또는 환경 변수 `api_key_env`)되어 있음.
  * `false`: 명시적인 provider API Key가 등록되지 않음 (`false`인 모델 호출 시 completion 시점에 502/400 오류 발생 가능).
* Keystone 전용 관리자 엔드포인트 `GET /v1/admin/providers`는 `has_api_key`, `api_key_source`(`database`/`environment`/`null`), `api_key_env`, `has_billing_admin_key` 정보를 제공하며 시크릿 값 자체는 반환하지 않습니다. `POST /v1/admin/providers`와 `PATCH /v1/admin/providers/{provider_id}`의 선택적 `billing_admin_key`는 direct OpenAI/Anthropic 조직 report용 별도 administrator credential입니다. Subscription auth, Gemini, Perplexity, custom base에는 설정할 수 없습니다.
* 환경 키 bootstrap: Lumen migration 후 `OPENAI_API_KEY` 또는 `GEMINI_API_KEY`를 가진 일회용 bootstrap/API/worker에 동일 변수를 제공하면 `openai`/`gemini` direct provider가 자동 등록됩니다. DB에는 key 값이 아니라 `api_key_env`만 남고, 관리자 DB credential·기존 route/pricing은 덮어쓰지 않습니다. Afterglow 대시보드에 추론용 키를 다시 입력할 필요는 없습니다. 단, 키만으로 media model/pricing을 추정하지 않으므로 모델은 Admin 또는 명시적 `LUMEN_BOOTSTRAP_MODELS_JSON`에 지원 ID·가격을 등록해야 합니다. 로컬 개발과 Kolla 비밀 공급은 [로컬 가이드](local-console.md#provider-credential-configuration)와 [운영 절차](operations.md#media-모델-운영과-realtime-장애-대응)를 따릅니다.

* Keystone 전용 `GET /v1/admin/providers/billing`은 모든 configured provider를 한 번에 반환합니다. 각 항목은 Lumen immutable usage ledger의 일·주·월·누적 request/token/raw USD cost를 포함합니다. OpenRouter/DeepSeek는 inference key로 live credit 한도·잔액을 조회합니다. Direct OpenAI/Anthropic은 별도 AES-GCM/HKDF domain에 저장한 administrator key로 공식 organization report를 조회해 현재 UTC 일·주·월 cost/usage를 반환합니다. Gemini는 console-only, Perplexity Enterprise Computer Analytics는 Sonar/API Platform billing과 제품 범위가 달라 해당 analytics API를 호출하지 않습니다. Subscription credential과 custom base에는 오인 가능한 vendor console URL을 반환하지 않습니다. Provider/report별 upstream 실패는 안전한 상태로 격리되어 다른 provider 항목이나 관리자 CRUD를 막지 않습니다.

* Cutover는 Lumen migration `011_provider_billing_admin_key.sql`과 호환 Lumen API를 Afterglow UI보다 먼저 배포합니다. 구 Lumen에서 bulk GET이 동적 provider PATCH route의 `provider_id="billing"`과 충돌해 반환하는 HTTP 405는 credential 오류가 아니라 mixed-version 신호입니다.

Afterglow 관리자 모델 onboarding은 `GET /v1/admin/providers/{id}/available-models`의 read-only live 후보를 사용합니다. Anthropic/Gemini pagination을 모두 완료한 결과만 표시하고, 실패·한도 초과에서는 부분 후보나 static fallback을 등록 대상으로 삼지 않습니다. `source`, `live_status`, `complete`, `fetched_at`, safe error는 [API 참조](api-reference.md#관리자-provider-모델-후보-조회)의 typed 계약입니다. 정상 empty와 미지원 설정의 정적 참고는 별개입니다.

UI는 provider·exact ID·표시명·가격을 검토한 뒤 기존 `POST /v1/admin/models`로 등록·활성화하거나 비활성 저장합니다. 조회 metadata는 가격/고급 capability/실제 추론 성공의 증거가 아니며 수동 가격 또는 명시 models.dev mapping과 capability override를 별도로 적용합니다. Browser generation/provider/token/project fence가 오래된 조회와 bulk 등록의 provider 혼합을 막습니다. 등록/변경 후 열린 모델 선택기는 invalidation, focus/visible 복귀 또는 명시 새로고침으로 목록을 다시 읽되 유효한 선택은 보존합니다. API/worker의 route는 DB를 request-time에 읽으므로 새 ID 등록에 프로세스 재시작이나 정적 registry 수정이 필요하지 않습니다.

호출별 token 수는 provider 응답의 `usage`를 우선하며 확정 USD 비용은 일반 inference API가 반환하지 않습니다. Lumen은 모델의 수동 단가를 우선 적용하고, direct provider의 exact LiteLLM bundled cache 단가가 있으면 미설정 cache 범주에만 적용합니다. 동일 model ID의 custom `api_base`에는 catalog 가격을 상속하지 않으므로 운영자가 입력·출력과 필요한 cache-read 가격을 명시해야 합니다. Text 모델의 미설정 5분 write는 effective input, 1시간 write는 effective 5분 단가를 상속하며 명시적 0과 direct Anthropic의 별도 1시간 가격을 보존합니다. Cache-read fallback과 media write cascade는 없고 기존 frozen snapshot의 누락 가격을 소급하여 채우지 않습니다. `/v1/usage/records`의 `uncached_input_tokens`·`cache_read_input_tokens`·`cache_creation_5m_input_tokens`·`cache_creation_1h_input_tokens`와 `credited_cost`를 함께 표시할 수 있습니다. 관리자 `/v1/admin/stats/users/{user_id}`의 각 record는 `cache_costs_usd`와 `cache_price_sources`도 제공합니다. `/v1/chat/completions`의 `usage.prompt_tokens_details.cached_tokens`는 보고된 hit 수입니다. OpenAI/Gemini의 자동 캐싱 및 Anthropic direct chat의 stable-system breakpoint는 모두 실제 cache counter가 있는 응답에서만 hit로 판단하며, provider organization report와 Lumen per-request 원가는 범위·시차·tier가 다를 수 있습니다. 상세 운영 계약은 [API 참조](api-reference.md#모델-단가와-prompt-cache-단가)입니다.

관리자 cache 편집에는 nullable raw `cache_*_price_per_million`, 목록 단가에는 별도 `effective_cache_*_price_per_million`과 `effective_cache_price_sources`를 사용합니다. 저장된 null은 자동 fallback이 있어도 null을 유지하며 effective null을 무료로 표시하지 않습니다.

Direct Gemini/Anthropic에서 exact LiteLLM catalog의 cache 단가에 `above_200k_tokens` tier가 있으면 호출별 provider-reported prompt 총량이 200,000을 초과할 때만 그 tier가 적용됩니다. Run·요약·advisor 가격은 admission에 고정되고, 관리자가 수동 설정한 cache 단가는 두 문맥 tier 모두에서 우선합니다. Advisor 사용량은 호출별로 판단합니다. `model="lumen"`의 OpenAI 호환 `cached_tokens`는 해당 executor 호출의 cache-read만 포함하고 별도 advisor 사용량은 포함하지 않습니다. Frozen title job은 누락 가격을 public catalog로 채우지 않습니다.

### 5.1 공개 모델 ID와 실행 route

호환 API 클라이언트는 `api_model_name`만 `model`로 보내고 필요할 때 관리자 설정 `api_provider`를 `provider`로 보냅니다. 다른 provider와 겹치지 않는 고유 모델(예: Perplexity 단독의 `sonar`, `kimi-k3`, `deepseek-v4-flash-0731`)은 `provider`를 생략해도 정상적으로 라우팅됩니다. 동일한 공개 ID가 여러 route에 존재하면 `provider`를 생략한 completion이 **HTTP 409 Conflict**로 실패합니다. OpenAI/Anthropic Python SDK에서는 `extra_body={"provider": "nvidia"}`처럼 공개 선택자를 전달할 수 있습니다. 같은 model/selector 안에서도 route가 둘 이상이면 409를 유지하며 표시 순서는 실행 선택에 쓰지 않습니다. 선택자 변경 후 외부 클라이언트는 새 값을 사용해야 하며 이전 값의 alias는 없습니다. Perplexity Agent API는 명시적으로 요청한 native search만 tool로 전달하며 일반 Agent route에 검색 도구를 자동 주입하지 않습니다.

Perplexity provider는 base URL로 transport를 명시합니다.

| Base URL | 실행 경로 | 내부 route |
| --- | --- | --- |
| `https://api.perplexity.ai/v1` | owned Responses-native forwarding (`POST /v1/responses`; current Agent endpoint compatibility requires separate live confirmation) | 공개 ID에 `perplexity/` transport namespace를 한 번 더 붙인 저장 route; private converter에서 wire model 정규화 |
| `https://api.perplexity.ai/router` 또는 `/router/v1` | OpenAI 호환 Router | `openai/<공개 ID>` |
| 기존 `/v1`이 없는 Sonar 설정 | 기존 Chat Completions 호환 경로 | 저장된 legacy route 유지 |

Perplexity `/v1/models`와 `/router/v1/models` discovery 결과는 공개 canonical ID로 등록합니다. 기존 행과 대화 이력은 일괄 변경하지 않으며, projection과 request-time resolver가 legacy route에서도 같은 공개 ID를 계산합니다.

### 5.2 Native와 managed Web Search

Native completion의 `features.web_search`는 실행 소유자를 명시합니다. 기존 서버-managed search는 `{"enabled": true, "mode": "managed", "provider_id": <id>}`이며, 선택된 search provider route와 기존 usage component 가격을 사용합니다. Provider-native search는 `{"enabled": true, "mode": "native", "provider_id": null}`이며 현재 chat model의 frozen executor route만 사용하고 managed provider를 선택하거나 호출하지 않습니다.

Native mode는 provider가 지원할 때 context_size와 완전한 approximate location(city,country,region,timezone)을 owned request/converter 경계로 전달합니다. Domain allow/block와 max_uses는 managed 전용이며 native에서는 거부합니다. `effective_capabilities.feature_gates.web_search`는 opt-in 가능성이지 실행 증거가 아닙니다. `web_search_required=true`인 Sonar에 중복 hosted tool을 주입하지 않습니다. Non-Sonar native opt-in의 [공식 hosted web_search](https://docs.perplexity.ai/docs/agent-api/tools/web-search)는 function tool과 공존합니다. Function arguments는 runtime 검증하며 재귀적으로 closed/required schema에만 strict=true를 붙이고 actual Agent wire shape는 pinned converter acceptance로 검증합니다.

Provider가 URL citation 또는 `url_citation` annotation을 반환하면 Lumen은 URL, title, valid inline range를 canonical citation part로 durable run 결과에 저장합니다. 이 durable citation event/part가 실제 native-search source evidence이며, configured capability만으로 source나 search-success projection을 만들지 않습니다. 선택 모델의 complete token price가 없으면 admission은 `pricing_unavailable`으로 fail closed 합니다. Native Search는 기존 token 기반 크레딧 계약을 유지하며 provider의 별도 검색 요청/툴 부가요금은 크레딧 계산에 포함하지 않습니다. 따라서 로컬 크레딧 비용을 provider 최종 청구 총액으로 해석하면 안 됩니다. Managed 검색의 별도 usage component 과금은 그대로 유지합니다.

Perplexity 출처는 Chat Completions의 citations/search_results/annotations, Agent response.reasoning.search_results, search_results output-item events와 response.completed.output에서 수집합니다. Owned normalization은 metadata-only chunk와 URL별 title/snippet 보강을 보존하고 기존 inline range를 지우지 않습니다. 실제 provider가 반환하지 않거나 과거 저장되지 않은 출처는 만들지 않습니다. 과거 LiteLLM empty-delta workaround는 현재 runtime 의존성이 아닙니다.

Perplexity fallback은 공개 ID뿐 아니라 실제 API base도 구분합니다. [공식 Agent 모델 가격](https://docs.perplexity.ai/docs/agent-api/models)의 `perplexity/sonar`는 입력 $0.25/M·출력 $2.50/M이며 legacy Sonar API의 $1/M·$1/M과 다릅니다. 같은 문서의 exact `perplexity/glm-5.3` 가격은 $1.40/M·$4.40/M입니다. 수동/검토된 가격은 이 fallback보다 우선하며 미등록 모델 suffix에 가격을 추정하지 않습니다.

### 5.3 Conversation titles and context capacity

첫 완료된 user/assistant 교환의 제목은 frozen summary route를 쓰는 durable title job이 생성합니다. UI는 서버의 `title_status`를 정본으로 사용해야 하며 로컬 대기 시간만으로 `pending`을 `failed`로 바꾸면 안 됩니다. worker는 idle 시 분당 한 번, 기존 job이 없는 active `auto/idle/revision=0` 대화의 완료된 첫 교환을 복구합니다. 빈 대화는 후보에서 제외하고 route/source가 없는 후보는 `unavailable`로 종료하여 뒤 후보를 막지 않습니다. legacy/수동/실패/삭제된 대화와 불확실한 provider 호출은 재실행하지 않습니다. 수동 제목 수정은 source/status와 revision을 원자적으로 갱신하여 늦은 자동 결과를 차단합니다. 로컬 seeded API key는 native conversation read/write scope를 포함하지만 production 인증 정책은 바꾸지 않습니다.

Context preview는 provider_metadata의 exact bundled historical max_input_tokens와 검토된 override를 사용합니다. 저장 route perplexity/perplexity/sonar는 exact catalog perplexity/sonar로 조회하며 입력 한도128000입니다. 미등록 GLM-5.3 등에 가족 모델 한도/max_tokens를 대입하지 않습니다. 알려진 예산의 remaining=input_budget-input_tokens이며 measurement는 tokenizer/estimated/unknown을 구분합니다. Offline BPE는 provider framing을 관측하지 않고 image는 역사적250token 추정, audio/video/file은 unknown입니다.

| Reason code | 의미 |
| --- | --- |
| `context_window_unknown` | 신뢰할 수 있는 모델 입력 한도가 없음 |
| `token_count_unavailable` | 현재 modality/입력을 안전하게 계수할 수 없음 |
| `invalid_budget` | 응답/안전 reserve 이후 유효한 양수 입력 예산이 없음 |
| `token_counter_failed` | 텍스트 계수 실패 뒤 길이 기반 추정치를 사용함; 용량을 사용 불가로 만들지 않음 |
| `context_request_invalid` | 압축 요청 설정이 유효하지 않음 |

저장/임시 대화의 수동 compaction은 앞의 세 unavailable reason을 구분해 HTTP 422 detail로 반환합니다. UI는 요청 오류 시 오래된 용량을 버리고 내부 provider 오류를 그대로 노출하지 않아야 합니다.

`ContextState.breakdown`은 선택 필드이며, 이전에 저장된 durable `context.updated` 이벤트에는 없을 수 있으므로 클라이언트는 부재/`null`을 허용해야 합니다. `scope`는 preview(요청 전 투영)와 request(실제 provider 요청)를 구분합니다. `complete=true`일 때 `components[]`의 `included=true` 항목 토큰 합계가 `input_tokens`와 정확히 일치하며, tokenizer 자체의 framing 비용은 `overhead` component로 분리합니다. 측정 불가능한 재료는 0으로 채우지 않고 `tokens=null`(필요하면 `count=null`)로 남기고 `uncounted[]`에 해당 component id를 넣습니다. `complete=false`면 정확한 잔여 용량을 단정하면 안 됩니다.

| Component | 의미 |
| --- | --- |
| `messages` / `system_prompt` / `summary` | 활성 경로 메시지·대화 자체의 지침·압축 요약 투영 |
| `memory` / `workspace` / `skills` / `agent` | `_apply_context`가 선주입한 system preamble; `items`는 이름/ID만 노출 |
| `tools` / `mcp_tools` | 실제 요청에 실린 function·MCP 스키마. preview가 원격 MCP discovery를 생략하는 항목은 `included=false`, `count=null`로 `uncounted`에 남깁니다. 이미 알려진 내장 schema와 원격 discovery는 구분합니다 |
| `deferred_tools` | 최초 요청에 실리지 않는 `load_policy=on_demand` 확장과 선택된 managed 재료. on-demand 확장은 `list_available_tools` 이후에만 적재하고, managed search/fetch/advisor schema의 기존 비노출 경로는 바꾸지 않습니다. 예산에 포함되지 않는 재료는 `complete`를 떨어뜨리지 않습니다 |
| `attachments` | 텍스트 투영이 표현하지 못하는 non-text 입력 파트 |
| `overhead` | 요청 framing/priming 토큰 |

Preview의 tool 스키마 집합은 실행기가 실제로 보내는 집합(내장 도구 + `list_available_tools` 카탈로그 + `preloaded` 확장)과 정확히 일치합니다. 커스텀 도구 이름·스키마는 binding과 동일한 투영(`custom__{id}__{name}_{digest}` + `additionalProperties=false`)을 공유하며, 정규 destination이 없어 binding이 제외하는 확장은 preview에서도 계수하거나 deferred로 제시하지 않습니다.

Afterglow MCP가 활성화되어도 최초3개 schema(`list_my_conversations`, `get_conversation_detail`, `list_available_tools`)만 보이는 것은 정상 지연 로딩입니다. Catalogue는 같은 user/project에 명시적으로 선택된 위임 snapshot의 cloud read 도구를 한국어 클라우드·가상머신·스토리지 capability 검색으로 찾고 적재합니다. Legacy chat은 manage 위임에서도 mutation을 노출하지 않습니다. 모든 durable admission은 선택 snapshot이나 absence를 고정하며, disabled/foreign/stale/revoked snapshot을 현재 선택이나 privileged credential로 대신하지 않습니다.

모델 한도를 알 수 없거나(`context_window_unknown`) 토큰 계수가 불가능해도(`token_count_unavailable`) breakdown은 사라지지 않습니다. 계수가 가능하면 값이 있는 완전한 구성을 그대로 제공하고, 계수가 불가능하면 토큰만 `null`로 비운 뒤 이름·개수를 유지한 채 `complete=false`로 보고합니다. `items[]`는 128개로 제한되지만 `count`는 잘리기 전 실제 총계입니다. request scope에서 모델이 `list_available_tools`로 적재한 도구는 `deferred_tools`에서 제거되어 `tools`/`mcp_tools`로 계수되므로, 같은 도구가 포함과 지연에 동시에 나타나지 않습니다.

### 5.3.1 Shared graph, native history window and fork

Migration 019 changes each conversation to an independently titled and branched view of an owner/project-scoped immutable message graph. An existing copied fork remains a separate graph; a new `POST /v1/conversations/{id}/fork` with `{"message_id": <reachable-id>}` shares only selected ancestor message IDs, not cloned ciphertext/assets. Reachability requires the view's explicit membership; same graph, source origin ID, or a sibling branch does **not** confer access. A returned inherited message's `conversation_id` is the requested view. Deleting the source preserves a surviving fork; deleting the last mapping removes its graph messages and asset links. The source's run/retry affordance and usage attribution do not transfer to the fork. An inherited first user message followed by a completed assistant in the fork may enqueue that fork's first-title job; manual title revision still fences late model output.

On opening a conversation, the BFF requests `GET /v1/conversations/{id}/messages?anchor=latest&limit=40` and forwards the opaque page fields. UI initially renders this page in chronological display order, then requests exactly one `before_cursor` when the user intentionally scrolls into the top boundary; it prepends deduplicated IDs while retaining the prior viewport anchor. Residual scroll momentum or the programmatic anchor-restoration scroll must not trigger chained requests. A 409 `history_revision_changed` invalidates the old cursor/page and requires a new latest page, not blind continuation; active-branch switching and run SSE updates must not be undone by an in-flight older response. Do not replay every historical page or replace this with first-page loading, page-number slicing or a wall of navigation buttons. `docs/api-reference.md` documents cursor errors and page fields.

### 5.4 Plugin bindings, managed agent/child와 BFF 경계

Python plugin wheel은 관리자 이미지에 설치하고 `[lumen.plugin_config]`의 exact distribution/name/version/kind allowlist를 갱신한다. Afterglow 사용자에게 패키지 설치 UI/API를 제공하지 않는다. Keystone admin은 `GET /v1/admin/plugins` 및 `/v1/admin/plugin-bindings`로 승인된 manifest/export와 global tool/skill binding을 관리한다. `GET/POST/PATCH/DELETE /v1/plugin-bindings`는 이미 승인된 `user_configurable` export에 한해 사용자 설정을 관리하며 API key 사용 시 `native:extensions:read|write`가 필요하다. Native 요청/agent 정의의 `plugin_tool_ids`/`plugin_skill_ids`는 이 binding UUID이며 기존 `tool_ids`/`skill_ids`와 분리한다. 변경된 config/version/revoke가 active run의 재인가를 실패시킬 수 있으므로 화면에서 해당 오류를 임의로 재시도하거나 이전 설정을 복원해 실행하지 않는다.

`POST /v1/conversations/{id}/completions`의 `execution_mode=plan|code`는 Keystone 사용자의 persistent run, protocol v2, PostgreSQL checkpointer 및 명시적 `agent_budget`(positive `credit_ceiling` decimal string, `sandbox_seconds_ceiling`, `wall_time_seconds`)이 필요하다. `code`와 child delegation은 enabled managed sandbox pool이 추가로 필요하며 프로젝트별 agent quota는 관리자 `GET/PUT /v1/admin/agent-project-quotas/{project_id}`에서 설정한다(기본 0은 비활성). API key는 text/chat만 허용되고 `/v1/temp-completions`는 agent/code workspace 및 plan/code를 허용하지 않는다. `delegate_agent`는 승인된 agent를 model이 호출하는 server-managed tool이다; Afterglow는 임의 child-create endpoint나 자체 queue를 만들지 않는다.

BFF는 Lumen의 소유자/프로젝트 인증을 유지한 채 `GET /v1/runs/{run_id}/children?limit=...&cursor=...`를 전달한다. 응답은 creation-order `children`과 `next_cursor`이고 각 child의 상태/terminal/결과 요약 및 `events_url`/`cancel_url`을 포함한다. SSE는 parent/child 모두 기존 cursor replay 계약을 따르고 cancel도 기존 `POST /v1/runs/{id}/cancel`을 사용한다. `waiting_resource`는 sandbox provisioning 전의 정상 상태이지만 영구 성공 상태가 아니다. UI는 `GET /v1/ready`(DB/plugin/checkpointer), 관리자 runtime pool/resource inventory, 실제 worker registration 및 provider/sandbox verification을 구분하고 `/v1/health`만으로 feature를 활성화하지 않는다. Controller의 `/v1/sandbox/bootstrap`와 dispatch route는 별도 private HTTPS listener이며 BFF/browser로 proxy하지 않는다.

---

## 6. 호환 파라미터 및 제약 사항

Lumen 호환 API는 공급사(OpenAI/Anthropic)의 전체 API 동등성을 보장하지 않으며, 다음 명시된 필드만 처리합니다.

### 6.1 지원 필드 범위

* **OpenAI Chat Completions (`POST /v1/chat/completions`)**:
  - `model`: `lumen` virtual model 또는 공개 provider model ID (필수)
  - `provider`: 같은 공개 model ID의 route 충돌을 해소하는 선택적 관리자 설정 `api_provider`
  - `messages`: 메시지 목록 (필수)
  - `stream`, `temperature`, `max_tokens`, `tools`, `tool_choice`, `stream_options`
  - `model="lumen"`은 문자열 content의 `system`/`developer`/`user`/`assistant` transcript만 받고 마지막 `user` message를 요구합니다. Caller tools/tool messages/multimodal content는 400으로 거부하며 Lumen memory/extensions/MCP/tool 실행은 비활성화됩니다.
* **OpenAI Responses (`POST /v1/responses`)**:
  - `model`, text 또는 item-list `input`, 선택적 `instructions`, `provider`, `stream`, `max_output_tokens`, `temperature`, `tools`, `tool_choice`와 documented stateless options를 받습니다.
  - `store=true`, `previous_response_id`, `background=true`는 지원하지 않으며 안전한 400 code를 반환합니다. Lumen conversation/history에 Responses 요청이나 결과를 저장하지 않습니다.
  - Streaming은 Responses-native named SSE event를 유지하고 idle ping은 comment frame입니다. Downstream disconnect는 pending upstream read를 취소하지 않으며, 해당 ASGI 요청이 read drain·iterator close·과금 settlement 완료까지 기다립니다. Background task로 수명을 넘기지 않습니다.
* **Anthropic native (`POST /v1/messages`)**:
  - `model`, `messages`, 필수 양수 `max_tokens`, 선택적 `provider`, `system`, `temperature`, `stream`, `metadata`, `stop_sequences`, `thinking`, `tools`, `tool_choice`, `top_k`, `top_p`, `container`를 받습니다.
  - `POST /v1/messages/count_tokens`는 direct Anthropic API-key route에서만 동일한 Anthropic input block을 Anthropic의 authoritative token-count endpoint로 전달합니다. 다른 provider(LiteLLM이 Messages로 변환하는 route 포함)와 Claude 구독은 추정값을 만들지 않고 501 `token_count_unavailable`을 반환합니다. Client는 이를 provider count 불가로 처리해야 합니다.
  - Streaming은 Anthropic event 이름과 body를 유지하고 약 15초 idle마다 `event: ping`을 보냅니다. OpenAI `[DONE]` sentinel로 변환하지 않습니다.
  - Legacy Claude gateway의 `/v1/claude-gateway/v1/messages`도 같은 SSE admission·요청 소유 cleanup을 사용합니다. `api_max_sse_connections` 포화 시 auth/schema validation 뒤, route resolution·provider 호출 전에 429와 `Retry-After: 1`을 반환하며 non-stream 요청은 SSE slot을 쓰지 않습니다. HTTP/SSE/WS reservation과 측정 load는 마지막 byte나 disconnect가 아니라 ASGI cleanup 완료 때 해제되므로, drain 중 settlement를 새 작업으로 오인하거나 guest를 조기 삭제하지 않습니다.
  - Gateway Messages의 실제 text delta도 first-text latency 표본에 포함되며 ping·tool event는 표본이 아닙니다. SSE 시작 전 reservation과 시작 후 measured SSE load는 별개입니다.
* **Provider 선택**: body `provider`와 `X-Lumen-Provider` header가 서로 다르면 400 `provider_header_conflict`입니다. `model`의 transport prefix는 editable selector의 alias나 충돌 조건이 아닙니다. Request schema에 없는 필드는 OpenAI 계열에서 422로 거부합니다. Anthropic Messages 계열은 Anthropic API와 같은 400 `invalid_request_error`로 각 필드를 `<field>: <reason>` 형식으로 명시하고 입력값을 되돌려 보내지 않습니다.

### 6.2 Output token budget

* OpenAI path에서 token budget을 생략하면 기존 기본값 **4096**을 사용합니다.
* 클라이언트가 명시한 양수 `max_tokens`/`max_output_tokens`는 임의4096 cap이나 converter 최소값으로 바꾸지 않고 provider/model validation 경계까지 보존해야 합니다.0이하는 request/compat validation 오류입니다. **현재 converter 전체 수용은 미완료**이며 full Go에서13→16 clamp가 발견되어 수정·재검증 중입니다. 이 문장은 required contract이지 현재 passing receipt가 아닙니다. [현재 검증](testing.md#private-bifrost-and-account-pools-2026-10-22-local-only)을 따릅니다.
* Native durable admission의 별도 4096 output cap은 유지되며 compat provider-direct contract와 혼동하지 않습니다.

---

## 7. Native Durable Execution & Idempotency 규격

### 7.1 Run 생성 요청 및 멱등성 (Idempotency)

Native Run 생성 경로:
* 영속 대화 Run: `POST /v1/conversations/{conversation_id}/completions`
* 임시 대화 Run: `POST /v1/temp-completions`

**필수 요구사항**:
* `Idempotency-Key` 헤더: **구문적으로 유효한 UUID** 문자열이어야 합니다 (UUIDv4 권장). 올바르지 않은 UUID 전달 시 **HTTP 422 Unprocessable Entity**를 반환합니다.
* 성공 응답: **HTTP 202 Accepted**와 함께 `ChatRunDescriptor` JSON 객체를 반환합니다:
  ```json
  {
    "run_id": "run_01j...",
    "status": "queued",
    "events_url": "/v1/runs/run_01j.../events",
    "cancel_url": "/v1/runs/run_01j.../cancel"
  }
  ```

**멱등성 처리 규칙**:
1. **동일 Key & 동일 Intent 재전송 (Replay)**:
   - 이미 수락된 동일 `Idempotency-Key` 및 동일 요청(Intent)을 재전송하면 신규 작업 생성 및 비용 차단 사전 검사(Credit Precheck) 없이 기존 `ChatRunDescriptor`를 즉시 반환합니다.
2. **동일 Key & 다른 Intent 전송 (Conflict)**:
   - 이미 사용된 `Idempotency-Key`로 다른 내용의 요청을 보낸 경우 **HTTP 409 Conflict**를 반환합니다.

### 7.2 SSE 이벤트 스트림 (`GET /v1/runs/{run_id}/events`)

Native Run의 실행 과정을 실시간으로 수신하기 위해 SSE 스트림에 연결합니다.

* **Cursor (재연결 커서)**:
  * `Last-Event-ID: {run_id}:{seq}` 헤더 또는 Query parameter `after_seq={seq}`를 사용합니다.
  * 두 커서 값이 상충하거나 형식이 올바르지 않으면 **HTTP 400 Bad Request**.
  * 만료된 커서 요청 시 **HTTP 410 Gone**.
* **Framing 및 Event Data 정확한 구조 예시**:
  - SSE data 객체는 완전히 지정된 `ChatRunEvent` 타입 객체 (`event_id`, `run_id`, `seq`, `type`, `created_at`, `payload`)입니다.

  ```http
  id: run_01j...:1
  event: run.started
  data: {"event_id":"run_01j...:1","run_id":"run_01j...","seq":1,"type":"run.started","created_at":"2026-08-26T00:00:00Z","payload":{"conversation_id":null,"temp_thread_id":"th_01j...","model_name":"gpt-4o","effective_features":{"memory":false,"tool_policy":{"mode":"none"}}}}

  : keepalive

  id: run_01j...:2
  event: part.delta
  data: {"event_id":"run_01j...:2","run_id":"run_01j...","seq":2,"type":"part.delta","created_at":"2026-08-26T00:00:01Z","payload":{"message_id":"msg_01j...","part_index":0,"part_type":"text","delta":"안녕하세요"}}
  ```

* **Event Type 정의**:
  - 상태 및 실행 이벤트: `run.started`, `run.stage.changed`, `run.warning`, `message.created`, `part.delta`, `part.completed`
  - 모델 전환: `model_fallback` — `payload`는 `{kind:"model_fallback",from_model_row_id,to_model_row_id,reason_code}`다. `reason_code`는 `provider_unavailable`, `rate_limited`, `timeout`, `model_unavailable` 중 하나다. 도구 호출 또는 답변 출력이 시작되기 전, 같은 fallback 그룹에서 새 모델 요청을 선택할 때만 기록한다. 메시지 재조회 시 `execution.activity`의 `kind:"model_fallback"` 항목에서도 확인할 수 있다.
  - 도구 및 인터랙션: `tool.call.started`, `tool.call.completed`, `tool.approval_required`, `tool.approval_resolved`, `interaction.resolved`
  - 사용량: `usage.updated` — `components[].kind`는 `input_tokens`(캐시 제외 uncached 입력), `output_tokens`와 해당 토큰이 있을 때만 `cache_read_input_tokens`, `cache_creation_5m_input_tokens`, `cache_creation_1h_input_tokens`를 포함합니다. managed advisor도 같은 규칙으로 `advisor_input_tokens`(uncached), `advisor_output_tokens`와 토큰이 있을 때만 `advisor_cache_read_tokens`, `advisor_cache_creation_5m_tokens`, `advisor_cache_creation_1h_tokens`를 보냅니다. `prompt_tokens`는 캐시를 포함한 총 입력입니다. 소비자는 이 여섯 kind를 허용해야 하며, 모르는 kind를 거부하는 strict parser는 캐시 토큰이 있는 run의 `usage.updated`에서 실패합니다. 따라서 배포 순서는 이 kind들을 허용하는 Afterglow frontend(`chatContracts.ts`)가 먼저이고, 그다음이 migration 014와 cache 과금을 포함한 Lumen입니다. 반대로 배포하면 캐시 토큰이 있는 모든 web run이 `usage.updated`에서 멈춥니다.
  - 종결 이벤트 (Terminal Events): `run.completed`, `run.failed`, `run.canceled`
* **Keepalive**: 주기적으로 `: keepalive\n\n` 주석을 전송합니다.
* **종료 조건**: 종결 이벤트(`run.completed`, `run.failed`, `run.canceled`) 수신 시 SSE 클라이언트 스트림을 정상 종료합니다. Native 실행 도중 오류가 발생하면 `run.failed` 종결 이벤트가 발송됩니다.

### 7.3 승인, 인터랙션 및 취소 (Human-in-the-Loop)

1. **도구 실행 승인**: `POST /v1/runs/{run_id}/approvals/{call_id}`
   - Body: `{"decision": "approve" | "deny"}`
2. **v2 인터랙션 응답**: `POST /v1/runs/{run_id}/interactions/{interaction_id}`
   - Body 스펙:
     ```json
     {
       "response": {
         "option_ids": ["opt_1", "opt_2"],
         "text": "사용자 텍스트 답변 (최대 4000자, 선택 사항)"
       }
     }
     ```
   - `option_ids`: 고유한 비어있지 않은 문자열 배열 (최대 5개 항목).
   - `text`: 문자열 또는 `null` (최대 4000자).
3. **Run 취소**: `POST /v1/runs/{run_id}/cancel`

### 7.4 복구 및 재시도 전략 (No Webhook Policy)

* Lumen은 Webhook 푸시 메커니즘을 제공하지 않습니다.
* Afterglow BFF는 네트워크 단선이나 프로세스 재시작 시, 기록된 `run_id`로 `GET /v1/runs/{run_id}/events` (SSE Journal Replay, `Last-Event-ID` 지정)를 재연결하거나 `GET /v1/runs/{run_id}`를 통해 최신 `ChatRunResponse` 상태를 복구해야 합니다.

---

### 7.5 생성 이미지 표시 (썸네일·미리보기·캐시)

완료 대기는 `GET /v1/runs/{run_id}` 반복 조회 대신 §7.2의 SSE를 쓴다. 이벤트는 커밋 뒤 약 0.1초 안에 전달되고 인증은 연결당 한 번이다. `run.completed`를 받으면 `GET /v1/runs/{run_id}`를 한 번 읽는다.

| 화면 | URL | 내용 |
|---|---|---|
| 갤러리 카드·목록 | `thumbnail_url` | WebP, 긴 변 512px |
| 상세·생성 직후 결과 | `preview_url` | WebP, 긴 변 1600px(원본보다 키우지 않음) |
| 내려받기·편집 입력 | `url` / `download_url` | 생성된 원본 |

- 갤러리(`GET /v1/chat/images/gallery`)의 image 항목: `asset_id`, `mime_type`(원본), `width`, `height`, `size_bytes`, `url`, `thumbnail_url`, `preview_url`.
- Run(`GET /v1/runs/{run_id}`)의 이미지 `output_assets`: `asset_id`, `mime_type`, `size_bytes`, `download_url`, `width`, `height`, `thumbnail_url`, `preview_url`.
- 경로 형식은 `…/assets/{asset_id}?variant=thumb|preview`(갤러리), `/v1/assets/{asset_id}/download?variant=…`(자산)이다. BFF 접두사는 소비자가 붙인다.
- 응답 형식은 `Content-Type`으로 판단한다. 보통 `image/webp`이고, SVG·GIF·animation처럼 변형할 수 없으면 원본 형식이 온다. 요청한 `mime_type`과 같다고 가정하지 않는다.
- 카드는 `width`/`height`로 자리를 먼저 잡는다. 값이 없으면(vector 등) 기본 비율을 쓴다.
- 이미지 응답은 `private, max-age=3600`과 `ETag`를 보낸다. 브라우저 cache를 쓰려면 `fetch`에 `cache: 'no-store'`를 주지 않는다. BFF는 `If-None-Match`를 upstream에 전달하고 Lumen의 `Cache-Control`·`ETag`·`Vary`를 덮어쓰지 않아야 304가 동작한다.
- 부분 이미지(partial image) streaming은 지원하지 않는다. `stream`·`partial_images`는 422다.

## 8. 사용량 집계 및 API Key 월간 한도 (Credit Quota)

### 8.1 월간 한도 및 집계 규칙

1. **기준 시간 및 단위**: UTC 달력월(`created_at >= UTC month start`) 기준이며, 단위는 원장의 `ChatUsageLog.credited_cost` 합계입니다.
2. **유효 한도 우선순위 (Effective Limit)**:
   $$\text{effective\_monthly\_credit\_limit} = \min(\text{owner\_limit}, \text{admin\_limit}, \text{positive\_system\_quota})$$
   - `null`은 해당 계층 한도 없음을 의미하며, 시스템 쿼터 `0`은 제한 없음을 의미합니다.
3. **Admission Precheck 및 한도 초과 (Quota Exceeded)**:
   - LLM Provider 호출 직전 사전 검사를 수행합니다.
   - **Compat Route (OpenAI/Anthropic/Gemini)**: 한도 초과 시 **HTTP 429 Too Many Requests**와 `code`(예: `api_key_monthly_limit`), `X-Lumen-Limit-Source: lumen`을 반환합니다. 공급자 속도 제한은 `provider_rate_limited`와 `X-Lumen-Limit-Source: provider`이며 `Retry-After`가 있을 수 있습니다. 키는 `GET /v1/limits`로 자신의 한도와 사용량을 언제든 조회할 수 있습니다. 자세한 내용은 [API 참조](api-reference.md#refused-calls-which-limit-whose-limit)를 봅니다.
   - **Native Route**: 한도 초과 시 **HTTP 402 Payment Required** 반환.
4. **Overshoot 및 기존 Run**:
   - 사전 검사(Admission gate) 기반이므로, 동시 요청에 의해 당월 한도를 일부 초과(overshoot)하여 수락될 수 있으며, 초과 이후 수신되는 신규 요청부터 차단됩니다. 이미 진행 중인 Run은 중단되지 않고 완료됩니다.
5. **Idempotency Replay**:
   - 한도 초과 상태이더라도, 이미 수락되었던 `Idempotency-Key` 재전송은 Precheck를 우회하고 기존 run descriptor를 반환합니다.

---

## 9. HTTP 에러 규격 및 Status Code Summary

### 9.1 API 호환 프로필별 HTTP 에러 응답 포맷

FastAPI 프레임워크 특성에 따라 HTTP 예외 발생 시 반환되는 JSON 데이터 구조는 다음과 같습니다:

* **OpenAI 호환 에러 응답 (`POST /v1/chat/completions`)**:
  ```json
  {
    "error": {
      "message": "API 키 월 사용 한도를 초과했습니다",
      "type": "invalid_request_error"
    }
  }
  ```
* **Anthropic 호환 에러 응답 (`POST /v1/messages`)**:
  ```json
  {
    "type": "error",
    "error": {
      "type": "rate_limit_error",
      "message": "API 키 월 사용 한도를 초과했습니다"
    }
  }
  ```
* **Native API 에러 응답**:
  ```json
  {
    "detail": "API 키 월 사용 한도를 초과했습니다"
  }
  ```
* **스트리밍 도중 오류**:
  - SSE 연결 수립 후 발생하는 호환 API 오류는 In-band SSE 에러 이벤트로 전달됩니다:
    - OpenAI SSE: `data: {"error": {"message": "업스트림 모델 오류", ...}}\n\n`
    - Anthropic SSE: `event: error\ndata: {"type": "error", "error": {...}}\n\n`
  - Native SSE 스트림 실패는 `run.failed` 종결 이벤트로 전달됩니다.

### 9.2 HTTP Status Code 정리

| Status Code | 원인 및 설명 |
| --- | --- |
| **400 Bad Request** | 둘 이상의 인증 헤더 동시 사용(동일 API key를 `X-API-Key`+`Authorization: Bearer`로 중복 전달한 경우는 제외), SSE 커서 불일치/손상, Anthropic Messages 계열(`/v1/messages`, `count_tokens`, legacy gateway) request schema 위반(`invalid_request_error`) |
| **401 Unauthorized** | 인증 헤더 누락, 유효하지 않거나 만료된 API Key 또는 Keystone Token |
| **402 Payment Required** | Native Completion 호출 시 당월 Credit Quota 초과 |
| **403 Forbidden** | 요청에 필요한 Scope 부족, API Key의 Project ID와 `X-Project-Id` 불일치 |
| **404 Not Found** | CHAT_API_HOSTS 미일치로 인한 은닉 404, 존재하지 않는 Conversation/Run ID |
| **409 Conflict** | 동일 `Idempotency-Key`에 다른 Intent 전달, Key limit 수치 상충 |
| **410 Gone** | SSE Event Cursor 만료 |
| **422 Unprocessable Entity** | `Idempotency-Key`가 구문상 올바른 UUID 형식이 아님, Request body 검증 실패(Anthropic Messages 계열 제외) |
| **429 Too Many Requests** | Compat Completion 호출 시 Lumen Credit 한도 초과(`X-Lumen-Limit-Source: lumen`) 또는 공급자 속도 제한(`X-Lumen-Limit-Source: provider`, `Retry-After` 가능) |
| **502 Bad Gateway** | 업스트림 LLM Provider 네트워크/응답 오류 |
| **503 Service Unavailable** | 요청 처리 시점에 DB 연결/스토어 장애가 발생한 경우. Worker 부재만으로는 503을 반환하지 않으며 수락된 작업은 Queued 상태로 유지됨 |

---

## 10. 프로세스 헬스 체크 (`/v1/health`)

* `GET /v1/health` -> `{"status": "ok"}` (HTTP 200)
* **의미 및 경계**:
  - `/v1/health`는 FastAPI 웹 애플리케이션 프로세스의 생존(Liveness) 상태만을 검사합니다.
  - MariaDB/Redis 데이터스토어 연결 상태나 Worker 프로세스의 존재 유무를 검사하지 않습니다. Worker 프로세스가 중단되어도 API 서버는 요청을 수락하고 `queued` 상태로 대기시킵니다.

---

## 11. 연동 코드 예제

아래 코드 예제는 독립적으로 실행 가능한 함수 단위로 작성되었습니다.

### 11.1 TypeScript / Node.js (Afterglow BFF Raw HTTP & SSE)

```typescript
import { randomUUID } from "node:crypto";

const LUMEN_API_KEY = process.env.LUMEN_API_KEY;
const LUMEN_PROVIDER_MODEL = process.env.LUMEN_PROVIDER_MODEL;
const LUMEN_ORIGIN = process.env.LUMEN_ORIGIN ?? "http://localhost:8012";
const LUMEN_MODEL = process.env.LUMEN_MODEL;

if (!LUMEN_API_KEY) {
  throw new Error("LUMEN_API_KEY environment variable is required");
}
if (!LUMEN_PROVIDER_MODEL || !LUMEN_MODEL) {
  throw new Error("LUMEN_PROVIDER_MODEL and LUMEN_MODEL environment variables are required");
}

// 1. OpenAI 호환 Lumen Durable Completion (OpenAI base_url은 /v1 필수)
export async function callOpenAICompat() {
  const response = await fetch(`${LUMEN_ORIGIN}/v1/chat/completions`, {
    method: "POST",
    headers: {
      "Authorization": `Bearer ${LUMEN_API_KEY}`,
      "Content-Type": "application/json",
    },
    body: JSON.stringify({
      model: "lumen",
      messages: [{ role: "user", content: "Hello Lumen" }],
      max_tokens: 1024,
    }),
  });

  if (!response.ok) {
    const errorBody = await response.json();
    console.error("OpenAI Compat Error:", response.status, errorBody);
    return;
  }
  const data = await response.json();
  console.log("OpenAI Compat Reply:", data.choices[0].message.content);
}

// 2. Anthropic 호환 Stateless Completion (Anthropic base_url은 origin)
export async function callAnthropicCompat() {
  const response = await fetch(`${LUMEN_ORIGIN}/v1/messages`, {
    method: "POST",
    headers: {
      "x-api-key": LUMEN_API_KEY,
      "Content-Type": "application/json",
    },
    body: JSON.stringify({
      model: LUMEN_PROVIDER_MODEL,
      max_tokens: 1024,
      messages: [{ role: "user", content: "Hello Claude" }],
    }),
  });

  if (!response.ok) {
    const errorBody = await response.json();
    console.error("Anthropic Compat Error:", response.status, errorBody);
    return;
  }
  const data = await response.json();
  console.log("Anthropic Compat Reply:", data.content[0].text);
}

// 3. Native Durable Completion & SSE Stream Consumption with Reconnect Cursor Tracking
export async function callNativeDurableRun() {
  const idempotencyKey = randomUUID(); // UUID 필수

  // Native Temp Completion 요청
  const createRes = await fetch(`${LUMEN_ORIGIN}/v1/temp-completions`, {
    method: "POST",
    headers: {
      "Authorization": `Bearer ${LUMEN_API_KEY}`,
      "Idempotency-Key": idempotencyKey,
      "Content-Type": "application/json",
    },
    body: JSON.stringify({
      model_id: LUMEN_MODEL,
      parts: [{ type: "text", text: "Native durable run test" }],
      features: { memory: false, tool_policy: { mode: "none" } },
    }),
  });

  if (createRes.status === 402) {
    console.error("Quota Exceeded (HTTP 402)");
    return;
  }
  if (!createRes.ok) {
    const err = await createRes.json();
    console.error("Native Run Create Failed:", createRes.status, err);
    return;
  }

  const descriptor = await createRes.json();
  console.log(`Run Created: ${descriptor.run_id}, status: ${descriptor.status}`);

  let lastEventId: string | null = null;

  // SSE 연결 함수 (단선 시 lastEventId로 Last-Event-ID 헤더 전달 재연결)
  async function connectStream() {
    const headers: Record<string, string> = {
      "Authorization": `Bearer ${LUMEN_API_KEY}`,
    };
    if (lastEventId) {
      headers["Last-Event-ID"] = lastEventId;
    }

    const eventsRes = await fetch(`${LUMEN_ORIGIN}${descriptor.events_url}`, { headers });
    if (!eventsRes.ok || !eventsRes.body) {
      console.error("Failed to connect to SSE events stream", eventsRes.status);
      return;
    }

    const reader = eventsRes.body.getReader();
    const decoder = new TextDecoder();
    let buffer = "";

    while (true) {
      const { done, value } = await reader.read();
      if (done) break;
      buffer += decoder.decode(value, { stream: true });

      const lines = buffer.split("\n");
      buffer = lines.pop() || "";

      for (const line of lines) {
        if (line.startsWith("id: ")) {
          lastEventId = line.slice(4).trim();
        } else if (line.startsWith("data: ")) {
          const rawJson = line.slice(6).trim();
          if (rawJson) {
            try {
              const event = JSON.parse(rawJson);
              console.log("SSE ChatRunEvent:", event.type, event);
              if (["run.completed", "run.failed", "run.canceled"].includes(event.type)) {
                console.log("Terminal event received, stream ended.");
              }
            } catch (e) {
              // raw text
            }
          }
        }
      }
    }
  }

  await connectStream();
}

// 예제 시연 호출
if (require.main === module) {
  (async () => {
    await callOpenAICompat();
    await callAnthropicCompat();
    await callNativeDurableRun();
  })();
}
```

---

### 11.2 Python SDK 예제

#### A. OpenAI Python SDK (`openai`)
```python
import os
from openai import OpenAI


def run_openai_example():
    api_key = os.environ["LUMEN_API_KEY"]
    model = os.environ["LUMEN_MODEL"]
    base_url = os.environ.get("LUMEN_OPENAI_BASE_URL", "http://localhost:8012/v1")

    # OpenAI SDK의 base_url은 반드시 /v1으로 끝나야 함
    client = OpenAI(base_url=base_url, api_key=api_key)

    response = client.chat.completions.create(
        model=model,
        messages=[{"role": "user", "content": "Hello OpenAI Compat"}],
        max_tokens=1024,
    )
    print("OpenAI Response:", response.choices[0].message.content)


if __name__ == "__main__":
    run_openai_example()
```

#### B. Anthropic Python SDK (`anthropic`)
```python
import os
from anthropic import Anthropic


def run_anthropic_example():
    api_key = os.environ["LUMEN_API_KEY"]
    model = os.environ["LUMEN_MODEL"]
    origin = os.environ.get("LUMEN_ORIGIN", "http://localhost:8012")

    # Anthropic SDK의 base_url은 /v1이 없는 Origin 형태여야 함
    client = Anthropic(base_url=origin, api_key=api_key)

    message = client.messages.create(
        model=model,
        max_tokens=1024,
        messages=[{"role": "user", "content": "Hello Anthropic Compat"}],
    )
    print("Anthropic Response:", message.content[0].text)


if __name__ == "__main__":
    run_anthropic_example()
```

#### C. Lumen Native SDK (`lumen_sdk.Client`)
```python
import os
from uuid import uuid4
from lumen_sdk import Client


def run_native_sdk_example():
    api_key = os.environ["LUMEN_API_KEY"]
    model = os.environ["LUMEN_MODEL"]
    origin = os.environ.get("LUMEN_ORIGIN", "http://localhost:8012")

    # Client의 base_url은 /v1이 없는 Origin 형태여야 함
    with Client(origin, api_key) as client:
        run_desc = client.temp_completion(
            idempotency_key=str(uuid4()),  # UUID 필수
            model_id=model,
            parts=[{"type": "text", "text": "Native Run Test"}],
            features={"memory": False, "tool_policy": {"mode": "none"}},
        )

        print(f"Native Run started: {run_desc['run_id']}")

        # SSE Event Journal Replay 및 수신
        for line in client.run_events(run_desc["run_id"]):
            print("Native Event:", line)


if __name__ == "__main__":
    run_native_sdk_example()
```
