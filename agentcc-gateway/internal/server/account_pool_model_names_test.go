package server

import (
	"encoding/json"
	"io"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/accountpool"
	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/providers"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

// OpenRouter's router is "openrouter/auto" at OpenRouter itself. However the
// console or a caller names it, the account that lists it serves it under that
// id.
func TestOpenRouterAutoIsServedByItsAccount(t *testing.T) {
	g := newRestingGateway(t, &tenant.OrgConfig{})
	var mu sync.Mutex
	var sent []string
	upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		var body struct {
			Model string `json:"model"`
		}
		_ = json.NewDecoder(r.Body).Decode(&body)
		mu.Lock()
		sent = append(sent, body.Model)
		mu.Unlock()
		w.Header().Set("Content-Type", "application/json")
		_, _ = io.WriteString(w, `{"id":"c","object":"chat.completion","created":1,"model":"m","choices":[{"index":0,"message":{"role":"assistant","content":"ok"},"finish_reason":"stop"}],"usage":{"prompt_tokens":1,"completion_tokens":1,"total_tokens":2}}`)
	}))
	t.Cleanup(upstream.Close)
	cache := providers.NewOrgProviderCache(map[string]config.ProviderConfig{"openrouter": {BaseURL: upstream.URL, APIFormat: "openai"}}, false)
	t.Cleanup(cache.EvictAll)
	g.srv.handlers.orgProviderCache = cache
	g.connect(t, "alice", accountpool.ScopePersonal, func(r *accountpool.CreateAccountRequest) {
		r.Provider, r.Models = "openrouter", []string{"openrouter/auto", openRouterAccountModel}
	})
	key := g.key(t, "alice", nil, nil)

	for _, tc := range []struct{ path, model, want string }{
		{"/v1/account-pools/test", "pool:openrouter/auto", "openrouter/auto"},
		{"/v1/account-pools/test", "openrouter/auto", "openrouter/auto"},
		{"/v1/account-pools/test", "auto", "openrouter/auto"},
		{"/v1/account-pools/test", "openrouter/" + openRouterAccountModel, openRouterAccountModel},
		{"/v1/chat/completions", "openrouter/auto", "openrouter/auto"},
		{"/v1/chat/completions", openRouterAccountModel, openRouterAccountModel},
	} {
		body := restingChat(tc.model)
		if strings.HasSuffix(tc.path, "/test") {
			body = `{"provider":"openrouter","model":"` + tc.model + `","prompt":"ping"}`
		}
		mu.Lock()
		sent = nil
		mu.Unlock()
		w := g.post(key, tc.path, body)
		mu.Lock()
		if w.Code != http.StatusOK || len(sent) != 1 || sent[0] != tc.want {
			t.Errorf("%s %s: status %d, OpenRouter was asked for %q, want %q: %s", tc.path, tc.model, w.Code, sent, tc.want, w.Body.String())
		}
		mu.Unlock()
	}
}

// refusingTokenServer answers every token refresh as one of a revoked grant.
type refusingTokenServer struct{}

func (refusingTokenServer) RoundTrip(r *http.Request) (*http.Response, error) {
	return &http.Response{StatusCode: http.StatusBadRequest, Header: http.Header{"Content-Type": {"application/json"}},
		Body: io.NopCloser(strings.NewReader(`{"error":"invalid_grant"}`)), Request: r}, nil
}

// With fallback off, the very request that finds the refresh token dead is told
// to sign in again. It went on to the other providers, against the policy.
func TestDeadRefreshTokenKeepsTheFallbackPolicy(t *testing.T) {
	for name, fallback := range map[string]bool{"fallback off": false, "fallback on": true} {
		t.Run(name, func(t *testing.T) {
			g := newRestingGateway(t, &tenant.OrgConfig{})
			mgr, err := accountpool.NewManager(nil, nil, accountpool.NewOAuthManager(&http.Client{Transport: refusingTokenServer{}}), nil)
			if err != nil {
				t.Fatal(err)
			}
			t.Cleanup(mgr.Stop)
			g.srv.accountPoolMgr, g.srv.handlers.accountPoolMgr = mgr, mgr
			setPoolFallback(t, g, fallback)
			expired := time.Now().Add(-time.Minute)
			g.connect(t, "alice", accountpool.ScopePersonal, func(r *accountpool.CreateAccountRequest) {
				r.OAuthProvider, r.OAuthRefreshToken, r.TokenExpiresAt = "xai-oauth", "dead", &expired
			})
			key := g.key(t, "alice", nil, nil)
			first := g.post(key, "/v1/chat/completions", restingChat(restingModel))
			second := g.post(key, "/v1/chat/completions", restingChat(restingModel))
			if first.Code != second.Code || first.Code == http.StatusOK {
				t.Errorf("status = %d, then %d; want one refusal for both", first.Code, second.Code)
			}
			if !fallback && !strings.Contains(first.Body.String(), codeProviderAuthFailed) {
				t.Errorf("status = %d, want %s: %s", first.Code, codeProviderAuthFailed, first.Body.String())
			}
			if n := g.calls.Load(); n != 0 {
				t.Errorf("%d provider calls for an account that needs a sign-in", n)
			}
		})
	}
}
