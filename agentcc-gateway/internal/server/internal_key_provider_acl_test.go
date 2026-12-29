package server

import (
	"context"
	"encoding/json"
	"errors"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync/atomic"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/auth"
	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
	authplugin "github.com/futureagi/agentcc-gateway/internal/plugins/auth"
	"github.com/futureagi/agentcc-gateway/internal/providers"
)

func TestInternalKeyProviderListChatAndCompletions(t *testing.T) {
	var served atomic.Int64
	upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "application/json")
		switch r.URL.Path {
		case "/v1/completions":
			served.Add(1)
			_, _ = w.Write([]byte(`{"id":"cmpl-1","object":"text_completion","model":"gpt-3.5-turbo-instruct","choices":[{"index":0,"text":"ok","finish_reason":"stop"}],"usage":{"prompt_tokens":1,"completion_tokens":1,"total_tokens":2}}`))
		case "/v1/chat/completions":
			served.Add(1)
			_, _ = w.Write([]byte(`{"id":"chatcmpl-1","object":"chat.completion","model":"gpt-4o","choices":[{"index":0,"message":{"role":"assistant","content":"ok"},"finish_reason":"stop"}],"usage":{"prompt_tokens":1,"completion_tokens":1,"total_tokens":2}}`))
		default:
			_, _ = w.Write([]byte(`{"data":[]}`))
		}
	}))
	t.Cleanup(upstream.Close)

	cfg := config.DefaultConfig()
	cfg.Auth.Enabled = true
	org := map[string]string{"org_id": "org-internal-acl"}
	cfg.Auth.Keys = []config.AuthKeyConfig{
		{Name: "internal denied", Key: "sk-int-denied", KeyType: "internal", Metadata: org, Providers: []string{"other-provider"}},
		{Name: "internal allowed", Key: "sk-int-allowed", KeyType: "internal", Metadata: org, Providers: []string{"openai"}},
		{Name: "internal unrestricted", Key: "sk-int-unrestricted", KeyType: "internal", Metadata: org},
	}
	cfg.Providers = map[string]config.ProviderConfig{
		"openai": {BaseURL: upstream.URL, APIFormat: "openai", APIKey: "test-provider-key", Models: []string{"gpt-4o", "gpt-3.5-turbo-instruct"}},
	}
	registry, err := providers.NewRegistry(cfg)
	if err != nil {
		t.Fatal(err)
	}
	keys := auth.NewKeyStore(cfg.Auth)
	engine := pipeline.NewEngine(authplugin.New(keys, true))
	srv := New(cfg, "", registry, engine, keys, nil, nil, nil, testModelDBPtr(), nil, nil)
	srv.ready.Store(true)
	t.Cleanup(func() { srv.Shutdown(context.Background()) })

	routes := []struct {
		name string
		path string
		body string
	}{
		{"chat", "/v1/chat/completions", `{"model":"gpt-4o","messages":[{"role":"user","content":"hi"}]}`},
		{"completions", "/v1/completions", `{"model":"gpt-3.5-turbo-instruct","prompt":"hi"}`},
	}
	cases := []struct {
		name       string
		key        string
		wantStatus int
		wantCalls  int
	}{
		{"denied", "sk-int-denied", http.StatusForbidden, 0},
		{"allowed", "sk-int-allowed", http.StatusOK, 1},
		{"unrestricted", "sk-int-unrestricted", http.StatusOK, 1},
	}

	for _, route := range routes {
		for _, tc := range cases {
			t.Run(route.name+"/"+tc.name, func(t *testing.T) {
				req := httptest.NewRequest(http.MethodPost, route.path, strings.NewReader(route.body))
				req.Header.Set("Content-Type", "application/json")
				req.Header.Set("Authorization", "Bearer "+tc.key)
				w := httptest.NewRecorder()
				before := served.Load()
				srv.httpServer.Handler.ServeHTTP(w, req)
				calls := int(served.Load() - before)
				if w.Code != tc.wantStatus || calls != tc.wantCalls {
					t.Fatalf("status=%d calls=%d, want status=%d calls=%d: %s", w.Code, calls, tc.wantStatus, tc.wantCalls, w.Body.String())
				}
				if tc.wantStatus == http.StatusForbidden {
					var body struct {
						Error models.ErrorDetail `json:"error"`
					}
					if err := json.Unmarshal(w.Body.Bytes(), &body); err != nil {
						t.Fatal(err)
					}
					if body.Error.Message != "API key does not have access to provider: openai" {
						t.Errorf("error message = %q, want provider denial for openai", body.Error.Message)
					}
				}
			})
		}
	}
}

