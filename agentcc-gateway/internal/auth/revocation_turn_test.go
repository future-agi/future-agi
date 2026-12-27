package auth

import (
	"context"
	"errors"
	"sync/atomic"
	"testing"
	"testing/synctest"
	"time"
)

// waitTurn gives a turn after wait, and counts those that are out.
func waitTurn(wait time.Duration, out *int) func(context.Context) (func(), error) {
	return func(context.Context) (func(), error) {
		time.Sleep(wait)
		*out++
		return func() { *out-- }, nil
	}
}

func TestACheckHasItsWholeTimeAfterTheWaitForATurn(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		ks, out := revocationCheckStore(t), 0
		ks.SetRevocationCheckTurn(waitTurn(3*time.Second, &out))
		bindRevocationCheck(t, ks, func(ctx context.Context, _ string) (bool, error) {
			if end, _ := ctx.Deadline(); time.Until(end) != time.Second {
				t.Errorf("the check has %s, want 1s", time.Until(end))
			}
			if out != 1 {
				t.Errorf("%d turns are out during the check, want 1", out)
			}
			return false, nil
		})
		ctx := WithRequestRevocation(t.Context())
		mustAuthenticate(t, ks, ctx, "synthetic-target-credential")
		kept := ctx.Value(requestRevocationKey{}).(*requestRevocation)
		if left := time.Until(kept.freshUntil); left != time.Second {
			t.Errorf("the answer is fresh for %s, want 1s from the start of the check", left)
		}
		if out != 0 {
			t.Errorf("%d turns were not given back", out)
		}
	})
}

func TestAKeyRevokedDuringTheWaitForATurnIsRefused(t *testing.T) {
	for name, byAuthority := range map[string]bool{"in the shared store": true, "in this gateway": false} {
		t.Run(name, func(t *testing.T) {
			synctest.Test(t, func(t *testing.T) {
				ks, out := revocationCheckStore(t), 0
				var revoked atomic.Bool
				ks.SetRevocationCheckTurn(waitTurn(3*time.Second, &out))
				bindRevocationCheck(t, ks, func(context.Context, string) (bool, error) { return revoked.Load(), nil })
				time.AfterFunc(2*time.Second, func() {
					if byAuthority {
						revoked.Store(true)
					} else {
						ks.ApplyRevocation("sha256:" + HashKey("synthetic-target-credential"))
					}
				})
				if key, err := ks.AuthenticateContext(t.Context(), "synthetic-target-credential"); key != nil || err != nil {
					t.Errorf("key = %v, err = %v, want the key refused as revoked", key, err)
				}
			})
		})
	}
}

func TestWithoutATurnTheKeyIsNotAdmitted(t *testing.T) {
	ks := revocationCheckStore(t)
	ks.SetRevocationCheckTurn(func(context.Context) (func(), error) { return nil, errors.New("none is free") })
	bindRevocationCheck(t, ks, func(context.Context, string) (bool, error) {
		t.Error("the store was asked without a turn")
		return false, nil
	})
	if key, err := ks.AuthenticateContext(t.Context(), "synthetic-target-credential"); key != nil || !errors.Is(err, ErrAuthStoreUnavailable) {
		t.Errorf("key = %v, err = %v, want ErrAuthStoreUnavailable", key, err)
	}
}

func TestACheckThatPanicsGivesItsTurnBack(t *testing.T) {
	ks, out := revocationCheckStore(t), 0
	ks.SetRevocationCheckTurn(waitTurn(0, &out))
	bindRevocationCheck(t, ks, func(context.Context, string) (bool, error) { panic("synthetic") })
	func() {
		defer func() { _ = recover() }()
		_, _ = ks.AuthenticateContext(t.Context(), "synthetic-target-credential")
	}()
	if out != 0 {
		t.Errorf("%d turns were not given back", out)
	}
}
