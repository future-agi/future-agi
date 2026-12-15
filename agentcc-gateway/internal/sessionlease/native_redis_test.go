package sessionlease

import (
	"context"
	"fmt"
	"os"
	"testing"
	"time"

	"github.com/redis/go-redis/v9"
)

// Requires an isolated Redis. This fixture never flushes a database or deletes
// tombstones; the executor destroys the dedicated Redis instance afterward.
func nativeStore(t *testing.T) (*Store, Request) {
	t.Helper()
	addr := os.Getenv("TEST_REDIS_ADDR")
	if addr == "" {
		t.Skip("NOT_QUALIFIED: isolated real Redis fixture required")
	}
	s, err := NewSingle(redis.Options{Addr: addr}, fixturePolicy(), fixtureIDKey())
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { _ = s.Close() })
	r := fixtureRequest(fixtureID(t))
	r.Scope.OrgID = fmt.Sprintf("synthetic-%d", time.Now().UnixNano())
	return s, r
}
func TestNativeDuplicateRenewReleaseAndNoResurrection(t *testing.T) {
	s, r := nativeStore(t)
	ctx := context.Background()
	first, err := s.Acquire(ctx, r)
	if err != nil {
		t.Fatal(err)
	}
	second, err := s.Acquire(ctx, r)
	if err != nil {
		t.Fatal(err)
	}
	if !first.AbsoluteDeadline.Equal(second.AbsoluteDeadline) || !first.ExpiresAt.Equal(second.ExpiresAt) {
		t.Fatal("duplicate extended grant")
	}
	renewed, err := s.Renew(ctx, r.Binding, false)
	if err != nil {
		t.Fatal(err)
	}
	if !renewed.IdleDeadline.Equal(first.IdleDeadline) || !renewed.AbsoluteDeadline.Equal(first.AbsoluteDeadline) {
		t.Fatal("renew extended non-activity ceilings")
	}
	wrong := r.Binding
	wrong.Scope.WorkspaceID = "synthetic-other"
	if _, err := s.Renew(ctx, wrong, true); err != ErrBinding {
		t.Fatalf("cross-workspace: %v", err)
	}
	if err := s.Release(ctx, r.Binding); err != nil {
		t.Fatal(err)
	}
	if err := s.Release(ctx, r.Binding); err != nil {
		t.Fatal(err)
	}
	if _, err := s.Renew(ctx, r.Binding, true); err != ErrGone {
		t.Fatal("renew resurrected")
	}
	if _, err := s.Acquire(ctx, r); err != ErrGone {
		t.Fatal("acquire resurrected")
	}
}
func TestNativeSiblingQuotaAndReleaseBeforeAcquire(t *testing.T) {
	s, r := nativeStore(t)
	ctx := context.Background()
	if err := s.Release(ctx, r.Binding); err != nil {
		t.Fatal(err)
	}
	if _, err := s.Acquire(ctx, r); err != ErrGone {
		t.Fatal("late acquire survived release")
	}
	r.ID = fixtureID(t)
	if _, err := s.Acquire(ctx, r); err != nil {
		t.Fatal(err)
	}
	blocked := r
	blocked.ID = fixtureID(t)
	if _, err := s.Acquire(ctx, blocked); err != ErrCapacity {
		t.Fatalf("session cap: %v", err)
	}
	sibling := blocked
	sibling.ID = fixtureID(t)
	sibling.Scope.WorkspaceID += "-sibling"
	if _, err := s.Acquire(ctx, sibling); err != nil {
		t.Fatalf("sibling starvation: %v", err)
	}
	_ = s.Release(ctx, r.Binding)
	_ = s.Release(ctx, sibling.Binding)
}
func TestNativeExpiryAndPoison(t *testing.T) {
	s, r := nativeStore(t)
	ctx := context.Background()
	r.TTL = 25 * time.Millisecond
	if _, err := s.Acquire(ctx, r); err != nil {
		t.Fatal(err)
	}
	time.Sleep(40 * time.Millisecond)
	if _, err := s.Renew(ctx, r.Binding, true); err != ErrGone {
		t.Fatal("expired lease revived")
	}
	fresh := r
	fresh.ID = fixtureID(t)
	if _, err := s.Acquire(ctx, fresh); err != nil {
		t.Fatalf("expired occupancy retained: %v", err)
	}
	route := routeFor(fresh, s.policy)
	if _, err := s.eval(ctx, "return redis.call('SET',KEYS[1],'synthetic-poison')", []string{route.keys[6]}); err != nil {
		t.Fatal(err)
	}
	if _, err := s.Renew(ctx, fresh.Binding, true); err != ErrCorrupt {
		t.Fatalf("poison ignored: %v", err)
	}
}

