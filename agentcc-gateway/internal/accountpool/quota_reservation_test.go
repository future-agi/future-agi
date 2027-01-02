package accountpool

import (
	"context"
	"errors"
	"fmt"
	"math"
	"net/http"
	"path/filepath"
	"slices"
	"sync"
	"sync/atomic"
	"testing"
	"time"
)

// hammerReservations runs n concurrent requests, each reserving est tokens and settling est tokens,
// spread over the given trackers (replicas). It returns how many were admitted.
func hammerReservations(t *testing.T, trackers []*QuotaTracker, acct *Account, n int, est int64) int64 {
	t.Helper()
	var admitted atomic.Int64
	var wg sync.WaitGroup
	start := make(chan struct{})
	for i := 0; i < n; i++ {
		wg.Add(1)
		go func(i int) {
			defer wg.Done()
			<-start
			q := trackers[i%len(trackers)]
			id, ok := q.Reserve(acct, est, 0)
			if !ok {
				return
			}
			admitted.Add(1)
			time.Sleep(time.Millisecond) // the upstream call
			q.Settle(id, est, 0)
		}(i)
	}
	close(start)
	wg.Wait()
	return admitted.Load()
}

func TestAccountPoolQuota_ConcurrentReservationsCannotOvershootCapByMoreThanOneEstimate(t *testing.T) {
	q := NewQuotaTracker()
	acct := &Account{ID: "acct-conc", DailyTokenCap: 1000}
	const est = 100
	admitted := hammerReservations(t, []*QuotaTracker{q}, acct, 50, est)
	used := q.Snapshot(acct).DailyTokensUsed
	if used > acct.DailyTokenCap+est {
		t.Fatalf("50 concurrent requests overshot the cap: used %d, cap %d, one estimate %d", used, acct.DailyTokenCap, est)
	}
	if admitted < acct.DailyTokenCap/est {
		t.Fatalf("expected at least %d requests admitted under the cap, got %d", acct.DailyTokenCap/est, admitted)
	}
	if _, ok := q.Reserve(acct, 0, 0); ok {
		t.Fatalf("a zero-estimate request must still be refused once the account is at its cap")
	}
}

func TestAccountPoolQuota_USDCapReservationAndRelease(t *testing.T) {
	q := NewQuotaTracker()
	acct := &Account{ID: "acct-usd", MonthlyUSDCap: 1.0}
	id1, ok := q.Reserve(acct, 0, 0.6)
	if !ok || id1 == "" {
		t.Fatalf("first reservation should be admitted")
	}
	id2, ok := q.Reserve(acct, 0, 0.6)
	if !ok {
		t.Fatalf("second reservation is admitted while used+reserved (0.6) < cap (1.0)")
	}
	if _, ok := q.Reserve(acct, 0, 0.1); ok {
		t.Fatalf("third reservation must be refused: used+reserved 1.2 >= cap 1.0")
	}
	// An upstream error releases without recording usage, freeing the headroom.
	q.Release(id2)
	q.Release(id2) // idempotent
	if _, ok := q.Reserve(acct, 0, 0.1); !ok {
		t.Fatalf("releasing a failed request's reservation must free its headroom")
	}
	q.Settle(id1, 0, 0.5)
	if got := q.Snapshot(acct).MonthlyUSDUsed; got < 0.49 || got > 0.51 {
		t.Fatalf("settle must record the actual spend, got %v", got)
	}
}

func TestAccountPoolQuota_ReservationEstimateIsWhatWasReserved(t *testing.T) {
	q := NewQuotaTracker()
	acct := &Account{ID: "acct-estimate", DailyTokenCap: 1000, MonthlyUSDCap: 10}
	id, ok := q.Reserve(acct, 300, 2.5)
	if !ok {
		t.Fatalf("reservation should be admitted")
	}
	tokens, usd, ok := q.ReservationEstimate(id)
	if !ok || tokens != 300 || usd != 2.5 {
		t.Fatalf("estimate = %d tokens, $%v, known %v, want 300, $2.5, true", tokens, usd, ok)
	}
	q.Release(id)
	for _, gone := range []string{id, "", "no-such-reservation"} {
		if tokens, usd, ok := q.ReservationEstimate(gone); ok || tokens != 0 || usd != 0 {
			t.Fatalf("estimate of %q = %d tokens, $%v, known %v, want none", gone, tokens, usd, ok)
		}
	}
}

