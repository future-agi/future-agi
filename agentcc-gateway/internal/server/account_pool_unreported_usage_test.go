package server

import (
	"context"
	"encoding/json"
	"io"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/accountpool"
	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/providers"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

// An answer of a connected account that does not say what it used counts at
// what the request reserved. Usage that is reported counts as reported, and a
// request that the account did not serve counts nothing.
func TestAccountPoolOutcomeCountsTheEstimateForUnreportedUsage(t *testing.T) {
	const reservedTokens, reservedUSD = 300, 2.5
	cost := 0.5
	answered := func(u *models.Usage) func(*models.RequestContext) {
		return func(rc *models.RequestContext) { rc.Response = &models.ChatCompletionResponse{Usage: u} }
	}
	for _, tc := range []struct {
		name       string
		edit       func(*models.RequestContext)
		status     int
		err        error
		wantTokens int64
		wantUSD    float64
	}{
		{name: "no response", wantTokens: reservedTokens, wantUSD: reservedUSD},
		{name: "no response, status 200", status: http.StatusOK, wantTokens: reservedTokens, wantUSD: reservedUSD},
		{name: "no usage", edit: answered(nil), wantTokens: reservedTokens, wantUSD: reservedUSD},
		{name: "no usage, status 200", edit: answered(nil), status: http.StatusOK, wantTokens: reservedTokens, wantUSD: reservedUSD},
		{name: "empty usage", edit: answered(&models.Usage{}), wantTokens: reservedTokens, wantUSD: reservedUSD},
		{name: "usage with a cost only", edit: answered(&models.Usage{Cost: &cost}), wantTokens: reservedTokens, wantUSD: cost},
		{name: "reported usage", edit: answered(&models.Usage{PromptTokens: 40, CompletionTokens: 60, TotalTokens: 100, Cost: &cost}), wantTokens: 100, wantUSD: cost},
		{name: "redirect", status: http.StatusFound},
		{name: "status 400", status: http.StatusBadRequest},
		{name: "status 500", status: http.StatusInternalServerError},
		{name: "upstream error", err: providerStatusError(http.StatusBadGateway)},
		{name: "upstream error with an answer", edit: answered(nil), err: providerStatusError(http.StatusBadGateway)},
		{name: "recorded failure", edit: func(rc *models.RequestContext) { rc.AddError(providerStatusError(http.StatusBadGateway)) }},
		{name: "answered by a plugin", edit: func(rc *models.RequestContext) { rc.Flags.ShortCircuited = true }},
		{name: "cache hit", edit: func(rc *models.RequestContext) { rc.Flags.CacheHit = true }},
		{name: "token count", edit: func(rc *models.RequestContext) { rc.EndpointType = "genai_count_tokens" }},
		{name: "served by a fallback provider", edit: func(rc *models.RequestContext) {
			rc.ServedBy = &scriptedChatProvider{id: "anthropic"}
		}},
	} {
		t.Run(tc.name, func(t *testing.T) {
			h, mgr, acct := newAccountPoolQuotaHandlers(t)
			quota := mgr.Quota()
			id, ok := quota.Reserve(acct, reservedTokens, reservedUSD)
			if !ok || id == "" {
				t.Fatalf("reserve: ok=%v id=%q", ok, id)
			}
			rc := pooledRC(acct.ID, id)
			if tc.edit != nil {
				tc.edit(rc)
			}
			h.recordAccountPoolStatusOutcome(context.Background(), rc, tc.status, tc.err)
			// Every route also releases when it returns.
			h.releaseAccountPoolReservation(rc)

			used := quota.Snapshot(acct)
			if used.DailyTokensUsed != tc.wantTokens || used.MonthlyUSDUsed != tc.wantUSD {
				t.Fatalf("used %d tokens and $%v, want %d and $%v", used.DailyTokensUsed, used.MonthlyUSDUsed, tc.wantTokens, tc.wantUSD)
			}
			if got := quota.ReservationAccount(id); got != "" {
				t.Fatalf("the reservation is still held on %q", got)
			}
			// Only what was counted is left of the reservation: the rest of the cap is free.
			if _, ok := quota.Reserve(acct, acct.DailyTokenCap-tc.wantTokens-1, 0); !ok {
				t.Fatalf("the account has no room after the call")
			}
			if _, ok := quota.Reserve(acct, 1, 0); !ok {
				t.Fatalf("the call still holds a part of the cap")
			}
		})
	}
}

// The account shows the status its upstream answered with, and 200 for a
// success that came without one. A redirect counts nothing, and recording it
// releases the reservation.
func TestAccountPoolOutcomeObservesTheUpstreamStatus(t *testing.T) {
	const reservedTokens, reservedUSD = 300, 2.5
	for _, tc := range []struct {
		name       string
		status     int
		wantStatus int
		wantTokens int64
		wantUSD    float64
	}{
		{name: "no status", wantStatus: http.StatusOK, wantTokens: reservedTokens, wantUSD: reservedUSD},
		{name: "ok", status: http.StatusOK, wantStatus: http.StatusOK, wantTokens: reservedTokens, wantUSD: reservedUSD},
		{name: "accepted", status: http.StatusAccepted, wantStatus: http.StatusAccepted, wantTokens: reservedTokens, wantUSD: reservedUSD},
		{name: "found", status: http.StatusFound, wantStatus: http.StatusFound},
		{name: "not modified", status: http.StatusNotModified, wantStatus: http.StatusNotModified},
		{name: "temporary redirect", status: http.StatusTemporaryRedirect, wantStatus: http.StatusTemporaryRedirect},
	} {
		t.Run(tc.name, func(t *testing.T) {
			h, mgr, acct := newAccountPoolQuotaHandlers(t)
			quota := mgr.Quota()
			id, ok := quota.Reserve(acct, reservedTokens, reservedUSD)
			if !ok || id == "" {
				t.Fatalf("reserve: ok=%v id=%q", ok, id)
			}
			h.recordAccountPoolStatusOutcome(context.Background(), pooledRC(acct.ID, id), tc.status, nil)

			got := quota.Snapshot(acct)
			if got.LastStatusCode != tc.wantStatus || got.TotalRequests != 1 {
				t.Fatalf("observed status %d over %d requests, want %d over 1", got.LastStatusCode, got.TotalRequests, tc.wantStatus)
			}
			if got.DailyTokensUsed != tc.wantTokens || got.MonthlyUSDUsed != tc.wantUSD {
				t.Fatalf("used %d tokens and $%v, want %d and $%v", got.DailyTokensUsed, got.MonthlyUSDUsed, tc.wantTokens, tc.wantUSD)
			}
			if held := quota.ReservationAccount(id); held != "" {
				t.Fatalf("the reservation is still held on %q", held)
			}
		})
	}
}

// Calls whose answers have no usage add up to the monthly spend cap.
func TestAccountPoolMonthlyCapCountsAnswersWithoutUsage(t *testing.T) {
	const model = "gpt-5.3-codex"
	srv := newKeyAuthRouteServer(t)
	srv.handlers.modelDB, _ = newReservationModelDB(model, 8192, 1e-6, 1e-3)
	admin := accountpool.Caller{WorkspaceID: "org-no-usage", UserID: "admin", IsAdmin: true}
	if _, err := srv.accountPoolMgr.CreateAccount(admin, accountpool.CreateAccountRequest{
		Provider:         "openai",
		Label:            "Primary",
		AuthType:         accountpool.AuthTypeOAuth2,
		Scope:            accountpool.ScopeWorkspacePool,
		OAuthAccessToken: "oa-no-usage-secret",
		Models:           []string{model},
		MonthlyUSDCap:    2.5,
	}); err != nil {
		t.Fatalf("CreateAccount: %v", err)
	}

	caller := accountpool.Caller{WorkspaceID: "org-no-usage", UserID: "alice", KeyID: "key-1"}
	// Each call reserves a little over $1 for its 1,000 output tokens.
	maxTokens := 1000
	for i := 1; i <= 4; i++ {
		rc := &models.RequestContext{Request: &models.ChatCompletionRequest{
			Model:     model,
			Messages:  []models.Message{{Role: "user", Content: json.RawMessage(`"hi"`)}},
			MaxTokens: &maxTokens,
		}}
		p, _, ok, err := srv.handlers.selectAccountPoolProvider(t.Context(), rc, caller, model, nil, nil)
		if want := i <= 3; ok != want {
			t.Fatalf("call %d: served by the account = %v, want %v (err=%v)", i, ok, want, err)
		}
		if !ok {
			return
		}
		noteAccountPoolAttempt(rc, p)
		rc.Response = &models.ChatCompletionResponse{}
		srv.handlers.recordAccountPoolOutcome(t.Context(), rc, nil)
	}
}

// Through the chat route: once a call without reported usage has used up the
// daily token cap, the next one is refused before it reaches the account.
func TestChatWithoutUsageCountsTowardsTheDailyTokenCap(t *testing.T) {
	for _, tc := range []struct{ name, body string }{
		{"whole", restingChat(restingModel)},
		{"stream", strings.Replace(restingChat(restingModel), "{", `{"stream":true,`, 1)},
	} {
		t.Run(tc.name, func(t *testing.T) {
			g := newRestingGateway(t, &tenant.OrgConfig{})
			upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				g.calls.Add(1)
				body, _ := io.ReadAll(r.Body)
				if strings.Contains(string(body), `"stream":true`) {
					w.Header().Set("Content-Type", "text/event-stream")
					_, _ = io.WriteString(w, `data: {"id":"c","object":"chat.completion.chunk","created":1,"model":"grok-4.5","choices":[{"index":0,"delta":{"role":"assistant","content":"an answer that is long enough to fill the cap"},"finish_reason":"stop"}]}`+"\n\ndata: [DONE]\n\n")
					return
				}
				w.Header().Set("Content-Type", "application/json")
				_, _ = io.WriteString(w, `{"id":"c","object":"chat.completion","created":1,"model":"grok-4.5","choices":[{"index":0,"message":{"role":"assistant","content":"ok"},"finish_reason":"stop"}]}`)
			}))
			t.Cleanup(upstream.Close)
			cache := providers.NewOrgProviderCache(map[string]config.ProviderConfig{
				"xai": {BaseURL: upstream.URL, APIFormat: "openai"},
			}, false)
			t.Cleanup(cache.EvictAll)
			g.srv.handlers.orgProviderCache = cache

			// The request's own output limit is 8 tokens.
			const dailyCap = 8
			id := g.connect(t, "admin", accountpool.ScopeWorkspacePool, func(r *accountpool.CreateAccountRequest) { r.DailyTokenCap = dailyCap })
			key := g.key(t, "alice", nil, nil)

			if w := g.post(key, "/v1/chat/completions", tc.body); w.Code != http.StatusOK {
				t.Fatalf("first call = %d, want 200; body=%s", w.Code, w.Body.String())
			}
			used := g.srv.accountPoolMgr.Quota().Snapshot(&accountpool.Account{ID: id, DailyTokenCap: dailyCap}).DailyTokensUsed
			if used < dailyCap {
				t.Fatalf("daily_tokens_used = %d after an answer without usage, want at least %d", used, dailyCap)
			}
			w := g.post(key, "/v1/chat/completions", tc.body)
			if w.Code != http.StatusTooManyRequests || !strings.Contains(w.Body.String(), "daily token cap") {
				t.Fatalf("second call = %d, want a 429 that names the daily token cap; body=%s", w.Code, w.Body.String())
			}
			if calls := g.calls.Load(); calls != 1 {
				t.Fatalf("the account got %d calls, want 1", calls)
			}
		})
	}
}
