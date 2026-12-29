package auth

import (
	"context"
	"errors"
	"fmt"
	"sync"
	"testing"
	"time"

	"github.com/alicebob/miniredis/v2"
	"github.com/jackc/pgx/v5/pgxpool"
	"github.com/redis/go-redis/v9"
)

type revocationTestResolver struct {
	mu      sync.Mutex
	enabled map[string]bool
	calls   int
}

func (r *revocationTestResolver) ValidateKey(_ context.Context, apiKey, secretKey string) (*ResolveResult, error) {
	r.mu.Lock()
	defer r.mu.Unlock()
	r.calls++
	if !r.enabled[CacheKey(apiKey, secretKey)] {
		return nil, nil
	}
	return &ResolveResult{
		OrgID:       "org-1",
		WorkspaceID: "ws-1",
		KeyType:     "system",
		Projects:    map[string]string{},
	}, nil
}

func (r *revocationTestResolver) ResolveProjects(_ context.Context, _, _ string, _ []string) (map[string]string, error) {
	return map[string]string{}, nil
}

func (r *revocationTestResolver) GetOrCreateProject(_ context.Context, _, _, name, _ string) (string, error) {
	return "proj-" + name, nil
}

func (r *revocationTestResolver) setEnabled(apiKey, secretKey string, enabled bool) {
	r.mu.Lock()
	defer r.mu.Unlock()
	r.enabled[CacheKey(apiKey, secretKey)] = enabled
}

// Verifies that when a Pub/Sub revocation message is missed, a durable
// revocation marker still forces eviction and rejection on both fresh and warm
// cache entries while an unrelated enabled key continues to authenticate.
func TestAuthenticate_DurableRevocationMarkerEvictsFreshAndWarmCache(t *testing.T) {
	for _, tc := range []struct {
		name     string
		cacheTTL time.Duration
		warmTTL  time.Duration
		backdate time.Duration
	}{
		{name: "fresh cache entry", cacheTTL: 5 * time.Minute, warmTTL: time.Hour, backdate: 0},
		{name: "warm cache entry", cacheTTL: 10 * time.Millisecond, warmTTL: time.Hour, backdate: 50 * time.Millisecond},
	} {
		t.Run(tc.name, func(t *testing.T) {
			ckDisabled := CacheKey("ak-disabled", "sk-disabled")
			ckEnabled := CacheKey("ak-enabled", "sk-enabled")
			resolver := &revocationTestResolver{
				enabled: map[string]bool{
					ckDisabled: true,
					ckEnabled:  true,
				},
			}
			a, err := NewWithResolver(Config{
				CacheTTL: tc.cacheTTL,
				WarmTTL:  tc.warmTTL,
			}, resolver, nil, nil)
			if err != nil {
				t.Fatalf("NewWithResolver: %v", err)
			}

			var mu sync.Mutex
			revokedAt := map[string]int64{}
			a.revokeCheckInterval = 0
			a.revokedChecker = func(_ context.Context, ck string) int64 {
				mu.Lock()
				defer mu.Unlock()
				return revokedAt[ck]
			}

			ctx := context.Background()
			if _, err := a.Authenticate(ctx, "ak-disabled", "sk-disabled"); err != nil {
				t.Fatalf("initial disabled-target auth failed: %v", err)
			}
			if _, err := a.Authenticate(ctx, "ak-enabled", "sk-enabled"); err != nil {
				t.Fatalf("initial enabled control auth failed: %v", err)
			}

			if tc.backdate > 0 {
				if val, ok := a.cache.m.Load(ckDisabled); ok {
					e := val.(*cacheEntry)
					e.fetchedAt = time.Now().Add(-tc.backdate)
				}
			}

			// Disable key in DB and record durable marker without delivering Pub/Sub.
			resolver.setEnabled("ak-disabled", "sk-disabled", false)
			mu.Lock()
			revokedAt[ckDisabled] = time.Now().UnixMilli() + 1
			mu.Unlock()

			res, err := a.Authenticate(ctx, "ak-disabled", "sk-disabled")
			if !errors.Is(err, ErrUnauthenticated) || res != nil {
				t.Fatalf("expected ErrUnauthenticated for disabled key, got res=%v err=%v", res, err)
			}
			if entry, _ := a.cache.peek(ckDisabled); entry != nil {
				t.Fatalf("disabled key must not remain cached after revocation")
			}

			// Unrelated enabled control key must still authenticate.
			if res, err := a.Authenticate(ctx, "ak-enabled", "sk-enabled"); err != nil || res == nil {
				t.Fatalf("unrelated enabled key failed: res=%v err=%v", res, err)
			}
		})
	}
}

// Verifies that PGResolver selects the primary (write) pool for credential
// validation whenever configured, falling back to read only when write is nil.
func TestPGResolver_CredentialPoolPrefersPrimary(t *testing.T) {
	readPool := &pgxpool.Pool{}
	writePool := &pgxpool.Pool{}

	rBoth := &PGResolver{read: readPool, write: writePool}
	if got := rBoth.credentialPool(); got != writePool {
		t.Fatalf("credentialPool() = %p, want write pool %p", got, writePool)
	}

	rReadOnly := &PGResolver{read: readPool}
	if got := rReadOnly.credentialPool(); got != readPool {
		t.Fatalf("credentialPool() without write = %p, want read pool %p", got, readPool)
	}
}

