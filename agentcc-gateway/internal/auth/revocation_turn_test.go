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

func TestAnAnswerThatComesLate(t *testing.T) {
	type answer struct {
		after   time.Duration
		revoked bool
		err     error
	}
	const late = 1050 * time.Millisecond
	for name, c := range map[string]struct {
		answers  []answer
		leaves   time.Duration // when the caller leaves, 0 for never
		admitted bool
		err      error
	}{
		"is asked for once more":            {answers: []answer{{after: late}, {}}, admitted: true},
		"is refused the second time":        {answers: []answer{{after: late}, {after: late}}, err: ErrAuthStoreUnavailable},
		"refuses a revoked key at once":     {answers: []answer{{after: late, revoked: true}}},
		"refuses a key revoked since":       {answers: []answer{{after: late}, {revoked: true}}},
		"is not asked for after an error":   {answers: []answer{{after: late, err: errors.New("synthetic")}}, err: ErrAuthStoreUnavailable},
		"is not asked for after an end":     {answers: []answer{{after: late, err: context.DeadlineExceeded}}, err: ErrAuthStoreUnavailable},
		"is not asked for without a caller": {answers: []answer{{after: late}}, leaves: time.Second, err: ErrAuthStoreUnavailable},
	} {
		t.Run(name, func(t *testing.T) {
			synctest.Test(t, func(t *testing.T) {
				ks, out, turns, asked := revocationCheckStore(t), 0, 0, 0
				take := waitTurn(0, &out)
				ks.SetRevocationCheckTurn(func(ctx context.Context) (func(), error) { turns++; return take(ctx) })
				var last time.Time
				bindRevocationCheck(t, ks, func(ctx context.Context, _ string) (bool, error) {
					last = time.Now()
					if end, _ := ctx.Deadline(); time.Until(end) != time.Second {
						t.Errorf("question %d has %s, want 1s", asked+1, time.Until(end))
					}
					if asked++; asked > len(c.answers) {
						t.Fatalf("the store was asked %d times, want %d", asked, len(c.answers))
					}
					a := c.answers[asked-1]
					time.Sleep(a.after)
					return a.revoked, a.err
				})
				ctx, cancel := context.WithCancel(WithRequestRevocation(t.Context()))
				defer cancel()
				if c.leaves > 0 {
					time.AfterFunc(c.leaves, cancel)
				}
				key, err := ks.AuthenticateContext(ctx, "synthetic-target-credential")
				if (key != nil) != c.admitted || !errors.Is(err, c.err) {
					t.Errorf("key = %v, err = %v, want admitted %t, err %v", key, err, c.admitted, c.err)
				}
				if asked != len(c.answers) || turns != 1 || out != 0 {
					t.Errorf("%d questions in %d turns, %d not given back; want %d in 1, 0", asked, turns, out, len(c.answers))
				}
				if kept := ctx.Value(requestRevocationKey{}).(*requestRevocation); c.admitted && !kept.freshUntil.Equal(last.Add(time.Second)) {
					t.Errorf("the answer is fresh until %s, want 1s after the last question", kept.freshUntil.Sub(last))
				}
			})
		})
	}
}
