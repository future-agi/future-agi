package accountpool

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"net/http"
	"net/http/httptest"
	"path/filepath"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"time"
)

const (
	requestOne = "11111111-2222-4333-8444-555555555555"
	requestTwo = "99999999-2222-4333-8444-555555555555"
)

// codexBackend is a ChatGPT backend with two resets.
type codexBackend struct {
	mu       sync.Mutex
	used     float64
	count    string // of the usage answer
	credits  int    // HTTP status of the list
	consume  func(n int, w http.ResponseWriter)
	consumed []map[string]string
	tokens   []string // of the consume calls
	renewals int
}

func (b *codexBackend) ServeHTTP(w http.ResponseWriter, r *http.Request) {
	b.mu.Lock()
	defer b.mu.Unlock()
	switch r.URL.Path {
	case codexUsagePath:
		fmt.Fprintf(w, `{"plan_type":"pro","rate_limit":{"allowed":true,"primary_window":{"used_percent":%g,"limit_window_seconds":18000,"reset_after_seconds":900}},"rate_limit_reset_credits":%s}`, b.used, b.count)
	case codexResetCreditsPath:
		w.WriteHeader(b.credits)
		fmt.Fprint(w, `{"available_count":2,"credits":[
			{"id":"cred-late","reset_type":"codex_rate_limits","status":"available","granted_at":"2026-12-01T00:00:00Z","expires_at":"2099-02-01T00:00:00Z","title":"Late"},
			{"id":"cred-used","reset_type":"codex_rate_limits","status":"redeemed","expires_at":"2098-01-01T00:00:00Z"},
			{"id":"cred-soon","reset_type":"codex_rate_limits","status":"available","expires_at":"2099-01-17T00:00:00Z","title":"So\non","description":"`+strings.Repeat("é", 200)+`"}]}`)
	case codexResetConsumePath:
		body := map[string]string{}
		_ = json.NewDecoder(r.Body).Decode(&body)
		b.consumed = append(b.consumed, body)
		b.tokens = append(b.tokens, r.Header.Get("Authorization"))
		b.consume(len(b.consumed), w)
	case "/token":
		b.renewals++
		fmt.Fprint(w, `{"access_token":"tok-new","refresh_token":"rt-new","expires_in":3600}`)
	default:
		http.NotFound(w, r)
	}
}

func answering(answers ...string) func(int, http.ResponseWriter) {
	return func(n int, w http.ResponseWriter) {
		answer := answers[min(n, len(answers))-1]
		if status, ok := map[string]int{"401": 401, "403": 403, "429": 429, "500": 500, "302": 302}[answer]; ok {
			w.WriteHeader(status)
			return
		}
		fmt.Fprint(w, answer)
	}
}

func newCodexBackend(t *testing.T, consume func(int, http.ResponseWriter)) (*Manager, *codexBackend) {
	t.Helper()
	b := &codexBackend{used: 90, count: `{"available_count":2}`, credits: http.StatusOK, consume: consume}
	mgr := discoveryManager(t, b.ServeHTTP)
	at := time.Now().Add(24 * time.Hour)
	if err := mgr.RehydrateAccount("ws", "alice", RehydrateAccountPayload{ID: "pool_1", Provider: "openai", OAuthProvider: "openai-codex", AuthType: AuthTypeOAuth2, Scope: ScopeWorkspacePool, Models: []string{"gpt-5.4"},
		Credentials: CredentialMaterial{AccessToken: "tok", RefreshToken: "rt", ExpiresAt: &at, ChatGPTAccountID: "chatgpt-1", TokenURL: mgr.providerBaseOverrides["codex-usage"] + "/token"}}); err != nil {
		t.Fatal(err)
	}
	return mgr, b
}

func consumeReset(mgr *Manager, requestID string) (*LimitResetResult, error) {
	return mgr.ConsumeLimitReset(context.Background(), poolAdmin, "pool_1", requestID)
}

