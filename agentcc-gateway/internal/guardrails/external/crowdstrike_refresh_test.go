package external

import (
	"context"
	"encoding/json"
	"errors"
	"net/http"
	"net/http/httptest"
	"sync/atomic"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/guardrails"
	"github.com/futureagi/agentcc-gateway/internal/guardrails/policy"
	"github.com/futureagi/agentcc-gateway/internal/models"
)

func testCrowdstrikeInput(text string) *guardrails.CheckInput {
	raw, _ := json.Marshal(text)
	return &guardrails.CheckInput{
		Request: &models.ChatCompletionRequest{
			Messages: []models.Message{{Role: "user", Content: raw}},
		},
	}
}

func TestCrowdstrikeNoRefreshForStaleRefusedToken(t *testing.T) {
	a := newCrowdstrikeAdapter(map[string]interface{}{
		"client_id":     "cid",
		"client_secret": "csec",
		"base_url":      "https://example.invalid",
	}, nil)
	now := time.Date(2026, 12, 14, 12, 0, 0, 0, time.UTC)
	a.nowFn = func() time.Time { return now }
	a.cachedToken = "token-current"
	a.tokenExpiry = now.Add(10 * time.Minute)

	if a.invalidateToken("token-stale") {
		t.Fatalf("expected invalidateToken to refuse invalidating a different cached token")
	}
	if a.cachedToken != "token-current" {
		t.Fatalf("expected cachedToken to remain token-current, got %q", a.cachedToken)
	}
	if !a.lastRefresh.IsZero() {
		t.Fatalf("expected lastRefresh to remain zero when stale token was ignored")
	}
}

func TestCrowdstrikeRefreshRateLimitHoldsUnderRepeatedRefusals(t *testing.T) {
	var tokenMints atomic.Int32
	var guardCalls atomic.Int32

	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		switch r.URL.Path {
		case "/oauth2/token":
			n := tokenMints.Add(1)
			w.Header().Set("Content-Type", "application/json")
			_ = json.NewEncoder(w).Encode(crowdstrikeTokenResponse{
				AccessToken: "tok-" + string(rune('0'+n)),
				ExpiresIn:   3600,
			})
		case "/aidr/aiguard/v1/guard_chat_completions":
			guardCalls.Add(1)
			w.WriteHeader(http.StatusUnauthorized)
		default:
			w.WriteHeader(http.StatusNotFound)
		}
	}))
	defer srv.Close()

	now := time.Date(2026, 12, 14, 12, 0, 0, 0, time.UTC)
	g := New("cs-guard", map[string]interface{}{
		"provider":      "crowdstrike",
		"client_id":     "cid",
		"client_secret": "csec",
		"base_url":      srv.URL,
	}, extGuard(t, srv.Listener.Addr().String()))
	adapter := g.adapter.(*crowdstrikeAdapter)
	adapter.refreshMinInterval = 30 * time.Second
	adapter.nowFn = func() time.Time { return now }

	// First check: initial mint (1) + 401 -> allowed 1 refresh mint (2) + retry 401.
	res1 := g.Check(context.Background(), testCrowdstrikeInput("hello"))
	if !errors.Is(res1.Err, guardrails.ErrMisconfigured) {
		t.Fatalf("expected ErrMisconfigured on refused check 1, got %v", res1.Err)
	}
	if got := tokenMints.Load(); got != 2 {
		t.Fatalf("expected 2 token mints on first check (initial + 1 refresh), got %d", got)
	}
	if got := guardCalls.Load(); got != 2 {
		t.Fatalf("expected 2 guard calls on first check, got %d", got)
	}

	// Subsequent checks within the rate-limit window must NOT mint new tokens or double-call.
	for i := 0; i < 3; i++ {
		now = now.Add(5 * time.Second)
		res := g.Check(context.Background(), testCrowdstrikeInput("hello"))
		if !errors.Is(res.Err, guardrails.ErrMisconfigured) {
			t.Fatalf("check %d: expected ErrMisconfigured, got %v", i+2, res.Err)
		}
	}
	if got := tokenMints.Load(); got != 2 {
		t.Fatalf("expected token mints to stay capped at 2 during rate-limit window, got %d", got)
	}
	if got := guardCalls.Load(); got != 5 {
		t.Fatalf("expected 1 guard call per rate-limited check (total 5), got %d", got)
	}
}

func TestCrowdstrikeFailedRemint429StaysMisconfiguredAndRefusesUnderBlock(t *testing.T) {
	var tokenMints atomic.Int32

	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		switch r.URL.Path {
		case "/oauth2/token":
			if tokenMints.Add(1) == 1 {
				w.Header().Set("Content-Type", "application/json")
				_ = json.NewEncoder(w).Encode(crowdstrikeTokenResponse{
					AccessToken: "tok-initial",
					ExpiresIn:   3600,
				})
				return
			}
			// Re-mint fails with HTTP 429 rate limit.
			w.WriteHeader(http.StatusTooManyRequests)
		case "/aidr/aiguard/v1/guard_chat_completions":
			w.WriteHeader(http.StatusUnauthorized)
		default:
			w.WriteHeader(http.StatusNotFound)
		}
	}))
	defer srv.Close()

	g := New("cs-guard", map[string]interface{}{
		"provider":      "crowdstrike",
		"client_id":     "cid",
		"client_secret": "csec",
		"base_url":      srv.URL,
	}, extGuard(t, srv.Listener.Addr().String()))

	cr := g.Check(context.Background(), testCrowdstrikeInput("hello"))
	if cr.Pass {
		t.Fatalf("expected Check to fail on 401 -> 429 re-mint failure")
	}
	if !errors.Is(cr.Err, guardrails.ErrMisconfigured) {
		t.Fatalf("expected ErrMisconfigured when re-mint returns 429, got %v", cr.Err)
	}

	// Verify Engine under ActionBlock + FailOpen=true still refuses (does not fail open).
	tokenMints.Store(0)
	g2 := New("cs-guard", map[string]interface{}{
		"provider":      "crowdstrike",
		"client_id":     "cid",
		"client_secret": "csec",
		"base_url":      srv.URL,
	}, extGuard(t, srv.Listener.Addr().String()))
	eng := guardrails.NewEngine(
		config.GuardrailsConfig{
			FailOpen:       true,
			DefaultTimeout: 5 * time.Second,
			Rules: []config.GuardrailRuleConfig{
				{
					Name:    "cs-guard",
					Mode:    "sync",
					Stage:   "pre",
					Action:  "block",
					Timeout: 5 * time.Second,
				},
			},
		},
		map[string]guardrails.Guardrail{"cs-guard": g2},
	)
	var rp policy.RequestPolicy
	evalRes := eng.RunPre(context.Background(), testCrowdstrikeInput("hello"), nil, rp)
	if !evalRes.Unavailable || !errors.Is(evalRes.UnavailableErr, guardrails.ErrMisconfigured) {
		t.Fatalf("expected PipelineResult Unavailable+ErrMisconfigured on 429 re-mint failure, got unavailable=%v err=%v", evalRes.Unavailable, evalRes.UnavailableErr)
	}
	if !evalRes.Blocked {
		t.Fatalf("expected PipelineResult.Blocked=true even with FailOpen=true")
	}
}
