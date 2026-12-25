package bifrost

import (
	"bytes"
	"encoding/json"
	"io"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
	"time"
)

func parsedLimits(t *testing.T, upstream map[string]string) (map[string]rateLimitWindow, string) {
	t.Helper()
	in, out := http.Header{}, http.Header{}
	for name, value := range upstream {
		in.Set(name, value)
	}
	setRateLimitHeaders(out, in, time.Date(2026, 12, 24, 0, 0, 0, 0, time.UTC))
	windows := map[string]rateLimitWindow{}
	if raw := out.Get(RateLimitHeader); raw != "" {
		if err := json.Unmarshal([]byte(raw), &windows); err != nil {
			t.Fatal(err)
		}
	}
	return windows, out.Get(RetryAfterHeader)
}

func TestRateLimitHeadersParseBothProviders(t *testing.T) {
	windows, retry := parsedLimits(t, map[string]string{
		"anthropic-ratelimit-requests-limit": "50", "anthropic-ratelimit-requests-remaining": "0",
		"anthropic-ratelimit-requests-reset":      "2026-12-24T00:01:00Z",
		"anthropic-ratelimit-input-tokens-limit":  "2000000",
		"anthropic-ratelimit-output-tokens-limit": "400000", "retry-after": "17",
	})
	if *windows["requests"].Limit != 50 || *windows["requests"].Remaining != 0 ||
		*windows["requests"].ResetsAt != "2026-12-24T00:01:00Z" || *windows["input_tokens"].Limit != 2000000 ||
		windows["input_tokens"].Remaining != nil || *windows["output_tokens"].Limit != 400000 || retry != "17" {
		t.Fatal(windows, retry)
	}
	windows, retry = parsedLimits(t, map[string]string{
		"x-ratelimit-limit-requests": "60", "x-ratelimit-remaining-requests": "59", "x-ratelimit-reset-requests": "1s",
		"x-ratelimit-limit-tokens": "150000", "x-ratelimit-reset-tokens": "6m0s",
		"retry-after": "Thu, 24 Dec 2026 00:00:30 GMT",
	})
	if *windows["requests"].ResetsAt != "2026-12-24T00:00:01Z" || *windows["tokens"].ResetsAt != "2026-12-24T00:06:00Z" || retry != "30" {
		t.Fatal(windows, retry)
	}
}

func TestRateLimitHeadersRejectHostileValues(t *testing.T) {
	for _, value := range []string{"-1", "1e9", "9999999999999999", "50 secret", "", strings.Repeat("9", 65), "0x10", "NaN"} {
		windows, retry := parsedLimits(t, map[string]string{"x-ratelimit-limit-requests": value, "retry-after": value})
		if len(windows) != 0 || retry != "" {
			t.Fatalf("%q accepted: %v %q", value, windows, retry)
		}
	}
	for _, value := range []string{"sk-secret", "-5s", "9000h", "1999-01-01T00:00:00Z", "9999-01-01T00:00:00Z"} {
		windows, _ := parsedLimits(t, map[string]string{"x-ratelimit-limit-requests": "5", "x-ratelimit-reset-requests": value})
		if windows["requests"].ResetsAt != nil {
			t.Fatalf("%q accepted", value)
		}
	}
	for _, value := range []string{"86401", "1.5", "Thu, 24 Dec 2020 00:00:30 GMT", "Thu, 24 Dec 2099 00:00:30 GMT"} {
		if _, retry := parsedLimits(t, map[string]string{"retry-after": value}); retry != "" {
			t.Fatalf("%q accepted", value)
		}
	}
	in, out := http.Header{}, http.Header{}
	in.Add("retry-after", "1")
	in.Add("retry-after", "2")
	setRateLimitHeaders(out, in, time.Now())
	if len(out) != 0 {
		t.Fatal("ambiguous header accepted")
	}
}

func TestOnlyAllowlistedRateLimitsCrossOnSuccessRejectionAndStream(t *testing.T) {
	for _, status := range []int{200, 429} {
		for _, stream := range []bool{false, true} {
			upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				for name, value := range map[string]string{
					"X-RateLimit-Limit-Requests": "60", "X-RateLimit-Remaining-Requests": "3", "Retry-After": "9",
					"OpenAI-Organization": "org-secret", "Set-Cookie": "a=org-secret", "X-Request-Id": "org-secret",
					"X-RateLimit-Limit-Project-Tokens": "7", RateLimitHeader: "org-secret", RetryAfterHeader: "org-secret",
				} {
					w.Header().Set(name, value)
				}
				if stream && status == 200 {
					w.Header().Set("Content-Type", "text/event-stream")
					_, _ = w.Write([]byte("data: [DONE]\n\n"))
					return
				}
				w.WriteHeader(status)
				_, _ = w.Write([]byte(`{"id":"x","choices":[{"message":{"role":"assistant","content":"hi"},"finish_reason":"stop"}],"error":null}`))
			}))
			_, runtime := runtimeFixture(t)
			envelope := chatEnvelope(upstream.URL)
			if stream {
				envelope.Body = json.RawMessage(`{"model":"compatible-model","messages":[{"role":"user","content":"hello"}],"stream":true}`)
			}
			encoded, _ := json.Marshal(envelope)
			request, _ := http.NewRequest("POST", runtime.URL+"/v1/execute", bytes.NewReader(encoded))
			request.Header.Set("Authorization", "Bearer private-test-token")
			response, err := http.DefaultClient.Do(request)
			if err != nil {
				t.Fatal(err)
			}
			_, _ = io.Copy(io.Discard, response.Body)
			_ = response.Body.Close()
			upstream.Close()
			if response.StatusCode != status || response.Header.Get(RateLimitHeader) != `{"requests":{"limit":60,"remaining":3,"resets_at":null}}` ||
				response.Header.Get(RetryAfterHeader) != "9" || response.Header.Get("Retry-After") != "" {
				t.Fatal(status, stream, response.StatusCode, response.Header)
			}
			for name, values := range response.Header {
				if strings.Contains(strings.Join(values, ""), "org-secret") || strings.HasPrefix(name, "X-Ratelimit") {
					t.Fatal("upstream header leaked", name)
				}
			}
		}
	}
}