func TestLimitResetStates(t *testing.T) {
	for name, tc := range map[string]struct {
		used    float64
		count   string
		credits int
		state   string
		can     bool
		known   bool
		expires string
	}{
		"available":           {90, `{"available_count":2}`, 200, limitResetAvailable, true, true, "2099-01-17T00:00:00Z"},
		"details not read":    {90, `{"available_count":2}`, 500, limitResetAvailable, true, true, ""},
		"no usage":            {0, `{"available_count":2}`, 200, limitResetNotNeeded, false, true, "2099-01-17T00:00:00Z"},
		"none":                {90, `{"available_count":0}`, 200, limitResetNone, false, true, ""},
		"null is not nothing": {90, `null`, 200, limitResetUnknown, false, false, ""},
	} {
		t.Run(name, func(t *testing.T) {
			mgr, b := newCodexBackend(t, nil)
			b.used, b.count, b.credits = tc.used, tc.count, tc.credits
			if _, _, _, err := mgr.refreshUsage(context.Background(), storedAccount(t, mgr, "pool_1")); err != nil {
				t.Fatal(err)
			}
			view, err := mgr.GetAccount(poolAdmin, "pool_1")
			if err != nil {
				t.Fatal(err)
			}
			s := view.Quota.LimitReset
			expires := ""
			if s.NextExpiresAt != nil {
				expires = s.NextExpiresAt.Format(time.RFC3339)
			}
			if !s.Supported || s.State != tc.state || s.CanReset != tc.can || (s.AvailableCount != nil) != tc.known || expires != tc.expires || s.SyncedAt == nil {
				t.Errorf("limit_reset = %+v, expires %q", s, expires)
			}
			raw, _ := json.Marshal(view)
			if strings.Contains(string(raw), "cred-") {
				t.Errorf("the answer names a credit: %s", raw)
			}
			for _, c := range s.Credits {
				if len([]rune(c.Description)) > maxResetTextLength || strings.Contains(c.Title, "\n") {
					t.Errorf("provider text as it came: %+v", c)
				}
			}
			// Another member sees the resets of a shared account and cannot use them.
			if view, err := mgr.GetAccount(Caller{WorkspaceID: "ws", UserID: "bob"}, "pool_1"); err != nil || view.Quota.LimitReset.CanReset || view.Quota.LimitReset.State != tc.state {
				t.Errorf("a member sees %+v, %v", view.Quota.LimitReset, err)
			}
			old := time.Now().Add(3 * time.Hour)
			mgr.quota.now = func() time.Time { return old }
			if s := mgr.quota.Snapshot(storedAccount(t, mgr, "pool_1")).LimitReset; s.State != limitResetUnknown || s.AvailableCount != nil {
				t.Errorf("after 3 hours: %+v", s)
			}
		})
	}
	now := time.Now()
	later := now.Add(time.Hour)
	if s := limitResetStatus(&Account{Provider: "openai", OAuthProvider: "openai-codex", AuthType: AuthTypeOAuth2},
		&limitResetReading{Count: 1, Credits: []LimitResetCredit{{GrantedAt: &later}}}, now, nil, now); s.State != limitResetCooldown || s.CanReset || !s.NextAvailableAt.Equal(later) {
		t.Errorf("a reset for later: %+v", s)
	}
	for provider, want := range map[string]string{"anthropic": limitResetExternal, "xai": limitResetUnsupported} {
		if s := limitResetStatus(&Account{Provider: provider, AuthType: AuthTypeOAuth2}, nil, now, nil, now); s.State != want || s.Supported || s.CanReset {
			t.Errorf("%s: %+v", provider, s)
		}
	}
}