// An output limit of any size can be asked for: counting it as used leaves the account at its cap.
func TestAccountPoolQuota_LargestEstimateKeepsTheAccountAtItsCap(t *testing.T) {
	q := NewQuotaTracker()
	acct := &Account{ID: "acct-largest", DailyTokenCap: 1000}
	q.RecordUsage(acct.ID, 10, 0)
	id, ok := q.Reserve(acct, math.MaxInt64, 0)
	if !ok {
		t.Fatalf("reservation should be admitted while the account is below its cap")
	}
	if _, ok := q.Reserve(acct, 1, 0); ok {
		t.Fatalf("the reservation must hold the whole cap")
	}
	tokens, _, _ := q.ReservationEstimate(id)
	q.Settle(id, tokens, 0)
	if used := q.Snapshot(acct).DailyTokensUsed; used < acct.DailyTokenCap {
		t.Fatalf("daily_tokens_used = %d, want at least the cap %d", used, acct.DailyTokenCap)
	}
	if _, ok := q.Reserve(acct, 1, 0); ok {
		t.Fatalf("an account at its cap must be refused")
	}
}

func TestAccountPoolQuota_ExpiredReservationStopsHoldingQuota(t *testing.T) {
	q := NewQuotaTracker()
	now := time.Date(2026, 12, 14, 10, 0, 0, 0, time.UTC)
	q.now = func() time.Time { return now }
	q.resvTTL = time.Minute
	acct := &Account{ID: "acct-ttl", DailyTokenCap: 100}
	if _, ok := q.Reserve(acct, 100, 0); !ok {
		t.Fatalf("first reservation should be admitted")
	}
	if _, ok := q.Reserve(acct, 1, 0); ok {
		t.Fatalf("the cap is fully reserved")
	}
	now = now.Add(2 * time.Minute) // the first request crashed and never settled
	if _, ok := q.Reserve(acct, 1, 0); !ok {
		t.Fatalf("an expired reservation must not hold quota forever")
	}
}

func TestAccountPoolQuota_ReservationSeesUsageAfterRestart(t *testing.T) {
	path := filepath.Join(t.TempDir(), "pools.json")
	store1, err := NewFileStore(path)
	if err != nil {
		t.Fatalf("NewFileStore: %v", err)
	}
	q1 := NewQuotaTracker()
	q1.SetStore(store1)
	acct := &Account{ID: "acct-restart", DailyTokenCap: 500}
	id, ok := q1.Reserve(acct, 500, 0)
	if !ok {
		t.Fatalf("reservation should be admitted")
	}
	q1.Settle(id, 500, 0)

	// Restart: a new process opens the same store.
	store2, err := NewFileStore(path)
	if err != nil {
		t.Fatalf("NewFileStore (restart): %v", err)
	}
	q2 := NewQuotaTracker()
	q2.SetStore(store2)
	if _, ok := q2.Reserve(acct, 0, 0); ok {
		t.Fatalf("after a restart the account is still at its cap and must be refused")
	}
}