func TestInternalKeyProviderListDecisionsSpeechScheduledAndFailover(t *testing.T) {
	t.Run("decisions", func(t *testing.T) {
		for _, tc := range []struct {
			name     string
			meta     map[string]string
			wantDeny bool
		}{
			{"denied", map[string]string{"key_type": "internal", "auth_allowed_providers": "other"}, true},
			{"allowed", map[string]string{"key_type": "internal", "auth_allowed_providers": "openai"}, false},
			{"unrestricted", map[string]string{"key_type": "internal"}, false},
		} {
			t.Run(tc.name, func(t *testing.T) {
				rc := &models.RequestContext{Provider: "openai", Metadata: tc.meta}
				err := checkDecisionProviderACL(rc)
				if (err != nil) != tc.wantDeny {
					t.Fatalf("checkDecisionProviderACL = %v, wantDeny=%v", err, tc.wantDeny)
				}
				if err != nil {
					var apiErr *models.APIError
					if !errors.As(err, &apiErr) || apiErr.Status != http.StatusForbidden {
						t.Fatalf("got %v, want 403 APIError", err)
					}
				}
			})
		}
	})

	t.Run("speech", func(t *testing.T) {
		h := &Handlers{engine: pipeline.NewEngine()}
		for _, tc := range []struct {
			name     string
			meta     map[string]string
			wantDeny bool
		}{
			{"denied", map[string]string{"key_type": "internal", "auth_allowed_providers": "other"}, true},
			{"allowed", map[string]string{"key_type": "internal", "auth_allowed_providers": "deepgram"}, false},
			{"unrestricted", map[string]string{"key_type": "internal"}, false},
		} {
			t.Run(tc.name, func(t *testing.T) {
				rc := &models.RequestContext{Metadata: tc.meta}
				err := h.admitSpeechProvider(context.Background(), rc, nil, "deepgram")
				if (err != nil) != tc.wantDeny {
					t.Fatalf("admitSpeechProvider = %v, wantDeny=%v", err, tc.wantDeny)
				}
				if err != nil {
					var apiErr *models.APIError
					if !errors.As(err, &apiErr) || apiErr.Status != http.StatusForbidden {
						t.Fatalf("got %v, want 403 APIError", err)
					}
				}
			})
		}
	})

	t.Run("scheduled", func(t *testing.T) {
		for _, tc := range []struct {
			name      string
			providers []string
			wantDeny  bool
		}{
			{"denied", []string{"other"}, true},
			{"allowed", []string{"openai"}, false},
			{"unrestricted", nil, false},
		} {
			t.Run(tc.name, func(t *testing.T) {
				ks := auth.NewKeyStore(config.AuthConfig{
					Enabled: true,
					Keys: []config.AuthKeyConfig{
						{Name: "sched-" + tc.name, Key: "sk-sched-" + tc.name, KeyType: "internal", Providers: tc.providers},
					},
				})
				key := ks.Lookup("sk-sched-" + tc.name)
				ctx, ok := ks.BindScheduledKey(context.Background(), key.ScheduledIdentity())
				if !ok {
					t.Fatal("BindScheduledKey returned false")
				}
				rc := &models.RequestContext{
					Model:    "gpt-4o",
					Provider: "openai",
					Request:  &models.ChatCompletionRequest{Model: "gpt-4o"},
					Metadata: map[string]string{"key_type": "internal"},
				}
				err := scheduledScopeRefusal(ctx, rc)
				if (err != nil) != tc.wantDeny {
					t.Fatalf("scheduledScopeRefusal = %v, wantDeny=%v", err, tc.wantDeny)
				}
				if err != nil && err.Status != http.StatusForbidden {
					t.Fatalf("status=%d, want 403", err.Status)
				}
			})
		}
	})

	t.Run("failover", func(t *testing.T) {
		keys := auth.NewKeyStore(config.AuthConfig{
			Enabled: true,
			Keys: []config.AuthKeyConfig{
				{Name: "denied", Key: "sk-failover-denied", KeyType: "internal", Providers: []string{"other"}},
				{Name: "allowed", Key: "sk-failover-allowed", KeyType: "internal", Providers: []string{"openai"}},
				{Name: "unrestricted", Key: "sk-failover-unrestricted", KeyType: "internal"},
			},
		})
		h := &Handlers{keyStore: keys}
		for _, tc := range []struct {
			name      string
			key       string
			wantAllow bool
		}{
			{"denied", "sk-failover-denied", false},
			{"allowed", "sk-failover-allowed", true},
			{"unrestricted", "sk-failover-unrestricted", true},
		} {
			t.Run(tc.name, func(t *testing.T) {
				rc := &models.RequestContext{
					Metadata: map[string]string{
						"key_type":      "internal",
						"authorization": "Bearer " + tc.key,
					},
				}
				if got := h.requestedKeyProviderAllowed(rc, "openai"); got != tc.wantAllow {
					t.Fatalf("requestedKeyProviderAllowed = %v, want %v", got, tc.wantAllow)
				}
			})
		}
	})
}