func TestNativePolicyMismatchUsesCleanGuard(t *testing.T) {
	s, r := nativeStore(t) // Independent org/purpose: never shares the poison case.
	ctx := context.Background()
	if _, err := s.Acquire(ctx, r); err != nil {
		t.Fatal(err)
	}
	if err := s.Release(ctx, r.Binding); err != nil {
		t.Fatal(err)
	}
	// Prove same-policy admission works, with capacity free for the drift case.
	healthy := r
	healthy.ID = fixtureID(t)
	if _, err := s.Acquire(ctx, healthy); err != nil {
		t.Fatalf("clean same-policy control: %v", err)
	}
	if err := s.Release(ctx, healthy.Binding); err != nil {
		t.Fatal(err)
	}
	route := routeFor(r, s.policy)
	guard, err := s.eval(ctx, "return redis.call('EXISTS',KEYS[1])", []string{route.keys[6]})
	if err != nil || guard != int64(0) {
		t.Fatalf("policy fixture is poisoned: %v %v", guard, err)
	}
	digest, err := s.eval(ctx, "return redis.call('HGET',KEYS[1],'digest')", []string{route.keys[5]})
	if err != nil || digest != policyDigest(s.policy) {
		t.Fatalf("old policy not established: %v %v", digest, err)
	}
	other := *s
	other.policy.Version = "synthetic-other-policy"
	drift := r
	drift.ID = fixtureID(t)
	if _, err := other.Acquire(ctx, drift); err != ErrBinding {
		t.Fatalf("policy drift: got %v, want ErrBinding", err)
	}
}

// A released id is never admitted again: inside the id horizon its closed
// record refuses it, and once retention has expired every key it wrote, the
// id is past the horizon and refused without touching Redis, so Redis state
// stays bounded and no key for it is written again.
func TestNativeReleasedIDIsNeverAdmittedAfterRetention(t *testing.T) {
	s, r := nativeStore(t)
	ctx := context.Background()
	issued := time.Now()
	clock := issued
	s.now = func() time.Time { return clock }
	id, err := s.MintID()
	if err != nil {
		t.Fatal(err)
	}
	r.ID = id
	if _, err := s.Acquire(ctx, r); err != nil {
		t.Fatal(err)
	}
	if err := s.Release(ctx, r.Binding); err != nil {
		t.Fatal(err)
	}
	if _, err := s.Acquire(ctx, r); err != ErrGone {
		t.Fatalf("released id re-acquired inside the horizon: %v", err)
	}

	// Retention passes: every key this id wrote expires, as Redis expires
	// them RETENTION_MS after they were set.
	route := routeFor(r, s.policy)
	perID := []string{route.directoryKey(), route.keys[0], route.keys[1]}
	exists := func() int64 {
		t.Helper()
		n := int64(0)
		for _, k := range perID {
			v, err := s.eval(ctx, "return redis.call('EXISTS',KEYS[1])", []string{k})
			if err != nil {
				t.Fatal(err)
			}
			n += v.(int64)
		}
		return n
	}
	for _, k := range perID {
		if _, err := s.eval(ctx, "return redis.call('PEXPIRE',KEYS[1],1)", []string{k}); err != nil {
			t.Fatal(err)
		}
	}
	deadline := time.Now().Add(2 * time.Second)
	for exists() != 0 {
		if time.Now().After(deadline) {
			t.Fatal("per-id keys did not expire")
		}
		time.Sleep(5 * time.Millisecond)
	}
	clock = issued.Add(retention + time.Minute)
	if _, err := s.Acquire(ctx, r); err != ErrGone {
		t.Fatalf("released id re-admitted after its records expired: %v", err)
	}
	if n := exists(); n != 0 {
		t.Fatalf("refused acquire wrote %d per-id keys", n)
	}

	// Control: an id minted now is admitted.
	fresh := r
	if fresh.ID, err = s.MintID(); err != nil {
		t.Fatal(err)
	}
	if _, err := s.Acquire(ctx, fresh); err != nil {
		t.Fatalf("fresh id refused: %v", err)
	}
	if err := s.Release(ctx, fresh.Binding); err != nil {
		t.Fatal(err)
	}
}