func TestAccountPoolQuota_TwoReplicasShareRedisCountersAndReservations(t *testing.T) {
	rdb := testRedisClient(t)
	prefix := fmt.Sprintf("test:AccountPoolQuota:%d:", time.Now().UnixNano())
	t.Cleanup(func() {
		ctx, cancel := context.WithTimeout(context.Background(), 2*time.Second)
		defer cancel()
		keys, _ := rdb.Keys(ctx, prefix+"*").Result()
		if len(keys) > 0 {
			_ = rdb.Del(ctx, keys...).Err()
		}
	})
	mk := func() *QuotaTracker {
		s, err := NewRedisStore(rdb, prefix)
		if err != nil {
			t.Fatalf("NewRedisStore: %v", err)
		}
		q := NewQuotaTracker()
		q.SetStore(s)
		return q
	}
	replicaA, replicaB := mk(), mk()
	acct := &Account{ID: "acct-redis", DailyTokenCap: 1000}
	const est = 100
	admitted := hammerReservations(t, []*QuotaTracker{replicaA, replicaB}, acct, 50, est)
	// Settle records usage before it drops the reservation (two Redis calls), so a
	// burst can be refused while one request is counted twice. Top up one request at a
	// time across both replicas: every bit of headroom the burst left must be usable.
	for i := 0; i < 50; i++ {
		q := []*QuotaTracker{replicaA, replicaB}[i%2]
		id, ok := q.Reserve(acct, est, 0)
		if !ok {
			break
		}
		admitted++
		q.Settle(id, est, 0)
	}
	usedA := replicaA.Snapshot(acct).DailyTokensUsed
	usedB := replicaB.Snapshot(acct).DailyTokensUsed
	if usedA != usedB {
		t.Fatalf("replicas disagree on the shared counter: %d vs %d", usedA, usedB)
	}
	if usedA > acct.DailyTokenCap+est {
		t.Fatalf("two replicas overshot the cap: used %d, cap %d, one estimate %d", usedA, acct.DailyTokenCap, est)
	}
	if admitted < acct.DailyTokenCap/est {
		t.Fatalf("expected at least %d admitted, got %d", acct.DailyTokenCap/est, admitted)
	}
	// A restarted replica reads the same counters and refuses the capped account.
	restarted := mk()
	if got := restarted.Snapshot(acct).DailyTokensUsed; got != usedA {
		t.Fatalf("restarted replica sees %d tokens, want %d", got, usedA)
	}
	if _, ok := restarted.Reserve(acct, 0, 0); ok {
		t.Fatalf("restarted replica must refuse the capped account")
	}
	// A released reservation on one replica frees headroom for the other.
	acct2 := &Account{ID: "acct-redis-2", DailyTokenCap: 100}
	id, ok := replicaA.Reserve(acct2, 100, 0)
	if !ok {
		t.Fatalf("reservation should be admitted")
	}
	if _, ok := replicaB.Reserve(acct2, 1, 0); ok {
		t.Fatalf("replica B must see replica A's outstanding reservation")
	}
	replicaA.Release(id)
	if _, ok := replicaB.Reserve(acct2, 1, 0); !ok {
		t.Fatalf("after release, replica B must be admitted")
	}
	// Without an estimate, as the gateway's calls are, the cap is what finished calls used.
	acct3 := &Account{ID: "acct-redis-3", DailyTokenCap: 100, MonthlyUSDCap: 1}
	id, ok = replicaA.Reserve(acct3, 0, 0)
	if !ok || replicaA.OpenReservations(acct3.ID) != 1 {
		t.Fatalf("a call without an estimate: ok=%v, %d open", ok, replicaA.OpenReservations(acct3.ID))
	}
	other, ok := replicaB.Reserve(acct3, 0, 0)
	if !ok {
		t.Fatalf("a call at the same time on the other replica must be admitted")
	}
	replicaA.Settle(id, 100, 0)
	if _, ok := replicaB.Reserve(acct3, 0, 0); ok {
		t.Fatalf("replica B must refuse the account whose cap a call on replica A used up")
	}
	replicaB.Release(other)
	if a, b := replicaA.OpenReservations(acct3.ID), replicaB.OpenReservations(acct3.ID); a != 0 || b != 0 {
		t.Fatalf("%d and %d reservations are open after the calls", a, b)
	}
}

