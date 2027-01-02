package server

import (
	"bytes"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
	"time"

	authpkg "github.com/futureagi/agentcc-gateway/internal/auth"
	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
	authplugin "github.com/futureagi/agentcc-gateway/internal/plugins/auth"
	"github.com/futureagi/agentcc-gateway/internal/providers"
	"github.com/futureagi/agentcc-gateway/internal/providers/openai"
	"github.com/futureagi/agentcc-gateway/internal/routing"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

func newRetryAfterTestHandler(t *testing.T, upstreamURL string) (*Handlers, string) {
	t.Helper()

	openaiProv, err := openai.New("openai", config.ProviderConfig{
		APIKey:  "test-key",
		BaseURL: upstreamURL + "/v1",
		Models:  []string{"gpt-4o-mini", "dall-e-3", "text-embedding-3-small"},
	})
	if err != nil {
		t.Fatalf("openai.New: %v", err)
	}
	t.Cleanup(func() { _ = openaiProv.Close() })

	reg, err := providers.NewRegistry(config.DefaultConfig())
	if err != nil {
		t.Fatalf("NewRegistry: %v", err)
	}
	reg.RegisterProvider("openai", openaiProv, []string{"gpt-4o-mini", "dall-e-3", "text-embedding-3-small"})

	keyStore := authpkg.NewKeyStore(config.AuthConfig{Enabled: true})
	k, rawKey := keyStore.Create("key-rl", "owner", nil, nil, map[string]string{"org_id": "org-rl"}, "off")
	if k == nil {
		t.Fatal("Create key failed")
	}
	k.KeyType = "internal"

	engine := pipeline.NewEngine(authplugin.New(keyStore, true))
	cbReg := routing.NewCircuitBreakerRegistry(config.CircuitBreakerConfig{}, nil)
	h := NewHandlers(
		reg,
		engine,
		1<<20,
		5*time.Second,
		10*time.Second,
		nil,
		nil,
		nil,
		routing.NewHealthMonitor(routing.NewLatencyTracker(0.2), cbReg),
		nil,
		nil,
		nil,
		nil,
		config.StreamingGuardrailConfig{},
		nil,
		tenant.NewStore(),
		nil,
		keyStore,
	)
	return h, rawKey
}

func TestHandler_PreservesUpstream429RetryAfterAcrossChatStreamAndImages(t *testing.T) {
	t.Parallel()

	const wantRetryAfter = "7"
	upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "application/json")
		w.Header().Set("Retry-After", wantRetryAfter)
		w.WriteHeader(http.StatusTooManyRequests)
		_, _ = w.Write([]byte(`{"error":{"message":"rate limited by upstream","type":"rate_limit_error","code":429}}`))
	}))
	defer upstream.Close()

	h, rawKey := newRetryAfterTestHandler(t, upstream.URL)

	cases := []struct {
		name    string
		path    string
		body    string
		handler http.HandlerFunc
	}{
		{
			name:    "chat_nonstream",
			path:    "/v1/chat/completions",
			body:    `{"model":"gpt-4o-mini","messages":[{"role":"user","content":"hi"}]}`,
			handler: h.ChatCompletion,
		},
		{
			name:    "chat_stream",
			path:    "/v1/chat/completions",
			body:    `{"model":"gpt-4o-mini","stream":true,"messages":[{"role":"user","content":"hi"}]}`,
			handler: h.ChatCompletion,
		},
		{
			name:    "images",
			path:    "/v1/images/generations",
			body:    `{"model":"dall-e-3","prompt":"a blue square"}`,
			handler: h.CreateImage,
		},
		{
			name:    "embeddings",
			path:    "/v1/embeddings",
			body:    `{"model":"text-embedding-3-small","input":"hello"}`,
			handler: h.CreateEmbedding,
		},
		{
			name:    "anthropic_messages",
			path:    "/v1/messages",
			body:    `{"model":"gpt-4o-mini","max_tokens":16,"messages":[{"role":"user","content":"hi"}]}`,
			handler: h.AnthropicMessages,
		},
	}

	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			req := httptest.NewRequest(http.MethodPost, tc.path, bytes.NewBufferString(tc.body))
			req.Header.Set("Content-Type", "application/json")
			req.Header.Set("Authorization", "Bearer "+rawKey)
			rec := httptest.NewRecorder()
			tc.handler(rec, req)

			if rec.Code != http.StatusTooManyRequests {
				t.Fatalf("%s: status = %d, want 429; body = %s", tc.name, rec.Code, rec.Body.String())
			}
			if got := rec.Header().Get("Retry-After"); got != wantRetryAfter {
				t.Fatalf("%s: Retry-After = %q, want %q", tc.name, got, wantRetryAfter)
			}
		})
	}
}

