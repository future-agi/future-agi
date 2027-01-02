package server

import (
	"bytes"
	"encoding/json"
	"io"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync/atomic"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/accountpool"
	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/providers"
)

func TestRedTeamF2_AccountPoolTestLockedToHealthProbeAndRateLimited(t *testing.T) {
	srv := newKeyAuthRouteServer(t)

	var lastPrompt atomic.Value
	var lastMaxTokens atomic.Int32
	upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		raw, _ := io.ReadAll(r.Body)
		var body struct {
			Model     string `json:"model"`
			MaxTokens int    `json:"max_tokens"`
			Messages  []struct {
				Role    string `json:"role"`
				Content string `json:"content"`
			} `json:"messages"`
		}
		_ = json.Unmarshal(raw, &body)
		lastMaxTokens.Store(int32(body.MaxTokens))
		var joined strings.Builder
		for _, m := range body.Messages {
			joined.WriteString(m.Role + ":" + m.Content + "|")
		}
		lastPrompt.Store(joined.String())
		w.Header().Set("Content-Type", "application/json")
		_, _ = w.Write([]byte(`{"id":"chatcmpl-probe","object":"chat.completion","created":1,"model":"grok-4.5","choices":[{"index":0,"message":{"role":"assistant","content":"ok"},"finish_reason":"stop"}],"usage":{"prompt_tokens":8,"completion_tokens":1,"total_tokens":9}}`))
	}))
	defer upstream.Close()

	orgCache := providers.NewOrgProviderCache(map[string]config.ProviderConfig{
		"xai": {BaseURL: upstream.URL, APIFormat: "openai"},
	}, false)
	t.Cleanup(orgCache.EvictAll)
	srv.handlers.orgProviderCache = orgCache
	srv.handlers.allowConfigBaseURLForOAuth = true

	_, memberKey := srv.keyStore.Create("member-f2", "alice", []string{"grok-4.5"}, nil, map[string]string{
		"org_id":  "org-f2",
		"user_id": "alice",
	})
	_, restrictedKey := srv.keyStore.Create("restricted-f2", "bob", []string{"gpt-only-this"}, nil, map[string]string{
		"org_id":  "org-f2",
		"user_id": "bob",
	})

	do := func(key, method, path, body string) *httptest.ResponseRecorder {
		req := httptest.NewRequest(method, path, bytes.NewBufferString(body))
		req.Header.Set("Authorization", "Bearer "+key)
		req.Header.Set("Content-Type", "application/json")
		w := httptest.NewRecorder()
		srv.httpServer.Handler.ServeHTTP(w, req)
		return w
	}

	// Create alice's personal OAuth account.
	w := do(memberKey, http.MethodPost, "/v1/account-pools",
		`{"provider":"xai","label":"Probe Acct","auth_type":"oauth2","scope":"personal","oauth_access_token":"oa-probe-secret-12345","models":["grok-4.5"]}`)
	if w.Code != http.StatusOK {
		t.Fatalf("create account = %d; body=%s", w.Code, w.Body.String())
	}

	// 1. Oversized caller prompt (> 64 chars) is rejected with 400.
	longPrompt := strings.Repeat("write me a novel ", 20)
	w = do(memberKey, http.MethodPost, "/v1/account-pools/test",
		`{"model":"grok-4.5","prompt":"`+longPrompt+`"}`)
	if w.Code != http.StatusBadRequest {
		t.Fatalf("oversized prompt got HTTP %d, want 400; body=%s", w.Code, w.Body.String())
	}

	// 2. max_tokens > 16 is rejected with 400.
	w = do(memberKey, http.MethodPost, "/v1/account-pools/test",
		`{"model":"grok-4.5","prompt":"ping","max_tokens":512}`)
	if w.Code != http.StatusBadRequest {
		t.Fatalf("max_tokens=512 got HTTP %d, want 400; body=%s", w.Code, w.Body.String())
	}

	// 3. Restricted API key trying to probe a disallowed model is rejected with 403.
	w = do(restrictedKey, http.MethodPost, "/v1/account-pools/test",
		`{"model":"grok-4.5","prompt":"ping"}`)
	if w.Code != http.StatusForbidden {
		t.Fatalf("restricted key disallowed model got HTTP %d, want 403; body=%s", w.Code, w.Body.String())
	}

	// 4. Valid health probe NEVER forwards caller prompt text and caps max_tokens <= 16.
	w = do(memberKey, http.MethodPost, "/v1/account-pools/test",
		`{"model":"grok-4.5","prompt":"SECRET_CALLER_TEXT","system":"SECRET_SYS","max_tokens":12}`)
	if w.Code != http.StatusOK {
		t.Fatalf("valid health probe got HTTP %d, want 200; body=%s", w.Code, w.Body.String())
	}
	sentPrompt, _ := lastPrompt.Load().(string)
	if strings.Contains(sentPrompt, "SECRET_CALLER_TEXT") || strings.Contains(sentPrompt, "SECRET_SYS") {
		t.Fatalf("upstream received caller prompt text instead of fixed health probe: %q", sentPrompt)
	}
	if !strings.Contains(sentPrompt, poolTestProbePrompt) {
		t.Fatalf("upstream did not receive fixed health probe prompt; got %q", sentPrompt)
	}
	if got := lastMaxTokens.Load(); got <= 0 || got > poolTestMaxTokensCap {
		t.Fatalf("upstream max_tokens = %d, want 1..%d", got, poolTestMaxTokensCap)
	}

	// 5. Per-user rate limit triggers HTTP 429 with Retry-After header.
	got429 := false
	for i := 0; i < poolTestUserLimitPerWindow+5; i++ {
		resp := do(memberKey, http.MethodPost, "/v1/account-pools/test", `{"model":"grok-4.5"}`)
		if resp.Code == http.StatusTooManyRequests {
			if resp.Header().Get("Retry-After") == "" {
				t.Fatalf("429 response missing Retry-After header")
			}
			got429 = true
			break
		}
	}
	if !got429 {
		t.Fatalf("expected HTTP 429 rate limit after exceeding %d probes/min", poolTestUserLimitPerWindow)
	}
}

