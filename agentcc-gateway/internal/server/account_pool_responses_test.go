package server

import (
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

type responsesAccountUpstream struct {
	limitToken string
	mu         sync.Mutex
	calls      []string
}

func (u *responsesAccountUpstream) ServeHTTP(w http.ResponseWriter, r *http.Request) {
	body, _ := io.ReadAll(r.Body)
	token := strings.TrimPrefix(r.Header.Get("Authorization"), "Bearer ")
	u.mu.Lock()
	u.calls = append(u.calls, token)
	u.mu.Unlock()

	if token == u.limitToken {
		w.Header().Set("Content-Type", "application/json")
		w.Header().Set("Retry-After", "120")
		w.WriteHeader(http.StatusTooManyRequests)
		_, _ = io.WriteString(w, `{"error":{"type":"rate_limit_error","code":"rate_limit_exceeded","message":"rate limited"}}`)
		return
	}

	if strings.Contains(string(body), `"stream":true`) {
		w.Header().Set("Content-Type", "text/event-stream")
		_, _ = io.WriteString(w, "event: response.completed\n"+
			`data: {"type":"response.completed","response":{"id":"resp_1","object":"response","status":"completed","model":"gpt-4o-mini","output":[{"type":"message","role":"assistant","content":[{"type":"output_text","text":"ok"}]}],"usage":{"input_tokens":3,"output_tokens":2,"total_tokens":5}}}`+"\n\n")
		return
	}

	w.Header().Set("Content-Type", "application/json")
	_, _ = io.WriteString(w, `{"id":"resp_1","object":"response","status":"completed","model":"gpt-4o-mini","output":[{"type":"message","role":"assistant","content":[{"type":"output_text","text":"ok"}]}],"usage":{"input_tokens":3,"output_tokens":2,"total_tokens":5}}`)
}

func TestResponsesUsesConnectedAccount(t *testing.T) {
	const model = "gpt-4o-mini"
	for _, tc := range []struct {
		name string
		body string
	}{
		{name: "non_stream", body: `{"model":"` + model + `","input":"hi"}`},
		{name: "stream", body: `{"model":"` + model + `","input":"hi","stream":true}`},
	} {
		t.Run(tc.name, func(t *testing.T) {
			g := newRestingGateway(t, &tenant.OrgConfig{})
			up := &responsesAccountUpstream{}
			upstream := httptest.NewServer(up)
			t.Cleanup(upstream.Close)

			cache := providers.NewOrgProviderCache(map[string]config.ProviderConfig{
				"openai": {BaseURL: upstream.URL, APIFormat: "openai"},
			}, false)
			t.Cleanup(cache.EvictAll)
			g.srv.handlers.orgProviderCache = cache

			g.connect(t, "admin", accountpool.ScopeWorkspacePool, func(r *accountpool.CreateAccountRequest) {
				r.Provider = "openai"
				r.OAuthAccessToken = "oa-responses-1"
				r.Models = []string{model}
			})

			key := g.key(t, "alice", nil, nil)
			rec := g.post(key, "/v1/responses", tc.body)
			if rec.Code != http.StatusOK {
				t.Fatalf("status = %d, want 200; body=%s", rec.Code, rec.Body.String())
			}
			if got := strings.Join(up.calls, " "); got != "oa-responses-1" {
				t.Fatalf("upstream calls = %q, want %q", got, "oa-responses-1")
			}
		})
	}
}

func TestResponsesRateLimitRestsModelAndPointsToNextAccount(t *testing.T) {
	const model = "gpt-4o-mini"
	for _, tc := range []struct {
		name string
		body string
	}{
		{name: "non_stream", body: `{"model":"` + model + `","input":"hi"}`},
		{name: "stream", body: `{"model":"` + model + `","input":"hi","stream":true}`},
	} {
		t.Run(tc.name, func(t *testing.T) {
			g := newRestingGateway(t, &tenant.OrgConfig{})
			up := &responsesAccountUpstream{limitToken: "oa-one"}
			upstream := httptest.NewServer(up)
			t.Cleanup(upstream.Close)

			cache := providers.NewOrgProviderCache(map[string]config.ProviderConfig{
				"openai": {BaseURL: upstream.URL, APIFormat: "openai"},
			}, false)
			t.Cleanup(cache.EvictAll)
			g.srv.handlers.orgProviderCache = cache

			strategy := accountpool.StrategyPriorityFallback
			if _, err := g.srv.accountPoolMgr.UpdatePolicy(
				accountpool.Caller{WorkspaceID: "org-m", UserID: "admin", IsAdmin: true},
				accountpool.UpdatePolicyRequest{Strategy: &strategy},
			); err != nil {
				t.Fatal(err)
			}

			var ids []string
			for i, token := range []string{"oa-one", "oa-two"} {
				ids = append(ids, g.connect(t, "admin", accountpool.ScopeWorkspacePool, func(r *accountpool.CreateAccountRequest) {
					r.Provider = "openai"
					r.OAuthAccessToken = token
					r.Priority = i + 1
					r.Models = []string{model}
				}))
			}

			key := g.key(t, "alice", nil, nil)
			g.wantResting(t, g.post(key, "/v1/responses", tc.body), 1, 1)
			if !g.srv.accountPoolMgr.Quota().IsResting(ids[0], model) {
				t.Fatal("first account model was not rested after 429 on /v1/responses")
			}

			rec := g.post(key, "/v1/responses", tc.body)
			if rec.Code != http.StatusOK {
				t.Fatalf("second request status = %d, want 200; body=%s", rec.Code, rec.Body.String())
			}
			if got := strings.Join(up.calls, " "); got != "oa-one oa-two" {
				t.Fatalf("upstream calls = %q, want %q", got, "oa-one oa-two")
			}
		})
	}
}

func TestResponsesRestingAccountHonorsFallbackOff(t *testing.T) {
	const model = "gpt-4o-mini"
	g := newRestingGateway(t, &tenant.OrgConfig{})
	up := &responsesAccountUpstream{}
	upstream := httptest.NewServer(up)
	t.Cleanup(upstream.Close)

	cache := providers.NewOrgProviderCache(map[string]config.ProviderConfig{
		"openai": {BaseURL: upstream.URL, APIFormat: "openai"},
	}, false)
	t.Cleanup(cache.EvictAll)
	g.srv.handlers.orgProviderCache = cache

	fallbackOff := false
	if _, err := g.srv.accountPoolMgr.UpdatePolicy(
		accountpool.Caller{WorkspaceID: "org-m", UserID: "admin", IsAdmin: true},
		accountpool.UpdatePolicyRequest{FallbackToBYOK: &fallbackOff},
	); err != nil {
		t.Fatal(err)
	}

	acctID := g.connect(t, "admin", accountpool.ScopeWorkspacePool, func(r *accountpool.CreateAccountRequest) {
		r.Provider = "openai"
		r.OAuthAccessToken = "oa-resting"
		r.Models = []string{model}
	})
	g.rest(acctID, 2*time.Minute)

	key := g.key(t, "alice", nil, nil)
	rec := g.post(key, "/v1/responses", `{"model":"`+model+`","input":"hi"}`)
	g.wantResting(t, rec, 60, 120)
	if !strings.Contains(rec.Body.String(), codeAccountPoolExhausted) {
		t.Fatalf("body = %s, want code %q", rec.Body.String(), codeAccountPoolExhausted)
	}
}
