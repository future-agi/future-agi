package connectortriggers

import (
	"context"
	"crypto/sha256"
	"encoding/hex"
	"fmt"
	"sync"
	"testing"
	"time"
)

func TestOME1876_ActiveKeyRawSignatureReplaySurvivesAgeAndCapacityPruning(t *testing.T) {
	s, _, _, _, scope := subscriptionFixture()
	now := time.Date(2026, 12, 10, 12, 0, 0, 0, time.UTC)
	s.Now = func() time.Time { return now }
	s.ReplayTTL = 1 * time.Hour

	ctx, ep := context.Background(), fixtureEndpoint(scope)
	_ = createSubscription(t, s, scope, "")

	env := []byte(fmt.Sprintf(`{"event":%q,"connectorId":%q,"occurredAt":"2026-12-10T12:00:00Z","data":{"id":"raw-1"}}`, ep.Event, ep.ConnectorID))
	sum := sha256.Sum256(env)
	digest := hex.EncodeToString(sum[:])

	// First delivery using raw-signature (DigestReplay=true, no vendor timestamp).
	ids1, dup1, err := s.Accept(ctx, ep, VerifiedEvent{
		ID:           "ev-raw-1",
		Digest:       digest,
		Envelope:     env,
		DigestReplay: true,
	})
	if err != nil || dup1 || len(ids1) != 1 {
		t.Fatalf("first Accept failed: ids=%v dup=%v err=%v", ids1, dup1, err)
	}

	// Advance clock well past ReplayTTL and commit another update to trigger age pruning.
	now = now.Add(48 * time.Hour)
	if err := s.Update(ctx, scope.Org, func(state *State) error {
		// Also flood evictable timestamped keys to trigger capacity pressure.
		for i := 0; i < 10050; i++ {
			k := fmt.Sprintf(`["id","a","e","old","ts-%d"]`, i)
			state.Replays[k] = "d"
			state.ReplayAt[k] = now.Add(-20 * time.Minute)
		}
		return nil
	}); err != nil {
		t.Fatalf("Update failed: %v", err)
	}

	// Replaying the captured raw-signature delivery while ep's key epoch is still active MUST NOT start a new job.
	ids2, dup2, err := s.Accept(ctx, ep, VerifiedEvent{
		ID:           "ev-raw-1",
		Digest:       digest,
		Envelope:     env,
		DigestReplay: true,
	})
	if err != nil || !dup2 || len(ids2) != 0 {
		t.Fatalf("gateway-v2 regression: duplicate raw-signature event after pruning started new job: ids=%v dup=%v err=%v", ids2, dup2, err)
	}

	// Even with a different event ID but the same captured raw body digest, DigestReplay suppresses it.
	ids3, dup3, err := s.Accept(ctx, ep, VerifiedEvent{
		ID:           "ev-raw-1-replayed-id",
		Digest:       digest,
		Envelope:     env,
		DigestReplay: true,
	})
	if err != nil || !dup3 || len(ids3) != 0 {
		t.Fatalf("gateway-v2 regression: duplicate digest after pruning started new job: ids=%v dup=%v err=%v", ids3, dup3, err)
	}
}

func TestOME1882_WorkerRotatesAcrossOrgsWhenSlotsSaturated(t *testing.T) {
	s, _, _, _, _ := subscriptionFixture()
	orgs := []string{"org-1", "org-2", "org-3", "org-4"}
	var mu sync.Mutex
	seen := map[string]int{}

	// Intercept Snapshot calls via Store wrapper to verify every org is visited even with MaxConcurrency=1.
	origStore := s.Store
	s.Store = &countingStore{
		inner: origStore,
		onLoad: func(org string) {
			mu.Lock()
			seen[org]++
			mu.Unlock()
		},
	}

	ctx, cancel := context.WithTimeout(context.Background(), 1200*time.Millisecond)
	defer cancel()

	w := &Worker{Service: s, MaxConcurrency: 1}
	w.Run(ctx, func(context.Context) ([]string, error) { return orgs, nil })

	mu.Lock()
	defer mu.Unlock()
	for _, org := range orgs {
		if seen[org] == 0 {
			t.Fatalf("org %q was starved when MaxConcurrency=1 < len(orgs)=%d; seen=%v", org, len(orgs), seen)
		}
	}
}

type countingStore struct {
	inner  SnapshotStore
	onLoad func(org string)
}

func (c *countingStore) Load(ctx context.Context, org string) ([]byte, error) {
	if c.onLoad != nil {
		c.onLoad(org)
	}
	return c.inner.Load(ctx, org)
}

func (c *countingStore) CompareSwap(ctx context.Context, org string, old, next []byte) (bool, error) {
	return c.inner.CompareSwap(ctx, org, old, next)
}
