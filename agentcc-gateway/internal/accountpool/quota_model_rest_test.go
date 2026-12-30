package accountpool

import (
	"context"
	"errors"
	"fmt"
	"net/http"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/models"
)

func restTracker() (*QuotaTracker, *time.Time) {
	q := NewQuotaTracker()
	now := time.Date(2026, time.December, 24, 12, 0, 0, 0, time.UTC)
	q.now = func() time.Time { return now }
	return q, &now
}

// A 429 rests the model it was for. Every other failure, and a 429 with no
// known model, rests the account.
func TestRateLimitRestsOnlyItsModel(t *testing.T) {
	for name, tc := range map[string]struct {
		model     string
		status    int
		wantOther bool
	}{
		"429":                  {"a", http.StatusTooManyRequests, false},
		"429 of unknown model": {"", http.StatusTooManyRequests, true},
		"529":                  {"a", 529, true},
		"503":                  {"a", http.StatusServiceUnavailable, true},
		"500":                  {"a", http.StatusInternalServerError, true},
	} {
		t.Run(name, func(t *testing.T) {
			q, _ := restTracker()
			q.ObserveResponse("acct", tc.model, tc.status, nil)
			if !q.IsResting("acct", "a") {
				t.Error("the model that failed does not rest")
			}
			if got := q.IsResting("acct", "b"); got != tc.wantOther {
				t.Errorf("another model rests = %v, want %v", got, tc.wantOther)
			}
			if got := q.IsCooling("acct"); got != tc.wantOther {
				t.Errorf("the account rests = %v, want %v", got, tc.wantOther)
			}
		})
	}
}

// Rate limits of models do not lengthen the account's own rest, but count in the
// failures shown for it.
func TestModelRestsDoNotLengthenTheAccountsRest(t *testing.T) {
	q, now := restTracker()
	for _, model := range []string{"a", "b", "c", "d", "e"} {
		q.ObserveResponse("acct", model, http.StatusTooManyRequests, nil)
	}
	for i, want := range []time.Duration{15 * time.Second, 30 * time.Second} {
		q.ObserveResponse("acct", "a", http.StatusInternalServerError, nil)
		if got := q.RestUntil("acct", "f").Sub(*now); got != want {
			t.Fatalf("after %d failures of the account it rests for %v, want %v", i+1, got, want)
		}
	}
	if got := q.Snapshot(&Account{ID: "acct"}).ConsecutiveFailures; got != 7 {
		t.Fatalf("consecutive_failures = %d, want 7", got)
	}
	q.ObserveResponse("acct", "f", http.StatusOK, nil)
	q.ObserveResponse("acct", "a", http.StatusInternalServerError, nil)
	if got := q.RestUntil("acct", "f").Sub(*now); got != 15*time.Second {
		t.Fatalf("after a success the account rests for %v, want 15s", got)
	}
}

// A model's rest takes the times the account's does: Retry-After, or 15 seconds
// that double, at most 5 minutes. Only the model's own success ends it early.
func TestModelRestTimes(t *testing.T) {
	q, now := restTracker()
	rests := func(want time.Duration) {
		t.Helper()
		if got := q.RestUntil("acct", "a").Sub(*now); got != want {
			t.Fatalf("the model rests for %v, want %v", got, want)
		}
	}
	for _, want := range []time.Duration{15, 30, 60, 120, 240, 300, 300} {
		q.ObserveResponse("acct", "a", http.StatusTooManyRequests, nil)
		rests(want * time.Second)
		*now = now.Add(want * time.Second)
		if q.IsResting("acct", "a") {
			t.Fatal("the model rests past its time")
		}
	}
	q.ObserveResponse("acct", "a", http.StatusTooManyRequests, http.Header{"Retry-After": {"40"}})
	rests(40 * time.Second)
	q.ObserveResponse("acct", "b", http.StatusOK, nil)
	rests(40 * time.Second)
	q.ObserveResponse("acct", "a", http.StatusOK, nil)
	if q.IsResting("acct", "a") {
		t.Fatal("the model rests after its own success")
	}
	q.ObserveResponse("acct", "a", http.StatusTooManyRequests, nil)
	rests(15 * time.Second)
}

func TestModelRestsGoAway(t *testing.T) {
	q, now := restTracker()
	for i := range 10 {
		q.ObserveResponse("acct", fmt.Sprintf("m%d", i), http.StatusTooManyRequests, nil)
	}
	*now = now.Add(baseCooldownDuration + maxCooldownDuration)
	q.ObserveResponse("acct", "last", http.StatusTooManyRequests, nil)
	if got := len(q.states["acct"].models); got != 1 {
		t.Fatalf("%d models are kept, want only the last", got)
	}
}

// The wait of a hold is that of the asked model, or of the account when that is
// longer.
func TestHoldCountsTheAskedModelsRest(t *testing.T) {
	q, _ := restTracker()
	acct := &Account{ID: "acct"}
	q.ObserveResponse("acct", "a", http.StatusTooManyRequests, http.Header{"Retry-After": {"40"}})
	if a, b := q.hold(acct, "a").Wait, q.hold(acct, "b").Wait; a != 40*time.Second || b != 0 {
		t.Fatalf("waits = %v and %v, want 40s and none", a, b)
	}
	q.SetCooldown("acct", 90*time.Second, "upstream_error_500")
	if a, b := q.hold(acct, "a").Wait, q.hold(acct, "b").Wait; a != 90*time.Second || b != 90*time.Second {
		t.Fatalf("waits = %v and %v, want 90s for both", a, b)
	}
}

