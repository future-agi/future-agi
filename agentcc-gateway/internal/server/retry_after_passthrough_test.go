package server

import (
	"bytes"
	"net/http"
	"net/http/httptest"
	"testing"
	"time"

	authpkg "github.com/futureagi/agentcc-gateway/internal/auth"
	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
	authplugin "github.com/futureagi/agentcc-gateway/internal/plugins/auth"
	"github.com/futureagi/agentcc-gateway/internal/providers"
	"github.com/futureagi/agentcc-gateway/internal/providers/openai"
	"github.com/futureagi/agentcc-gateway/internal/routing"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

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

	openaiProv, err := openai.New("openai", config.ProviderConfig{
		APIKey:  "test-key",
		BaseURL: upstream.URL + "/v1",
		Models:  []string{"gpt-4o-mini", "dall-e-3"},
	})
	if err != nil {
		t.Fatalf("openai.New: %v", err)
	}
	reg, err := providers.NewRegistry(config.DefaultConfig())
	if err != nil {
		t.Fatalf("NewRegistry: %v", err)
	}
	reg.RegisterProvider("openai", openaiProv, []string{"gpt-4o-mini", "dall-e-3"})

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
