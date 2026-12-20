package credentials

import (
	"context"
	"errors"
	"sync"
	"sync/atomic"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/mcp"
)

type blockingTokenSource struct {
	calls   atomic.Int32
	started chan struct{}
	release chan struct{}
	tok     Token
}

func (s *blockingTokenSource) Fetch(_ context.Context, _ Key) (Token, error) {
	if s.calls.Add(1) == 1 {
		close(s.started)
	}
	<-s.release
	return s.tok, nil
}

// TestSharedOAuthSingleflight_NoThunderingHerdAndWaiterCancel proves:
//  1. 40 parallel callers requesting the same shared OAuth credential coalesce
//     into exactly 1 upstream Fetch (zero thundering herd).
//  2. A waiter whose request context cancels unblocks immediately instead of
//     hanging on the leader's slow refresh, without poisoning the leader or
//     other waiters.
func TestSharedOAuthSingleflight_NoThunderingHerdAndWaiterCancel(t *testing.T) {
	now := time.Now()
	src := &blockingTokenSource{
		started: make(chan struct{}),
		release: make(chan struct{}),
		tok: Token{
			AccessToken:       "fresh-oauth-access-token",
			ExpiresAt:         now.Add(10 * time.Minute),
			CredentialVersion: 1,
		},
	}
	codec, err := mcp.NewStateCodec([]string{"0123456789abcdef0123456789abcdef"}, true)
	if err != nil {
		t.Fatalf("NewStateCodec: %v", err)
	}
	resolver, err := NewResolver(ResolverOptions{
		Tokens: src,
		Codec:  codec,
		Now:    func() time.Time { return now },
	})
	if err != nil {
		t.Fatalf("NewResolver: %v", err)
	}
	shared := resolver.SharedAuth("org-sf", "srv-github")

	const total = 40
	var wg sync.WaitGroup
	errs := make([]error, total)
	tokens := make([]string, total)

	// Start leader first so we know a flight is active before launching waiter cancel test.
	wg.Add(1)
	go func() {
		defer wg.Done()
		hdr, err := shared.Header(context.Background())
		errs[0] = err
		if hdr != nil {
			tokens[0] = hdr.Get("Authorization")
		}
	}()
	<-src.started

	// Launch a waiter that cancels while the flight is in progress.
	cancelCtx, cancel := context.WithTimeout(context.Background(), 25*time.Millisecond)
	defer cancel()
	cancelDone := make(chan error, 1)
	go func() {
		_, err := shared.Header(cancelCtx)
		cancelDone <- err
	}()

	// Launch 39 additional healthy concurrent waiters.
	for i := 1; i < total; i++ {
		wg.Add(1)
		go func(idx int) {
			defer wg.Done()
			hdr, err := shared.Header(context.Background())
			errs[idx] = err
			if hdr != nil {
				tokens[idx] = hdr.Get("Authorization")
			}
		}(i)
	}

	// The cancelled waiter must unblock promptly BEFORE the leader finishes.
	select {
	case err := <-cancelDone:
		if !errors.Is(err, ErrTokenChannel) {
			t.Fatalf("cancelled waiter err = %v, want ErrTokenChannel", err)
		}
	case <-time.After(500 * time.Millisecond):
		t.Fatal("cancelled singleflight waiter hung instead of unblocking on ctx.Done()")
	}

	// Release the single upstream OAuth refresh.
	close(src.release)
	wg.Wait()

	if got := src.calls.Load(); got != 1 {
		t.Fatalf("upstream OAuth Fetch calls = %d, want exactly 1 (zero thundering herd)", got)
	}
	for i := 0; i < total; i++ {
		if errs[i] != nil {
			t.Fatalf("caller %d error: %v", i, errs[i])
		}
		if tokens[i] != "Bearer fresh-oauth-access-token" {
			t.Fatalf("caller %d Authorization = %q, want Bearer fresh-oauth-access-token", i, tokens[i])
		}
	}
}