func TestHandler_PreservesUpstream400And429RetryAfterVariants(t *testing.T) {
	t.Parallel()

	httpDate := time.Date(2026, 12, 20, 12, 0, 0, 0, time.UTC).Format(http.TimeFormat)

	tests := []struct {
		name           string
		upstreamStatus int
		upstreamRetry  string
		upstreamBody   string
		wantStatus     int
		wantRetryAfter string
	}{
		{
			name:           "json_400_with_numeric_code",
			upstreamStatus: http.StatusBadRequest,
			upstreamBody:   `{"error":{"message":"invalid model parameter","code":400}}`,
			wantStatus:     http.StatusBadRequest,
			wantRetryAfter: "",
		},
		{
			name:           "json_400_with_string_code",
			upstreamStatus: http.StatusBadRequest,
			upstreamBody:   `{"error":{"message":"max_tokens exceeded","type":"invalid_request_error","code":"context_length_exceeded"}}`,
			wantStatus:     http.StatusBadRequest,
			wantRetryAfter: "",
		},
		{
			name:           "json_429_preserves_http_date_retry_after",
			upstreamStatus: http.StatusTooManyRequests,
			upstreamRetry:  httpDate,
			upstreamBody:   `{"error":{"message":"rate limited","type":"rate_limit_error","code":"rate_limit_exceeded"}}`,
			wantStatus:     http.StatusTooManyRequests,
			wantRetryAfter: httpDate,
		},
		{
			name:           "json_429_drops_invalid_retry_after",
			upstreamStatus: http.StatusTooManyRequests,
			upstreamRetry:  "not-a-valid-delay",
			upstreamBody:   `{"error":{"message":"rate limited","type":"rate_limit_error"}}`,
			wantStatus:     http.StatusTooManyRequests,
			wantRetryAfter: "",
		},
		{
			name:           "upstream_500_maps_to_502",
			upstreamStatus: http.StatusInternalServerError,
			upstreamBody:   `{"error":{"message":"internal failure"}}`,
			wantStatus:     http.StatusBadGateway,
			wantRetryAfter: "",
		},
	}

	for _, tc := range tests {
		t.Run(tc.name, func(t *testing.T) {
			t.Parallel()

			upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				w.Header().Set("Content-Type", "application/json")
				if tc.upstreamRetry != "" {
					w.Header().Set("Retry-After", tc.upstreamRetry)
				}
				w.WriteHeader(tc.upstreamStatus)
				_, _ = w.Write([]byte(tc.upstreamBody))
			}))
			defer upstream.Close()

			h, rawKey := newRetryAfterTestHandler(t, upstream.URL)

			for _, stream := range []bool{false, true} {
				body := `{"model":"gpt-4o-mini","messages":[{"role":"user","content":"hi"}]}`
				if stream {
					body = `{"model":"gpt-4o-mini","stream":true,"messages":[{"role":"user","content":"hi"}]}`
				}
				req := httptest.NewRequest(http.MethodPost, "/v1/chat/completions", bytes.NewBufferString(body))
				req.Header.Set("Content-Type", "application/json")
				req.Header.Set("Authorization", "Bearer "+rawKey)
				rec := httptest.NewRecorder()
				h.ChatCompletion(rec, req)

				if rec.Code != tc.wantStatus {
					t.Fatalf("stream=%v: status = %d, want %d; body = %s", stream, rec.Code, tc.wantStatus, rec.Body.String())
				}
				if got := rec.Header().Get("Retry-After"); got != tc.wantRetryAfter {
					t.Fatalf("stream=%v: Retry-After = %q, want %q", stream, got, tc.wantRetryAfter)
				}
			}
		})
	}
}

