package auth

import (
	"context"
	"log/slog"
	"math/rand/v2"
	"time"
)

// Retry schedule of a key walk KeyWalks runs: the first retry after
// keyWalkFirstRetry, doubling up to keyWalkMaxRetry, each spread by up to 10%
// either way. Variables so tests can shorten them.
var (
	keyWalkFirstRetry = 2 * time.Second
	keyWalkMaxRetry   = 30 * time.Second
)

// KeyWalks runs key walks on request, one at a time. The key notice
// subscriber requests one after every (re)subscribe: notices broadcast while
// it was not subscribed are lost, and a walk that begins after the subscribe
// reads every change they carried. Requests made before a walk begins
// collapse into that walk; one made while a walk runs gets one more walk
// after it, since the running walk may have read its pages before the change
// the request covers. A walk that fails is tried again with jittered backoff
// until it completes or the context ends.
type KeyWalks struct {
	requests chan struct{}
	walk     func(ctx context.Context) error
}

// NewKeyWalks returns KeyWalks that walk the key set of the control plane at
// baseURL into ks (see SyncKeysFromControlPlane). Call Run in a goroutine for
// the walks to happen.
func NewKeyWalks(baseURL, adminToken string, ks *KeyStore) *KeyWalks {
	return newKeyWalks(func(ctx context.Context) error {
		return SyncKeysFromControlPlane(ctx, baseURL, adminToken, ks)
	})
}

func newKeyWalks(walk func(ctx context.Context) error) *KeyWalks {
	return &KeyWalks{requests: make(chan struct{}, 1), walk: walk}
}

// Request asks for one key walk that begins after this call. It never
// blocks.
func (k *KeyWalks) Request() {
	select {
	case k.requests <- struct{}{}:
	default:
	}
}

// Run walks the key set once for each batch of requests, until ctx ends.
// Blocks; run it in a goroutine.
func (k *KeyWalks) Run(ctx context.Context) {
	for {
		select {
		case <-ctx.Done():
			return
		case <-k.requests:
		}
		k.walkUntilDone(ctx)
	}
}

// walkUntilDone walks the key set, trying again until a walk completes or
// ctx ends. A request made before an attempt begins is covered by it.
func (k *KeyWalks) walkUntilDone(ctx context.Context) {
	wait := keyWalkFirstRetry
	for attempt := 1; ; attempt++ {
		select {
		case <-k.requests:
		default:
		}
		err := k.walk(ctx)
		if err == nil {
			slog.Info("key walk after subscribe completed", "attempts", attempt)
			return
		}
		if ctx.Err() != nil {
			return
		}
		sleep := keyWalkJittered(wait)
		slog.Info("key walk after subscribe failed, retrying",
			"attempt", attempt, "retry_in", sleep.Round(time.Millisecond).String(), "error", err)
		select {
		case <-ctx.Done():
			return
		case <-time.After(sleep):
		}
		wait = min(wait*2, keyWalkMaxRetry)
	}
}

// keyWalkJittered returns d spread by up to 10% either way, so replicas that
// reconnect together do not walk the control plane in lockstep.
func keyWalkJittered(d time.Duration) time.Duration {
	spread := d / 5
	if spread <= 0 {
		return d
	}
	return d - spread/2 + rand.N(spread)
}