func TestLimitResetOutcomes(t *testing.T) {
	yes, no := true, false
	for name, tc := range map[string]struct {
		answers []string
		outcome string
		spent   *bool
		sends   int
		again   int // sends after the same request is made again
	}{
		"reset":            {[]string{`{"code":"reset","windows_reset":2}`}, resetDone, &yes, 1, 1},
		"already redeemed": {[]string{`{"code":"already_redeemed"}`}, resetAlreadyRedeemed, &yes, 1, 1},
		"nothing to reset": {[]string{`{"code":"nothing_to_reset"}`}, resetNothingToReset, &no, 1, 1},
		"no credit":        {[]string{`{"code":"no_credit"}`}, resetNoCredit, &no, 1, 1},
		"another field":    {[]string{`{"outcome":"reset","windows_reset":2}`}, resetUnconfirmed, nil, 1, 2},
		"unknown code":     {[]string{`{"code":"later"}`}, resetUnconfirmed, nil, 1, 2},
		"not JSON":         {[]string{`<html>`}, resetUnconfirmed, nil, 1, 2},
		"too large":        {[]string{`{"code":"reset","x":"` + strings.Repeat("x", 64<<10) + `"}`}, resetUnconfirmed, nil, 1, 2},
		"429":              {[]string{"429"}, resetUnconfirmed, nil, 1, 2},
		"500":              {[]string{"500"}, resetUnconfirmed, nil, 1, 2},
		"redirect":         {[]string{"302"}, resetUnconfirmed, nil, 1, 2},
		"403":              {[]string{"403"}, resetRefused, &no, 1, 2},
		"401, then reset":  {[]string{"401", `{"code":"reset"}`}, resetDone, &yes, 2, 2},
	} {
		t.Run(name, func(t *testing.T) {
			mgr, b := newCodexBackend(t, answering(tc.answers...))
			mgr.quota.SetCooldown("pool_1", time.Minute, "rate_limited_429")
			mgr.quota.ObserveResponse("pool_1", "gpt-5.4", http.StatusTooManyRequests, nil)
			// A reading from before the reset, which the cache would give for 30 seconds.
			if _, _, _, err := mgr.refreshUsage(context.Background(), storedAccount(t, mgr, "pool_1")); err != nil {
				t.Fatal(err)
			}
			b.mu.Lock()
			b.used, b.count = 0, `{"available_count":1}`
			b.mu.Unlock()

			res, err := consumeReset(mgr, strings.ToUpper(requestOne))
			if err != nil {
				t.Fatal(err)
			}
			if res.Outcome != tc.outcome || (res.Spent == nil) != (tc.spent == nil) || tc.spent != nil && *res.Spent != *tc.spent || len(b.consumed) != tc.sends {
				t.Errorf("result %+v after %d sends", res, len(b.consumed))
			}
			for _, body := range b.consumed {
				if body["redeem_request_id"] != requestOne || body["credit_id"] != "cred-soon" {
					t.Errorf("sent %v, want the credit that expires first", body)
				}
			}
			if tc.sends == 2 && (b.renewals != 1 || b.tokens[1] != "Bearer tok-new") {
				t.Errorf("%d renewals, tokens %v", b.renewals, b.tokens)
			}
			done := tc.outcome == resetDone || tc.outcome == resetAlreadyRedeemed
			if resting := mgr.quota.IsResting("pool_1", "gpt-5.4"); resting == done {
				t.Errorf("resting = %v after %s", resting, tc.outcome)
			}
			if done {
				if res.Quota.Windows[0].UsedPct != 0 || *res.Quota.LimitReset.AvailableCount != 1 {
					t.Errorf("the answer shows the usage from before: %+v", res.Quota)
				}
				if _, err := mgr.Select(context.Background(), poolAdmin, SelectRequest{Model: "gpt-5.4"}); err != nil {
					t.Errorf("the account is not selected after its reset: %v", err)
				}
			}
			if repeat, err := consumeReset(mgr, requestOne); err != nil || repeat.Outcome != tc.outcome || len(b.consumed) != tc.again {
				t.Errorf("asked again: %+v, %v after %d sends, want %d", repeat, err, len(b.consumed), tc.again)
			}
		})
	}
}

