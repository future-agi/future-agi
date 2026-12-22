package auth

import (
	"context"
	"errors"
	"testing"
	"time"
)

// A revocation authority that does not answer before its deadline has not
// revoked the key: AuthenticateContext reports the store as unavailable (503),
// never a nil key that the caller answers with 401.
func TestAuthenticateContextDeadlineIsStoreUnavailable(t *testing.T) {
	ks := revocationCheckStore(t)
	bindRevocationCheck(t, ks, func(ctx context.Context, _ string) (bool, error) {
		<-ctx.Done()
		return false, nil
	})
	key, err := ks.AuthenticateContext(context.Background(), "synthetic-target-credential")
	if key != nil {
		t.Fatal("a key whose revocation state is unknown was admitted")
	}
	if !errors.Is(err, ErrAuthStoreUnavailable) {
		t.Fatalf("err = %v, want ErrAuthStoreUnavailable", err)
	}
}

// An authority answer that goes stale while waiting for the store lock is
// also a retryable store failure, not a 401.
func TestAuthenticateContextStaleAnswerIsStoreUnavailable(t *testing.T) {
	ks := revocationCheckStore(t)
	entered := make(chan time.Time, 1)
	release, returning := make(chan struct{}), make(chan struct{})
	bindRevocationCheck(t, ks, func(ctx context.Context, _ string) (bool, error) {
		deadline, _ := ctx.Deadline()
		entered <- deadline
		<-release
		close(returning)
		return false, nil
	})
	type result struct {
		key *APIKey
		err error
	}
	done := make(chan result, 1)
	go func() {
		key, err := ks.AuthenticateContext(context.Background(), "synthetic-target-credential")
		done <- result{key, err}
	}()
	deadline := <-entered
	ks.mu.Lock()
	close(release)
	<-returning
	time.Sleep(time.Until(deadline) + 50*time.Millisecond)
	ks.mu.Unlock()
	select {
	case got := <-done:
		if got.key != nil {
			t.Fatal("stale authority result admitted")
		}
		if !errors.Is(got.err, ErrAuthStoreUnavailable) {
			t.Fatalf("err = %v, want ErrAuthStoreUnavailable", got.err)
		}
	case <-time.After(3 * time.Second):
		t.Fatal("authentication did not finish")
	}
}

// A definite revocation stays a revocation (401), with no error.
func TestAuthenticateContextRevokedIsNotStoreUnavailable(t *testing.T) {
	ks := revocationCheckStore(t)
	bindRevocationCheck(t, ks, func(context.Context, string) (bool, error) { return true, nil })
	key, err := ks.AuthenticateContext(context.Background(), "synthetic-target-credential")
	if key != nil || err != nil {
		t.Fatalf("revoked key: key=%v err=%v, want nil, nil", key, err)
	}
}

// The caller's own time limit does not cut the check short, so it cannot look
// like a store failure: the check runs to its answer on its own timeout, and
// that answer decides. A key is never admitted without one.
func TestAuthenticateContextCheckOutlivesTheCallersDeadline(t *testing.T) {
	expired, cancel := context.WithDeadline(context.Background(), time.Now().Add(-time.Second))
	defer cancel()
	for _, tc := range []struct {
		name     string
		check    func(context.Context) (bool, error)
		admitted bool
		err      error
	}{
		{"active", func(ctx context.Context) (bool, error) { return false, ctx.Err() }, true, nil},
		{"revoked", func(ctx context.Context) (bool, error) { return true, ctx.Err() }, false, nil},
		{"no answer", func(ctx context.Context) (bool, error) { <-ctx.Done(); return false, ctx.Err() }, false, ErrAuthStoreUnavailable},
	} {
		t.Run(tc.name, func(t *testing.T) {
			ks := revocationCheckStore(t)
			bindRevocationCheck(t, ks, func(ctx context.Context, _ string) (bool, error) { return tc.check(ctx) })
			key, err := ks.AuthenticateContext(expired, "synthetic-target-credential")
			if (key != nil) != tc.admitted || !errors.Is(err, tc.err) {
				t.Fatalf("admitted=%v err=%v, want admitted=%v err=%v", key != nil, err, tc.admitted, tc.err)
			}
		})
	}
}