func TestAttributeProviderFailure_SanitizesRetryAfterAndAuthStripsIt(t *testing.T) {
	t.Parallel()

	httpDate := time.Date(2026, 12, 20, 12, 0, 0, 0, time.UTC).Format(http.TimeFormat)

	t.Run("sanitize_retry_after_values", func(t *testing.T) {
		cases := []struct {
			in   string
			want string
		}{
			{"0", "0"},
			{"7", "7"},
			{" 30 ", "30"},
			{httpDate, httpDate},
			{"", ""},
			{"-1", ""},
			{"+5", ""},
			{"soon", ""},
			{"7\r\nX-Injected: evil", ""},
			{"sk-live-secret-token", ""},
			{strings.Repeat("9", 80), ""},
		}
		for _, tc := range cases {
			e := &models.APIError{
				Status:         http.StatusTooManyRequests,
				ProviderStatus: http.StatusTooManyRequests,
				UpstreamStatus: http.StatusTooManyRequests,
				Type:           models.ErrTypeRateLimit,
				Code:           "rate_limit_exceeded",
				Message:        "slow down",
				RetryAfter:     tc.in,
			}
			got := attributeProviderFailure(e, "openai", credentialOrg)
			if got.Status != http.StatusTooManyRequests {
				t.Fatalf("in=%q: status = %d, want 429", tc.in, got.Status)
			}
			if got.RetryAfter != tc.want {
				t.Errorf("in=%q: RetryAfter = %q, want %q", tc.in, got.RetryAfter, tc.want)
			}
		}
	})

	t.Run("auth_401_and_403_drop_retry_after_and_stay_502", func(t *testing.T) {
		for _, code := range []int{http.StatusUnauthorized, http.StatusForbidden} {
			e := &models.APIError{
				Status:         code,
				ProviderStatus: code,
				UpstreamStatus: code,
				Type:           models.ErrTypeAuthentication,
				Code:           "invalid_api_key",
				Message:        "bad key",
				RetryAfter:     "10",
			}
			got := attributeProviderFailure(e, "openai", credentialOrg)
			if got.Status != http.StatusBadGateway || got.Code != codeProviderAuthFailed {
				t.Fatalf("status %d: got (%d, %q), want (502, %q)", code, got.Status, got.Code, codeProviderAuthFailed)
			}
			if got.RetryAfter != "" {
				t.Errorf("status %d: RetryAfter = %q, want empty on provider_auth_failed", code, got.RetryAfter)
			}
		}
	})

	t.Run("structured_4xx_status_preserved_not_502", func(t *testing.T) {
		for _, status := range []int{http.StatusBadRequest, http.StatusNotFound, http.StatusUnprocessableEntity, http.StatusTooManyRequests} {
			e := &models.APIError{
				Status:         status,
				ProviderStatus: status,
				UpstreamStatus: status,
				Type:           models.ErrTypeInvalidRequest,
				Code:           "upstream_rejected",
				Message:        "rejected by upstream",
			}
			if status == http.StatusTooManyRequests {
				e.Type = models.ErrTypeRateLimit
				e.RetryAfter = "9"
			}
			got := attributeProviderFailure(e, "openai", credentialOrg)
			if got.Status != status {
				t.Errorf("status %d: got HTTP %d, want %d", status, got.Status, status)
			}
			if status == http.StatusTooManyRequests && got.RetryAfter != "9" {
				t.Errorf("429: RetryAfter = %q, want 9", got.RetryAfter)
			}
		}
	})

	t.Run("gateway_retry_after_sec_precedence_preserved", func(t *testing.T) {
		e := &models.APIError{
			Status:         http.StatusServiceUnavailable,
			ProviderStatus: http.StatusServiceUnavailable,
			UpstreamStatus: http.StatusServiceUnavailable,
			Type:           models.ErrTypeUpstream,
			Code:           "provider_overloaded",
			Message:        "overloaded",
			RetryAfter:     "3",
			RetryAfterSec:  30,
		}
		got := attributeProviderFailure(e, "openai", credentialOrg)
		rec := httptest.NewRecorder()
		models.WriteError(rec, got)
		if rec.Header().Get("Retry-After") != "30" {
			t.Fatalf("Retry-After = %q, want 30 (gateway RetryAfterSec precedence)", rec.Header().Get("Retry-After"))
		}
	})
}
