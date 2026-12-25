package bifrost

import (
	"encoding/json"
	"math"
	"net/http"
	"strconv"
	"strings"
	"time"
)

// RateLimitHeader carries the parsed snapshot as JSON, RetryAfterHeader whole seconds. Upstream header
// text is never copied: only the names below are read, and only bounded numbers and UTC times leave.
const (
	RateLimitHeader  = "X-Lumen-Upstream-Rate-Limit"
	RetryAfterHeader = "X-Lumen-Upstream-Retry-After"

	maxRateLimitValue   = int64(1_000_000_000_000)
	maxRateLimitHorizon = 31 * 24 * time.Hour
	maxRetryAfter       = 24 * time.Hour
	maxHeaderLength     = 64
)

type rateLimitWindow struct {
	Limit     *int64  `json:"limit"`
	Remaining *int64  `json:"remaining"`
	ResetsAt  *string `json:"resets_at"`
}

// Names: https://platform.claude.com/docs/en/api/rate-limits#response-headers and
// https://developers.openai.com/api/docs/guides/rate-limits#rate-limits-in-headers
var rateLimitNames = []struct{ window, limit, remaining, reset string }{
	{"requests", "anthropic-ratelimit-requests-limit", "anthropic-ratelimit-requests-remaining", "anthropic-ratelimit-requests-reset"},
	{"tokens", "anthropic-ratelimit-tokens-limit", "anthropic-ratelimit-tokens-remaining", "anthropic-ratelimit-tokens-reset"},
	{"input_tokens", "anthropic-ratelimit-input-tokens-limit", "anthropic-ratelimit-input-tokens-remaining", "anthropic-ratelimit-input-tokens-reset"},
	{"output_tokens", "anthropic-ratelimit-output-tokens-limit", "anthropic-ratelimit-output-tokens-remaining", "anthropic-ratelimit-output-tokens-reset"},
	{"requests", "x-ratelimit-limit-requests", "x-ratelimit-remaining-requests", "x-ratelimit-reset-requests"},
	{"tokens", "x-ratelimit-limit-tokens", "x-ratelimit-remaining-tokens", "x-ratelimit-reset-tokens"},
}

// headerValue accepts exactly one short value; a repeated header is ambiguous.
func headerValue(h http.Header, name string) string {
	values := h.Values(name)
	if len(values) != 1 || len(values[0]) > maxHeaderLength {
		return ""
	}
	return strings.TrimSpace(values[0])
}

func boundedCount(raw string) *int64 {
	if raw == "" || strings.Trim(raw, "0123456789") != "" {
		return nil
	}
	value, err := strconv.ParseInt(raw, 10, 64)
	if err != nil || value > maxRateLimitValue {
		return nil
	}
	return &value
}

// resetTime reads Anthropic's RFC 3339 time or OpenAI's duration ("1s", "6m0s").
func resetTime(raw string, now time.Time) *string {
	if raw == "" {
		return nil
	}
	at, err := time.Parse(time.RFC3339, raw)
	if err != nil {
		wait, err := time.ParseDuration(raw)
		if err != nil || wait < 0 {
			return nil
		}
		at = now.Add(wait)
	}
	if at.Before(now.Add(-maxRateLimitHorizon)) || at.After(now.Add(maxRateLimitHorizon)) {
		return nil
	}
	value := at.UTC().Format(time.RFC3339)
	return &value
}

// retryAfterSeconds accepts both RFC 9110 forms, rounded up so a caller never retries early.
func retryAfterSeconds(raw string, now time.Time) (int64, bool) {
	if raw == "" {
		return 0, false
	}
	if value := boundedCount(raw); value != nil {
		return *value, *value <= int64(maxRetryAfter/time.Second)
	}
	at, err := http.ParseTime(raw)
	if err != nil || at.Before(now) || at.After(now.Add(maxRetryAfter)) {
		return 0, false
	}
	return int64(math.Ceil(at.Sub(now).Seconds())), true
}

func setRateLimitHeaders(out, upstream http.Header, now time.Time) {
	windows := map[string]rateLimitWindow{}
	for _, names := range rateLimitNames {
		window := rateLimitWindow{
			Limit:     boundedCount(headerValue(upstream, names.limit)),
			Remaining: boundedCount(headerValue(upstream, names.remaining)),
			ResetsAt:  resetTime(headerValue(upstream, names.reset), now),
		}
		if _, seen := windows[names.window]; !seen && (window.Limit != nil || window.Remaining != nil) {
			windows[names.window] = window
		}
	}
	if len(windows) > 0 {
		if encoded, err := json.Marshal(windows); err == nil {
			out.Set(RateLimitHeader, string(encoded))
		}
	}
	if seconds, ok := retryAfterSeconds(headerValue(upstream, "retry-after"), now); ok {
		out.Set(RetryAfterHeader, strconv.FormatInt(seconds, 10))
	}
}