// A request that got no answer can have used a reset. No other one starts before it is
// known, and asking again names the same credit, also after a restart.
func TestAnUnconfirmedResetIsFinishedFirst(t *testing.T) {
	path := filepath.Join(t.TempDir(), "pools.json")
	mgr, b := newCodexBackend(t, answering("500", `{"code":"already_redeemed"}`, `{"code":"reset"}`))
	account := storedAccount(t, mgr, "pool_1")
	restart := func() {
		t.Helper()
		store, err := NewFileStore(path)
		if err != nil {
			t.Fatal(err)
		}
		next, err := NewManager(mgr.vault, store, nil, nil)
		if err != nil {
			t.Fatal(err)
		}
		next.refreshClient, next.providerBaseOverrides = mgr.refreshClient, mgr.providerBaseOverrides
		mgr = next
	}
	restart()
	if err := mgr.store.Put(account); err != nil {
		t.Fatal(err)
	}
	if res, err := consumeReset(mgr, requestOne); err != nil || res.Outcome != resetUnconfirmed || res.Spent != nil {
		t.Fatalf("%+v, %v", res, err)
	}
	restart()
	var refusal *limitResetRefusal
	if _, err := consumeReset(mgr, requestTwo); !errors.As(err, &refusal) || refusal.code != "reset_unresolved" || refusal.redeemRequestID != requestOne {
		t.Fatalf("another request: %v", err)
	}
	b.mu.Lock()
	b.credits = http.StatusInternalServerError // the credit is the saved one
	b.mu.Unlock()
	if res, err := consumeReset(mgr, requestOne); err != nil || res.Outcome != resetAlreadyRedeemed {
		t.Fatalf("%+v, %v", res, err)
	}
	if len(b.consumed) != 2 || b.consumed[1]["credit_id"] != "cred-soon" {
		t.Errorf("sent %v", b.consumed)
	}
	if res, err := consumeReset(mgr, requestTwo); err != nil || res.Outcome != resetDone {
		t.Errorf("the next reset: %+v, %v", res, err)
	}
	if _, named := b.consumed[2]["credit_id"]; named {
		t.Errorf("sent %v, want no credit named when they cannot be read", b.consumed[2])
	}
}

type noSharedWrites struct{ SharedState }

func (noSharedWrites) SetShared(context.Context, string, string, time.Duration) error {
	return errors.New("store is down")
}

func TestLimitResetIsNotStarted(t *testing.T) {
	mgr, b := newCodexBackend(t, answering(`{"code":"reset"}`))
	change := func(fn func(*Account)) {
		t.Helper()
		if _, err := mgr.store.Update("pool_1", func(a *Account) error { fn(a); return nil }); err != nil {
			t.Fatal(err)
		}
	}
	code := func(caller Caller, id string) string {
		_, err := mgr.ConsumeLimitReset(context.Background(), caller, "pool_1", id)
		var refusal *limitResetRefusal
		if errors.As(err, &refusal) {
			return refusal.code
		}
		return errText(err)
	}
	for _, id := range []string{"", "1", "11111111222243338444555555555555", requestOne + "0"} {
		if got := code(poolAdmin, id); got != "invalid_request" {
			t.Errorf("request ID %q: %s", id, got)
		}
	}
	if got := code(Caller{WorkspaceID: "ws", UserID: "alice"}, requestOne); got != ErrForbidden.Error() {
		t.Errorf("a member on a shared account: %s", got)
	}
	if got := code(Caller{WorkspaceID: "other", UserID: "alice", IsAdmin: true}, requestOne); got != ErrNotFound.Error() {
		t.Errorf("another workspace: %s", got)
	}
	change(func(a *Account) { a.Paused = true })
	if got := code(poolAdmin, requestOne); got != "account_paused" {
		t.Errorf("paused: %s", got)
	}
	change(func(a *Account) { a.Paused, a.ReauthRequired = false, true })
	if got := code(poolAdmin, requestOne); got != "reauth_required" {
		t.Errorf("without a sign-in: %s", got)
	}
	change(func(a *Account) { a.ReauthRequired = false })
	if ok, err := mgr.shared.AcquireLock(context.Background(), "reset_lock:pool_1", "somebody", time.Minute); err != nil || !ok {
		t.Fatal(ok, err)
	}
	if got := code(poolAdmin, requestOne); got != "reset_in_progress" {
		t.Errorf("while another runs: %s", got)
	}
	mgr.shared.ReleaseLock(context.Background(), "reset_lock:pool_1", "somebody")
	shared := mgr.shared
	mgr.shared = noSharedWrites{shared}
	if got := code(poolAdmin, requestOne); got != "reset_not_started" {
		t.Errorf("without a place to note it: %s", got)
	}
	if len(b.consumed) != 0 {
		t.Fatalf("the provider was asked %d times", len(b.consumed))
	}
	mgr.shared = shared

	// Two people at once use one reset.
	var done atomic.Int32
	var wg sync.WaitGroup
	for range 8 {
		wg.Add(1)
		go func() {
			defer wg.Done()
			if res, err := consumeReset(mgr, requestOne); err == nil && res.Outcome == resetDone {
				done.Add(1)
			}
		}()
	}
	wg.Wait()
	if done.Load() == 0 || len(b.consumed) != 1 {
		t.Errorf("%d done after %d sends, want one send", done.Load(), len(b.consumed))
	}
}