func TestRedTeamF3_InferenceTrafficFeedsPoolQuotaCapsAndCooldowns(t *testing.T) {
	srv := newKeyAuthRouteServer(t)

	var acct1Calls, acct2Calls atomic.Int32
	var force429Key atomic.Value
	force429Key.Store("")

	upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		authHdr := r.Header.Get("Authorization")
		if strings.Contains(authHdr, "oa-pool-acct1-secret") {
			acct1Calls.Add(1)
		} else if strings.Contains(authHdr, "oa-pool-acct2-secret") {
			acct2Calls.Add(1)
		}
		if badKey, _ := force429Key.Load().(string); badKey != "" && strings.Contains(authHdr, badKey) {
			w.Header().Set("Content-Type", "application/json")
			w.Header().Set("Retry-After", "30")
			w.WriteHeader(http.StatusTooManyRequests)
			_, _ = w.Write([]byte(`{"error":{"message":"rate limited","type":"rate_limit_error","code":"rate_limit_exceeded"}}`))
			return
		}
		w.Header().Set("Content-Type", "application/json")
		_, _ = w.Write([]byte(`{"id":"chatcmpl-f3","object":"chat.completion","created":1,"model":"grok-4.5",` +
			`"choices":[{"index":0,"message":{"role":"assistant","content":"ok"},"finish_reason":"stop"}],` +
			`"usage":{"prompt_tokens":400,"completion_tokens":200,"total_tokens":600}}`))
	}))
	defer upstream.Close()

	orgCache := providers.NewOrgProviderCache(map[string]config.ProviderConfig{
		"xai": {BaseURL: upstream.URL, APIFormat: "openai"},
	}, false)
	t.Cleanup(orgCache.EvictAll)
	srv.handlers.orgProviderCache = orgCache
	srv.handlers.allowConfigBaseURLForOAuth = true

	_, key := srv.keyStore.Create("f3-member", "alice", nil, nil, map[string]string{
		"org_id":  "org-f3",
		"user_id": "alice",
	})

	// Disable BYOK fallback so exhausted/capped pool returns 429 account_pool_exhausted.
	adminCaller := accountpool.Caller{WorkspaceID: "org-f3", UserID: "admin", IsAdmin: true}
	fallbackFalse := false
	priorityStrat := accountpool.StrategyPriorityFallback
	if _, err := srv.accountPoolMgr.UpdatePolicy(adminCaller, accountpool.UpdatePolicyRequest{
		FallbackToBYOK: &fallbackFalse,
		Strategy:       &priorityStrat,
	}); err != nil {
		t.Fatalf("UpdatePolicy: %v", err)
	}

	// Create primary account (priority 1, daily_token_cap 1000) and backup account (priority 2, daily_token_cap 600).
	acct1, err := srv.accountPoolMgr.CreateAccount(adminCaller, accountpool.CreateAccountRequest{
		Provider:         "xai",
		Label:            "Primary",
		AuthType:         accountpool.AuthTypeOAuth2,
		Scope:            accountpool.ScopeWorkspacePool,
		OAuthAccessToken: "oa-pool-acct1-secret",
		Models:           []string{"grok-4.5"},
		Priority:         1,
		DailyTokenCap:    1000,
	})
	if err != nil {
		t.Fatalf("CreateAccount acct1: %v", err)
	}
	acct2, err := srv.accountPoolMgr.CreateAccount(adminCaller, accountpool.CreateAccountRequest{
		Provider:         "xai",
		Label:            "Backup",
		AuthType:         accountpool.AuthTypeOAuth2,
		Scope:            accountpool.ScopeWorkspacePool,
		OAuthAccessToken: "oa-pool-acct2-secret",
		Models:           []string{"grok-4.5"},
		Priority:         2,
		DailyTokenCap:    600,
	})
	if err != nil {
		t.Fatalf("CreateAccount acct2: %v", err)
	}

	callChat := func() *httptest.ResponseRecorder {
		req := httptest.NewRequest(http.MethodPost, "/v1/chat/completions",
			strings.NewReader(`{"model":"grok-4.5","messages":[{"role":"user","content":"hi"}]}`))
		req.Header.Set("Authorization", "Bearer "+key)
		req.Header.Set("Content-Type", "application/json")
		w := httptest.NewRecorder()
		srv.httpServer.Handler.ServeHTTP(w, req)
		return w
	}

	// 1. Simulate upstream 429 on acct1 -> MUST rest the model on acct1, record
	//    the failover in HealthSummary, AND automatically fail over in-request to
	//    acct2 (returning 200 and consuming 600 tokens, capping acct2)!
	force429Key.Store("oa-pool-acct1-secret")
	w1 := callChat()
	if w1.Code != http.StatusOK {
		t.Fatalf("expected automatic in-request 429 failover from acct1 to acct2 (200), got %d; body=%s", w1.Code, w1.Body.String())
	}
	if acct1Calls.Load() != 1 || acct2Calls.Load() != 1 {
		t.Fatalf("expected acct1=1 and failover acct2=1, got acct1=%d acct2=%d", acct1Calls.Load(), acct2Calls.Load())
	}
	if !srv.accountPoolMgr.Quota().IsResting(acct1.ID, "grok-4.5") {
		t.Fatalf("the model on acct1 MUST be in cooldown after real inference 429")
	}
	health, err := srv.accountPoolMgr.HealthSummary(adminCaller)
	if err != nil {
		t.Fatalf("HealthSummary: %v", err)
	}
	if health.TotalFailovers < 1 || health.CoolingAccounts != 0 {
		t.Fatalf("expected HealthSummary to reflect the real-traffic 429 failover and no account that rests as a whole, got %+v", health)
	}
	force429Key.Store("")

	v2, err := srv.accountPoolMgr.GetAccount(adminCaller, acct2.ID)
	if err != nil {
		t.Fatalf("GetAccount acct2: %v", err)
	}
	if v2.Quota.DailyTokensUsed != 600 || v2.Status != accountpool.StatusCapped {
		t.Fatalf("acct2 expected daily_tokens_used=600 status=capped, got tokens=%d status=%s", v2.Quota.DailyTokensUsed, v2.Status)
	}

	// 2. Now acct1 is cooling AND acct2 is capped -> pool exhausted MUST block with 429 account_pool_exhausted!
	w3 := callChat()
	if w3.Code != http.StatusTooManyRequests || !strings.Contains(w3.Body.String(), "account_pool_exhausted") {
		t.Fatalf("expected 429 account_pool_exhausted when all accounts cooling/capped, got %d; body=%s", w3.Code, w3.Body.String())
	}
}