// Verifies that fresh L1 cache hits do not issue synchronous Redis checks on
// every request when revokeCheckInterval is positive, preventing a hot-key
// storm on high-RPS ingest traffic while still checking once the interval passes.
func TestAuthenticate_FreshHitsThrottleRevocationChecks(t *testing.T) {
	ck := CacheKey("ak-hot", "sk-hot")
	resolver := &revocationTestResolver{
		enabled: map[string]bool{ck: true},
	}
	a, err := NewWithResolver(Config{
		CacheTTL: 5 * time.Minute,
		WarmTTL:  time.Hour,
	}, resolver, nil, nil)
	if err != nil {
		t.Fatalf("NewWithResolver: %v", err)
	}
	a.revokeCheckInterval = 2 * time.Second

	var checks int
	a.revokedChecker = func(_ context.Context, _ string) int64 {
		checks++
		return 0
	}

	ctx := context.Background()
	if _, err := a.Authenticate(ctx, "ak-hot", "sk-hot"); err != nil {
		t.Fatalf("initial auth failed: %v", err)
	}
	for i := 0; i < 100; i++ {
		if _, err := a.Authenticate(ctx, "ak-hot", "sk-hot"); err != nil {
			t.Fatalf("fresh hit %d failed: %v", i, err)
		}
	}
	if checks != 0 {
		t.Fatalf("expected 0 revocation checks within 2s interval, got %d", checks)
	}

	// Simulate elapsed interval: next hit performs exactly one check.
	if val, ok := a.cache.m.Load(ck); ok {
		val.(*cacheEntry).lastRevokeCheckMs.Store(time.Now().Add(-3 * time.Second).UnixMilli())
	}
	if _, err := a.Authenticate(ctx, "ak-hot", "sk-hot"); err != nil {
		t.Fatalf("auth after interval failed: %v", err)
	}
	if checks != 1 {
		t.Fatalf("expected 1 revocation check after interval elapsed, got %d", checks)
	}
}

// Verifies that revoking by “apikey:<sha256(api_key)>“ evicts a previously
// cached key both via Redis Pub/Sub (WatchRevocations) and via the durable
// Redis marker (MGet), even when the revoker had no plaintext secret.
func TestAuthenticate_APIKeyRevocationTokenEvictsWithoutSecret(t *testing.T) {
	mr := miniredis.RunT(t)
	rdb := redis.NewClient(&redis.Options{Addr: mr.Addr()})
	defer rdb.Close()

	ckPubSub := CacheKey("ak-pubsub", "sk-pubsub")
	ckDurable := CacheKey("ak-durable", "sk-durable")
	ckControl := CacheKey("ak-control", "sk-control")
	resolver := &revocationTestResolver{
		enabled: map[string]bool{
			ckPubSub:  true,
			ckDurable: true,
			ckControl: true,
		},
	}
	a, err := NewWithResolver(Config{
		CacheTTL: 5 * time.Minute,
		WarmTTL:  time.Hour,
	}, resolver, rdb, nil)
	if err != nil {
		t.Fatalf("NewWithResolver: %v", err)
	}
	a.revokeCheckInterval = 0

	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	go a.WatchRevocations(ctx)
	subDeadline := time.Now().Add(2 * time.Second)
	for time.Now().Before(subDeadline) {
		if counts, err := rdb.PubSubNumSub(ctx, revocationChannel).Result(); err == nil && counts[revocationChannel] >= 1 {
			break
		}
		time.Sleep(5 * time.Millisecond)
	}

	for _, pair := range [][2]string{
		{"ak-pubsub", "sk-pubsub"},
		{"ak-durable", "sk-durable"},
		{"ak-control", "sk-control"},
	} {
		if _, err := a.Authenticate(ctx, pair[0], pair[1]); err != nil {
			t.Fatalf("initial auth %s failed: %v", pair[0], err)
		}
	}

	// 1. Pub/Sub eviction using only apikey:<sha256(api_key)> (no secret).
	resolver.setEnabled("ak-pubsub", "sk-pubsub", false)
	if err := rdb.Publish(ctx, revocationChannel, APIKeyRevocationID("ak-pubsub")).Err(); err != nil {
		t.Fatalf("publish revocation: %v", err)
	}
	deadline := time.Now().Add(2 * time.Second)
	for time.Now().Before(deadline) {
		if entry, _ := a.cache.peek(ckPubSub); entry == nil {
			break
		}
		time.Sleep(10 * time.Millisecond)
	}
	if res, err := a.Authenticate(ctx, "ak-pubsub", "sk-pubsub"); !errors.Is(err, ErrUnauthenticated) || res != nil {
		t.Fatalf("expected ErrUnauthenticated after apikey: pub/sub revocation, got (%v, %v)", res, err)
	}

	// 2. Missed Pub/Sub + durable Redis marker keyed by apikey:<sha256(api_key)>.
	resolver.setEnabled("ak-durable", "sk-durable", false)
	if err := mr.Set(revokedKeyPrefix+APIKeyRevocationID("ak-durable"), fmt.Sprintf("%d", time.Now().UnixMilli()+1)); err != nil {
		t.Fatalf("set durable apikey revocation marker: %v", err)
	}
	if res, err := a.Authenticate(ctx, "ak-durable", "sk-durable"); !errors.Is(err, ErrUnauthenticated) || res != nil {
		t.Fatalf("expected ErrUnauthenticated after durable apikey: marker, got (%v, %v)", res, err)
	}
	if entry, _ := a.cache.peek(ckDurable); entry != nil {
		t.Fatalf("durable revoked entry stayed in cache")
	}

	// 3. Unrelated key continues authenticating from cache/DB.
	if res, err := a.Authenticate(ctx, "ak-control", "sk-control"); err != nil || res == nil {
		t.Fatalf("expected control key to stay valid, got (%v, %v)", res, err)
	}
}