func TestLimitResetOverHTTP(t *testing.T) {
	mgr, _ := newCodexBackend(t, answering("500"))
	h := NewHTTPHandler(mgr, func(*http.Request) (Caller, error) { return poolAdmin, nil })
	consume := func(id string) (int, string) {
		rec := httptest.NewRecorder()
		h.ConsumeLimitReset(rec, httptest.NewRequest(http.MethodPost, "/-/account-pools/pool_1/limit-reset/consume", strings.NewReader(`{"redeem_request_id":"`+id+`"}`)))
		return rec.Code, rec.Body.String()
	}
	if code, body := consume(requestOne); code != http.StatusOK || !strings.Contains(body, `"outcome":"unconfirmed"`) || !strings.Contains(body, `"spent":null`) {
		t.Errorf("HTTP %d %s", code, body)
	}
	if code, body := consume(requestTwo); code != http.StatusConflict || !strings.Contains(body, `"redeem_request_id":"`+requestOne+`"`) {
		t.Errorf("HTTP %d %s", code, body)
	}
	rec := httptest.NewRecorder()
	h.GetLimitReset(rec, httptest.NewRequest(http.MethodGet, "/v1/account-pools/pool_1/limit-reset", nil))
	if rec.Code != http.StatusOK || !strings.Contains(rec.Body.String(), `"state":"unknown"`) {
		t.Errorf("HTTP %d %s", rec.Code, rec.Body)
	}
}

// "limit_reached" is about one window, and a window without a number is not at 0%.
func TestUsageWindowsSayWhatIsKnown(t *testing.T) {
	for name, tc := range map[string]struct {
		body      string
		anthropic bool
		want      []string // name status used unknown
	}{
		"weekly limit reached": {`{"rate_limit":{"limit_reached":true,"allowed":false,"primary_window":{"used_percent":40},"secondary_window":{"used_percent":100}}}`, false,
			[]string{"primary allowed 40 false", "secondary rejected 100 false"}},
		"reached below 100": {`{"rate_limit":{"limit_reached":true,"primary_window":{"used_percent":99.6},"secondary_window":{"used_percent":20}}}`, false,
			[]string{"primary rejected 99.6 false", "secondary allowed 20 false"}},
		"no number": {`{"rate_limit":{"allowed":true,"primary_window":{"reset_after_seconds":60}}}`, false,
			[]string{"primary allowed 0 true"}},
		"claude without a number": {`{"five_hour":{"resets_at":"2099-01-01T00:00:00Z"},"seven_day":{"utilization":0}}`, true,
			[]string{"5h  0 true", "7d  0 false"}},
	} {
		upd, err := parseUsageProbePayload([]byte(tc.body), tc.anthropic, !tc.anthropic, time.Now())
		if err != nil {
			t.Fatal(err)
		}
		var got []string
		for _, w := range upd.Windows {
			got = append(got, fmt.Sprint(w.Name, " ", w.Status, " ", w.UsedPct, " ", w.UsageUnknown))
		}
		if strings.Join(got, "|") != strings.Join(tc.want, "|") {
			t.Errorf("%s: %q, want %q", name, got, tc.want)
		}
	}

	q := NewQuotaTracker()
	at := time.Now().Add(time.Hour)
	q.ApplyUsageProbe("a", UsageProbeUpdate{Windows: []QuotaWindow{{Name: "5h", UsedPct: 70, RemainingPct: 30, ResetsAt: &at}}})
	q.ApplyUsageProbe("a", UsageProbeUpdate{Windows: []QuotaWindow{{Name: "5h", UsageUnknown: true, ResetsAt: &at}}})
	if w := q.Snapshot(&Account{ID: "a"}).Windows[0]; w.UsedPct != 70 || w.UsageUnknown {
		t.Errorf("a reading without a number replaces one of the same window: %+v", w)
	}
}