func TestAccountPoolQuota_SelectSkipsAccountWhoseReservationIsRefusedAndReleasesOnUpstreamError(t *testing.T) {
	vault := newTestVault(t)
	store, err := NewFileStore("")
	if err != nil {
		t.Fatalf("NewFileStore: %v", err)
	}
	mgr, err := NewManager(vault, store, nil, nil)
	if err != nil {
		t.Fatalf("NewManager: %v", err)
	}
	exp := time.Now().Add(2 * time.Hour)
	put := func(id string, tokenCap int64) *Account {
		ct, err := vault.Encrypt("ws-1", id, CredentialMaterial{AccessToken: "tok-" + id, ExpiresAt: &exp})
		if err != nil {
			t.Fatalf("Encrypt: %v", err)
		}
		a := &Account{ID: id, WorkspaceID: "ws-1", OwnerUserID: "admin-1", Provider: "google", Label: id,
			AuthType: AuthTypeOAuth2, Scope: ScopeWorkspacePool, Models: []string{"gemini-2.5-flash"},
			DailyTokenCap: tokenCap, Ciphertext: ct}
		if err := store.Put(a); err != nil {
			t.Fatalf("Put: %v", err)
		}
		return a
	}
	only := put("acct-only", 100)
	caller := Caller{WorkspaceID: "ws-1", UserID: "admin-1", IsAdmin: true}
	req := SelectRequest{Model: "gemini-2.5-flash", EstimatedTokens: 100}

	sel, err := mgr.Select(context.Background(), caller, req)
	if err != nil || sel == nil || sel.ReservationID == "" {
		t.Fatalf("first select should reserve: sel=%v err=%v", sel, err)
	}
	// The cap is fully reserved by the in-flight request: a concurrent select is refused.
	if _, err := mgr.Select(context.Background(), caller, req); !errors.Is(err, ErrNoEligibleAccount) {
		t.Fatalf("expected ErrNoEligibleAccount while the cap is reserved, got %v", err)
	}
	// The upstream call fails: releasing frees the headroom again.
	mgr.Quota().Release(sel.ReservationID)
	sel2, err := mgr.Select(context.Background(), caller, req)
	if err != nil || sel2 == nil || sel2.Account.ID != only.ID {
		t.Fatalf("after release the account should be selectable again: %v", err)
	}

	// ExecuteWithFailover releases the reservation of a failed attempt.
	mgr.Quota().Release(sel2.ReservationID)
	_, res, _ := mgr.ExecuteWithFailover(context.Background(), caller, req, func(ctx context.Context, s *SelectedAccount) AttemptResult {
		return AttemptResult{StatusCode: http.StatusInternalServerError, Err: errors.New("upstream boom")}
	})
	if res.StatusCode != http.StatusInternalServerError {
		t.Fatalf("unexpected attempt result %+v", res)
	}
	if _, ok := mgr.Quota().Reserve(only, 100, 0); !ok {
		t.Fatalf("a failed attempt must not keep holding its reservation")
	}
}

func newTestVault(t *testing.T) *Vault {
	t.Helper()
	v, err := NewVault("0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef")
	if err != nil {
		t.Fatalf("NewVault: %v", err)
	}
	return v
}

// Allowed sees only accounts whose credentials can be read; one that cannot be
// read does not keep the next from being chosen.
func TestSelectAllowedLeavesOutUnreadableCredentials(t *testing.T) {
	mgr, err := NewManager(nil, nil, nil, nil)
	if err != nil {
		t.Fatalf("NewManager: %v", err)
	}
	caller := Caller{WorkspaceID: "ws", UserID: "u", IsAdmin: true}
	strategy := StrategyPriorityFallback
	if _, err := mgr.UpdatePolicy(caller, UpdatePolicyRequest{Strategy: &strategy}); err != nil {
		t.Fatalf("UpdatePolicy: %v", err)
	}
	var ids []string
	for i, token := range []string{"oa-unreadable", "oa-refused", "oa-allowed"} {
		acct, err := mgr.CreateAccount(caller, CreateAccountRequest{Provider: "xai", Label: token, AuthType: AuthTypeOAuth2,
			Scope: ScopeWorkspacePool, OAuthAccessToken: token, Models: []string{"grok-4.5"}, Priority: i + 1})
		if err != nil {
			t.Fatalf("CreateAccount: %v", err)
		}
		ids = append(ids, acct.ID)
	}
	if _, err := mgr.store.Update(ids[0], func(a *Account) error { a.Ciphertext = "unreadable"; return nil }); err != nil {
		t.Fatalf("Update: %v", err)
	}
	var seen []string
	sel, err := mgr.Select(context.Background(), caller, SelectRequest{Model: "grok-4.5", Allowed: func(s *SelectedAccount) bool {
		seen = append(seen, s.Account.ID)
		return s.Credentials.ActiveSecret() == "oa-allowed"
	}})
	if err != nil || sel.Account.ID != ids[2] {
		t.Fatalf("Select = %+v, %v, want the third account", sel, err)
	}
	if len(seen) != 2 || slices.Contains(seen, ids[0]) {
		t.Fatalf("Allowed saw %v, want the second and the third account", seen)
	}
}