// One model of an account has one key however it is asked for, and a name the
// caller makes up gets none of its own.
func TestAccountModelKey(t *testing.T) {
	acct := &Account{Provider: "xai", Models: []string{"Grok-4.5", "xai/grok-4.6", "vendor/m", "*"}}
	for asked, want := range map[string]string{
		"grok-4.5":            "grok-4.5",
		"GROK-4.5":            "grok-4.5",
		"xai/grok-4.5":        "grok-4.5",
		"x-ai/grok-4.5":       "grok-4.5",
		"xai/grok-4.6":        "grok-4.6",
		"vendor/m":            "vendor/m",
		"xai/vendor/m":        "vendor/m",
		"openrouter/grok-4.5": "",
		"vercel/grok-4.5":     "",
		"grok-4.5:other":      "",
		"unknown":             "",
		"*":                   "",
		"":                    "",
	} {
		if got := accountModelKey(acct, asked); got != want {
			t.Errorf("key of %q = %q, want %q", asked, got, want)
		}
	}
	for i := range 1000 {
		if got := accountModelKey(acct, fmt.Sprintf("made-up-%d/grok-4.5", i)); got != "" {
			t.Fatalf("a made-up prefix gives the key %q", got)
		}
	}
	// An entry listed with its provider's prefix is found without it too.
	router := &Account{Provider: "openrouter", Models: []string{"openrouter/auto", "anthropic/claude-sonnet-5.5"}}
	for asked, want := range map[string]string{
		"openrouter/auto": "auto", "auto": "auto", "OpenRouter/Auto": "auto",
		"openrouter/anthropic/claude-sonnet-5.5": "anthropic/claude-sonnet-5.5",
		"claude-sonnet-5.5":                      "", "xai/auto": "",
	} {
		if got := accountModelKey(router, asked); got != want {
			t.Errorf("key of %q on OpenRouter = %q, want %q", asked, got, want)
		}
	}
	// An exact entry wins over one that only matches without the prefix.
	acct.Models = []string{"m", "other/m"}
	if got := accountModelKey(acct, "other/m"); got != "other/m" {
		t.Errorf("key = %q, want the exact entry", got)
	}
}

func TestRestingModelIsTheAccountWhenItsQuotaIsUsedUp(t *testing.T) {
	for _, tc := range []struct {
		err  error
		want string
	}{
		{nil, "a"},
		{errors.New("no answer"), "a"},
		{&models.APIError{Code: "rate_limit_exceeded", Type: "rate_limit_error"}, "a"},
		{&models.APIError{Code: "provider_RESOURCE_EXHAUSTED"}, "a"},
		{&models.APIError{Code: "insufficient_quota"}, ""},
		{&models.APIError{Type: "insufficient_quota"}, ""},
		{fmt.Errorf("wrapped: %w", &models.APIError{Code: "codex_quota_exceeded"}), ""},
		// As a native route rewrites a failure for its client.
		{&models.APIError{Code: "provider_429", Metadata: map[string]any{"provider_code": "insufficient_quota"}}, ""},
		{&models.APIError{Code: "provider_429", Metadata: map[string]any{"provider_type": "usage_limit_reached"}}, ""},
		{&models.APIError{Code: "provider_429", Metadata: map[string]any{"provider_code": "rate_limit_exceeded"}}, "a"},
	} {
		if got := RestingModel("a", tc.err); got != tc.want {
			t.Errorf("RestingModel(%v) = %q, want %q", tc.err, got, tc.want)
		}
	}
}

// An account on which another model rests is chosen only when there is no
// account without a rest, whatever the strategy.
func TestAccountWithAModelAtRestComesLast(t *testing.T) {
	for _, strategy := range []Strategy{StrategyPriorityFallback, StrategyLeastUtilized, StrategyRoundRobin,
		StrategyPrefixSticky, StrategyCacheStickyBalanced, StrategyOAuthFirstAPIFallback} {
		t.Run(string(strategy), func(t *testing.T) {
			mgr, _ := NewManager(nil, nil, nil, nil)
			caller := Caller{WorkspaceID: "ws-last", UserID: "dev", IsAdmin: true}
			var ids []string
			for i := range 2 {
				acct, err := mgr.CreateAccount(caller, CreateAccountRequest{
					Provider: "openai", Label: "A", AuthType: AuthTypeOAuth2, Scope: ScopeWorkspacePool,
					OAuthAccessToken: fmt.Sprintf("oa-last-%d-1234567890", i), Models: []string{"gpt-4o", "gpt-4o-mini"}, Priority: i + 1,
				})
				if err != nil {
					t.Fatalf("CreateAccount: %v", err)
				}
				ids = append(ids, acct.ID)
			}
			choose := func(model, want string) {
				t.Helper()
				for i := range 8 {
					sel, err := mgr.Select(context.Background(), caller, SelectRequest{Model: model, Strategy: strategy, PrefixHash: fmt.Sprint(i % 4)})
					if err != nil || sel.Account.ID != want {
						t.Fatalf("Select(%s) = %+v, %v, want account %s", model, sel, err, want)
					}
				}
			}
			limit := func(id, model string) { mgr.Quota().ObserveResponse(id, model, http.StatusTooManyRequests, nil) }
			limit(ids[0], "gpt-4o")
			choose("gpt-4o", ids[1])
			choose("gpt-4o-mini", ids[1])
			limit(ids[1], "gpt-4o-mini")
			choose("gpt-4o", ids[1])
			choose("gpt-4o-mini", ids[0])
			mgr.Quota().SetCooldown(ids[1], time.Minute, "upstream_error_500")
			choose("gpt-4o-mini", ids[0])
			if _, err := mgr.Select(context.Background(), caller, SelectRequest{Model: "gpt-4o", Strategy: strategy}); !errors.Is(err, ErrNoEligibleAccount) {
				t.Fatalf("a resting model was served: %v", err)
			}
		})
	}
}
