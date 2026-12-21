package server

import (
	"bytes"
	"context"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/accountpool"
	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/providers"
)

func TestAccountPoolAnthropicOAuth_SelectAndTestProbe(t *testing.T) {
	srv := newKeyAuthRouteServer(t)

	var (
		mu          sync.Mutex
		seenHeaders []http.Header
	)
	upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Path != "/v1/messages" {
			http.NotFound(w, r)
			return
		}
		mu.Lock()
		seenHeaders = append(seenHeaders, r.Header.Clone())
		mu.Unlock()

		w.Header().Set("Content-Type", "application/json")
		_, _ = w.Write([]byte(`{"id":"msg_pool","type":"message","model":"claude-sonnet-4-5","role":"assistant",` +
			`"content":[{"type":"text","text":"ok"}],"stop_reason":"end_turn",` +
			`"usage":{"input_tokens":10,"output_tokens":2}}`))
	}))
	defer upstream.Close()

	orgCache := providers.NewOrgProviderCache(map[string]config.ProviderConfig{
		"anthropic": {BaseURL: upstream.URL, APIFormat: "anthropic"},
	}, false)
	t.Cleanup(orgCache.EvictAll)
	srv.handlers.orgProviderCache = orgCache
	testAllowConfigBaseURLForOAuth = true
	t.Cleanup(func() { testAllowConfigBaseURLForOAuth = false })

	_, adminKey := srv.keyStore.Create("alice-admin", "alice", nil, nil, map[string]string{
		"org_id":  "org-ant-oauth",
		"user_id": "alice",
		"role":    "admin",
	})
	_, memberKey := srv.keyStore.Create("bob-member", "bob", nil, nil, map[string]string{
		"org_id":  "org-ant-oauth",
		"user_id": "bob",
	})
	if adminKey == "" || memberKey == "" {
		t.Fatal("failed to create test keys")
	}

	do := func(key, method, path, body string) *httptest.ResponseRecorder {
		req := httptest.NewRequest(method, path, bytes.NewBufferString(body))
		req.Header.Set("Authorization", "Bearer "+key)
		req.Header.Set("Content-Type", "application/json")
		w := httptest.NewRecorder()
		srv.httpServer.Handler.ServeHTTP(w, req)
		return w
	}

	for _, tc := range []struct {
		name      string
		scope     string
		createKey string
		probeKey  string
		caller    accountpool.Caller
		token     string
		model     string
	}{
		{
			name:      "workspace_pool",
			scope:     "workspace_pool",
			createKey: adminKey,
			probeKey:  memberKey,
			caller:    accountpool.Caller{WorkspaceID: "org-ant-oauth", UserID: "bob"},
			token:     "sk-ant-oat01-pool-secret",
			model:     "claude-sonnet-4-5",
		},
		{
			name:      "personal",
			scope:     "personal",
			createKey: memberKey,
			probeKey:  memberKey,
			caller:    accountpool.Caller{WorkspaceID: "org-ant-oauth", UserID: "bob"},
			token:     "sk-ant-oat01-personal-secret",
			model:     "claude-opus-4-1",
		},
	} {
		t.Run(tc.name, func(t *testing.T) {
			createBody := `{"provider":"anthropic","label":"Claude ` + tc.name + `","auth_type":"oauth2",` +
				`"scope":"` + tc.scope + `","oauth_access_token":"` + tc.token + `","models":["` + tc.model + `"]}`
			cw := do(tc.createKey, http.MethodPost, "/v1/account-pools", createBody)
			if cw.Code != http.StatusOK {
				t.Fatalf("create = %d; body=%s", cw.Code, cw.Body.String())
			}
			var created struct {
				ID string `json:"id"`
			}
			if err := json.Unmarshal(cw.Body.Bytes(), &created); err != nil || created.ID == "" {
				t.Fatalf("decode created: %v body=%s", err, cw.Body.String())
			}

			mu.Lock()
			seenHeaders = nil
			mu.Unlock()

			// 1. Direct selectAccountPoolProvider path.
			rc := &models.RequestContext{
				Request: &models.ChatCompletionRequest{
					Model:    tc.model,
					Messages: []models.Message{{Role: "user", Content: json.RawMessage(`"hi"`)}},
				},
			}
			p, upstreamModel, ok, err := srv.handlers.selectAccountPoolProvider(context.Background(), rc, tc.caller, "anthropic/"+tc.model, nil)
			if err != nil || !ok || p == nil || upstreamModel != tc.model {
				t.Fatalf("selectAccountPoolProvider ok=%v model=%q err=%v", ok, upstreamModel, err)
			}
			if _, err := p.ChatCompletion(context.Background(), rc.Request); err != nil {
				t.Fatalf("ChatCompletion via selected provider: %v", err)
			}

			// 2. POST /v1/account-pools/test path.
			tw := do(tc.probeKey, http.MethodPost, "/v1/account-pools/test",
				`{"model":"anthropic/`+tc.model+`","provider":"anthropic","account_id":"`+created.ID+`","prompt":"ping"}`)
			if tw.Code != http.StatusOK {
				t.Fatalf("test probe = %d; body=%s", tw.Code, tw.Body.String())
			}
			if strings.Contains(tw.Body.String(), tc.token) {
				t.Fatal("test probe leaked OAuth token")
			}

			mu.Lock()
			captured := append([]http.Header(nil), seenHeaders...)
			mu.Unlock()
			if len(captured) != 2 {
				t.Fatalf("expected 2 upstream calls (select + test), got %d", len(captured))
			}
			for i, h := range captured {
				if got := h.Get("Authorization"); got != "Bearer "+tc.token {
					t.Errorf("call %d: Authorization = %q, want Bearer %s", i, got, tc.token)
				}
				if got := h.Get("x-api-key"); got != "" {
					t.Errorf("call %d: x-api-key must be empty, got %q", i, got)
				}
				if got := h.Get("anthropic-beta"); got != accountpool.AnthropicOAuthBetaHeader {
					t.Errorf("call %d: anthropic-beta = %q, want %q", i, got, accountpool.AnthropicOAuthBetaHeader)
				}
				if ua := strings.ToLower(h.Get("User-Agent")); strings.Contains(ua, "claude-code/") {
					t.Errorf("call %d: unexpected fake claude-code User-Agent %q", i, ua)
				}
			}

			if tc.scope == "personal" {
				// Admin must not probe another user's personal Anthropic OAuth account.
				deny := do(adminKey, http.MethodPost, "/v1/account-pools/test",
					`{"model":"anthropic/`+tc.model+`","account_id":"`+created.ID+`","prompt":"ping"}`)
				if deny.Code != http.StatusConflict {
					t.Fatalf("foreign personal probe = %d, want 409; body=%s", deny.Code, deny.Body.String())
				}
			}
		})
	}
}
