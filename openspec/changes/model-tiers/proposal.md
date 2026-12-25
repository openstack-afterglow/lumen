# Model tiers with omp-style fallback chains

## Why
Chat model recommendations were a flat ranked list with fallback groups and a default chosen from every model. Operators want named tiers instead.

## What changes
- Four tiers, `exp` (전문), `slow` (고급), `default` (기본) and `smol` (소형), each an ordered chain whose first model is the primary and whose remaining models are fallbacks, as omp's role models and `retry.fallbackChains`.
- One default model per non-chat role (search, image, tts, stt, realtime, embedding, decision) chosen only among models of that kind; the default chat model is no longer picked from all models.
- Lumen migration 043 (additive) and `GET/PUT /v1/admin/model-tiers` replace `/v1/admin/model-recommendations`; completions select a tier with `features.model_tier`.
- Afterglow replaces the recommendation settings and the model picker accordingly. The 0.6.22 UI and endpoint are superseded, so Lumen and Afterglow ship together.
