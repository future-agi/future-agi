package auth

import (
	"context"
	"errors"
	"testing"
	"time"
)

const requestKey = "synthetic-target-credential"

// countedAuthority binds an authority that counts its reads and gives answer.
func countedAuthority(ks *KeyStore, reads *int, answer func() (bool, error)) {
	ks.SetRevocationIdentityCheck(func(context.Context, string, string) (bool, error) {
		*reads++
		return answer()
	})
}

func active() (bool, error) { return false, nil }

func mustAuthenticate(t *testing.T, ks *KeyStore, ctx context.Context, key string) {
	t.Helper()
	if k, err := ks.AuthenticateContext(ctx, key); k == nil || err != nil {
		t.Fatalf("key = %v, err = %v; want the key", k, err)
	}
}

func TestOneRequestReadsTheAuthorityOnce(t *testing.T) {
	ks, reads, revoked := revocationCheckStore(t), 0, false
	countedAuthority(ks, &reads, func() (bool, error) { return revoked, nil })
	ctx := WithRequestRevocation(context.Background())
	for range 3 {
		mustAuthenticate(t, ks, ctx, requestKey)
	}
	if reads != 1 {
		t.Fatalf("one request read the authority %d times, want 1", reads)
	}
	mustAuthenticate(t, ks, ctx, "synthetic-other-credential")
	if reads != 2 {
		t.Fatalf("another key in the request: %d reads, want 2", reads)
	}
	revoked = true
	if k, err := ks.AuthenticateContext(WithRequestRevocation(context.Background()), requestKey); k != nil || err != nil {
		t.Fatalf("next request after a revoke: key = %v, err = %v; want none", k, err)
	}
}

func TestWithoutARequestEveryCheckReadsTheAuthority(t *testing.T) {
	ks, reads := revocationCheckStore(t), 0
	countedAuthority(ks, &reads, active)
	for range 3 {
		mustAuthenticate(t, ks, context.Background(), requestKey)
	}
	if reads != 3 {
		t.Fatalf("%d reads, want 3", reads)
	}
}

func TestALocalRevokeHoldsWithinTheRequest(t *testing.T) {
	ks, reads := revocationCheckStore(t), 0
	countedAuthority(ks, &reads, active)
	ctx := WithRequestRevocation(context.Background())
	mustAuthenticate(t, ks, ctx, requestKey)
	if !ks.Revoke("synthetic-target") {
		t.Fatal("key not revoked")
	}
	if k, err := ks.AuthenticateContext(ctx, requestKey); k != nil || err != nil {
		t.Fatalf("key = %v, err = %v; want none", k, err)
	}
}

func TestANewAuthorityIsAskedWithinTheRequest(t *testing.T) {
	ks, before, after := revocationCheckStore(t), 0, 0
	countedAuthority(ks, &before, active)
	ctx := WithRequestRevocation(context.Background())
	mustAuthenticate(t, ks, ctx, requestKey)
	countedAuthority(ks, &after, active)
	mustAuthenticate(t, ks, ctx, requestKey)
	if before != 1 || after != 1 {
		t.Fatalf("reads = %d and %d, want 1 of each authority", before, after)
	}
}

func TestOnlyAGoodAnswerIsKept(t *testing.T) {
	for name, first := range map[string]struct {
		revoked bool
		err     error
	}{"revoked": {revoked: true}, "error": {err: errors.New("store down")}} {
		t.Run(name, func(t *testing.T) {
			ks, reads := revocationCheckStore(t), 0
			countedAuthority(ks, &reads, func() (bool, error) {
				if reads == 1 {
					return first.revoked, first.err
				}
				return false, nil
			})
			ctx := WithRequestRevocation(context.Background())
			if k, err := ks.AuthenticateContext(ctx, requestKey); k != nil || errors.Is(err, ErrAuthStoreUnavailable) != (first.err != nil) {
				t.Fatalf("first check: key = %v, err = %v", k, err)
			}
			mustAuthenticate(t, ks, ctx, requestKey)
			if reads != 2 {
				t.Fatalf("%d reads, want 2", reads)
			}
		})
	}
}

// The other revocation check has no answer to keep, so it runs every time.
func TestTheSecondCheckRunsEachTime(t *testing.T) {
	ks, reads, second := revocationCheckStore(t), 0, 0
	countedAuthority(ks, &reads, active)
	ks.SetRevocationChecker(func(context.Context, *APIKey) (bool, error) { second++; return second == 3, nil })
	ctx := WithRequestRevocation(context.Background())
	mustAuthenticate(t, ks, ctx, requestKey)
	mustAuthenticate(t, ks, ctx, requestKey)
	if k, _ := ks.AuthenticateContext(ctx, requestKey); k != nil || reads != 1 || second != 3 {
		t.Fatalf("key = %v, reads = %d, second check ran %d times; want none, 1, 3", k, reads, second)
	}
}

func TestAKeptAnswerThatRunsOutIsAskedAgain(t *testing.T) {
	ks, reads := revocationCheckStore(t), 0
	countedAuthority(ks, &reads, active)
	ctx := WithRequestRevocation(context.Background())
	mustAuthenticate(t, ks, ctx, requestKey)
	kept := ctx.Value(requestRevocationKey{}).(*requestRevocation)

	// Before the check starts.
	kept.freshUntil = time.Now()
	mustAuthenticate(t, ks, ctx, requestKey)
	if reads != 2 {
		t.Fatalf("a stale answer: %d reads, want 2", reads)
	}

	// While the check runs: a good key must not get a 503.
	soon := time.Now().Add(200 * time.Millisecond)
	kept.freshUntil = soon
	waited := false
	ks.SetRevocationChecker(func(context.Context, *APIKey) (bool, error) {
		if !waited {
			waited = true
			time.Sleep(time.Until(soon) + time.Millisecond)
		}
		return false, nil
	})
	mustAuthenticate(t, ks, ctx, requestKey)
	if reads != 3 {
		t.Fatalf("an answer that ran out during the check: %d reads, want 3", reads)
	}
}

func TestAKeptAnswerIsFreshFromTheStartOfItsRead(t *testing.T) {
	ks, reads := revocationCheckStore(t), 0
	var answered time.Time
	countedAuthority(ks, &reads, func() (bool, error) {
		time.Sleep(50 * time.Millisecond)
		answered = time.Now()
		return false, nil
	})
	ctx := WithRequestRevocation(context.Background())
	mustAuthenticate(t, ks, ctx, requestKey)
	kept := ctx.Value(requestRevocationKey{}).(*requestRevocation)
	if left := kept.freshUntil.Sub(answered); left > 950*time.Millisecond {
		t.Fatalf("the answer is fresh for %s after it arrived, want at most 950ms", left)
	}
}
