package redisstate

import (
	"context"
	"os"
	"strconv"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/auth"
)

// The copy of a key that is changed is written anew with all its settings, lasts no
// longer than the key, and goes when the change ends the key.
func TestTheSharedCopyFollowsTheExpiry(t *testing.T) {
	_, rdb, prefix := signalTestStore(t)
	db, _ := strconv.Atoi(os.Getenv("TEST_REDIS_DB"))
	client, err := NewClient(Config{Address: redisAddr(), DB: db, Timeout: time.Second})
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { client.Close() })
	store, ctx := NewSharedKeyStore(client, prefix), context.Background()
	key := &auth.APIKey{ID: "k1", KeyHash: auth.HashKey("sk-shared"), Status: "active", KeyType: auth.KeyTypePlatformSandbox, AllowedModels: []string{"a", "b"}}
	save := func(expires *time.Time) (*auth.APIKey, time.Duration) {
		t.Helper()
		key.ExpiresAt = expires
		if err := store.Save(ctx, key); err != nil {
			t.Fatal(err)
		}
		shared, err := store.Lookup(ctx, key.KeyHash)
		if err != nil {
			t.Fatal(err)
		}
		return shared, rdb.TTL(ctx, store.key(key.KeyHash)).Val()
	}
	if shared, life := save(nil); shared == nil || shared.ExpiresAt != nil || shared.KeyType != auth.KeyTypePlatformSandbox || life > auth.SharedKeyCopyLife || life < auth.SharedKeyCopyLife-time.Minute {
		t.Errorf("without an expiry: %+v for %s", shared, life)
	}
	soon := time.Now().Add(time.Minute)
	key.AllowedModels = []string{"a"}
	if shared, life := save(&soon); shared == nil || shared.ExpiresAt == nil || !shared.ExpiresAt.Equal(soon) || len(shared.AllowedModels) != 1 || life > time.Minute {
		t.Errorf("with an expiry: %+v for %s", shared, life)
	}
	past := time.Now().Add(-time.Second)
	if shared, _ := save(&past); shared != nil {
		t.Errorf("an expired key leaves a copy: %+v", shared)
	}
	// Limits that the metadata gives are left to the metadata. The operator's go along.
	key.RateLimitRPM, key.RateLimitTPM = 7, 900
	for source, rpm := range map[string]int{"sync": 0, "ephemeral": 0, "config": 7} {
		key.Source = source
		if shared, _ := save(nil); shared == nil || shared.RateLimitRPM != rpm || shared.RateLimitTPM != rpm/7*900 {
			t.Errorf("a key of source %q: %+v, want %d requests per minute", source, shared, rpm)
		}
	}
}

func TestSharedKeySaveTTL(t *testing.T) {
	store := NewSharedKeyStore(nil, "test:")
	now := time.Date(2026, 12, 29, 6, 0, 0, 0, time.UTC)
	at := func(d time.Duration) *time.Time {
		ts := now.Add(d)
		return &ts
	}

	cases := []struct {
		name      string
		source    string
		expiresAt *time.Time
		wantTTL   time.Duration
		wantOK    bool
	}{
		{
			name:      "ephemeral key keeps 2h expiry instead of clamping to 15m",
			source:    "ephemeral",
			expiresAt: at(2 * time.Hour),
			wantTTL:   2 * time.Hour,
			wantOK:    true,
		},
		{
			name:      "ephemeral key caps 48h expiry at 24h",
			source:    "ephemeral",
			expiresAt: at(48 * time.Hour),
			wantTTL:   MaxEphemeralSharedKeyTTL,
			wantOK:    true,
		},
		{
			name:      "ephemeral key shorter than default uses remaining time",
			source:    "ephemeral",
			expiresAt: at(5 * time.Minute),
			wantTTL:   5 * time.Minute,
			wantOK:    true,
		},
		{
			name:      "ephemeral key without expiry stays bounded by default TTL",
			source:    "ephemeral",
			expiresAt: nil,
			wantTTL:   DefaultSharedCreatedKeyTTL,
			wantOK:    true,
		},
		{
			name:      "expired ephemeral key is not saved",
			source:    "ephemeral",
			expiresAt: at(-time.Second),
			wantTTL:   0,
			wantOK:    false,
		},
		{
			name:      "ephemeral key expiring at now is not saved",
			source:    "ephemeral",
			expiresAt: at(0),
			wantTTL:   0,
			wantOK:    false,
		},
		{
			name:      "sync key with 2h expiry stays clamped to default 15m",
			source:    "sync",
			expiresAt: at(2 * time.Hour),
			wantTTL:   DefaultSharedCreatedKeyTTL,
			wantOK:    true,
		},
		{
			name:      "config key with 2h expiry stays clamped to default 15m",
			source:    "config",
			expiresAt: at(2 * time.Hour),
			wantTTL:   DefaultSharedCreatedKeyTTL,
			wantOK:    true,
		},
		{
			name:      "empty-source key with 2h expiry stays clamped to default 15m",
			source:    "",
			expiresAt: at(2 * time.Hour),
			wantTTL:   DefaultSharedCreatedKeyTTL,
			wantOK:    true,
		},
		{
			name:      "non-ephemeral key shorter than default uses remaining time",
			source:    "sync",
			expiresAt: at(time.Minute),
			wantTTL:   time.Minute,
			wantOK:    true,
		},
		{
			name:      "expired non-ephemeral key is not saved",
			source:    "sync",
			expiresAt: at(-time.Second),
			wantTTL:   0,
			wantOK:    false,
		},
	}

	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			gotTTL, gotOK := store.saveTTL(&auth.APIKey{
				ID:        "k1",
				KeyHash:   auth.HashKey("sk-test"),
				Source:    tc.source,
				ExpiresAt: tc.expiresAt,
			}, now)
			if gotOK != tc.wantOK || gotTTL != tc.wantTTL {
				t.Fatalf("saveTTL(%q, %v) = (%s, %v), want (%s, %v)", tc.source, tc.expiresAt, gotTTL, gotOK, tc.wantTTL, tc.wantOK)
			}
		})
	}
}

func TestEphemeralSharedCopyKeepsExpiryUpToCap(t *testing.T) {
	_, rdb, prefix := signalTestStore(t)
	db, _ := strconv.Atoi(os.Getenv("TEST_REDIS_DB"))
	client, err := NewClient(Config{Address: redisAddr(), DB: db, Timeout: time.Second})
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { client.Close() })
	store, ctx := NewSharedKeyStore(client, prefix), context.Background()

	save := func(source string, expires *time.Time) (*auth.APIKey, time.Duration) {
		t.Helper()
		key := &auth.APIKey{
			ID:        "k-" + source,
			KeyHash:   auth.HashKey("sk-" + source),
			Status:    "active",
			Source:    source,
			ExpiresAt: expires,
		}
		if err := store.Save(ctx, key); err != nil {
			t.Fatal(err)
		}
		shared, err := store.Lookup(ctx, key.KeyHash)
		if err != nil {
			t.Fatal(err)
		}
		return shared, rdb.TTL(ctx, store.key(key.KeyHash)).Val()
	}

	twoHours := time.Now().Add(2 * time.Hour)
	if shared, life := save("ephemeral", &twoHours); shared == nil || life < 2*time.Hour-time.Minute || life > 2*time.Hour {
		t.Errorf("ephemeral 2h copy: shared=%+v ttl=%s", shared, life)
	}

	twoDays := time.Now().Add(48 * time.Hour)
	if shared, life := save("ephemeral", &twoDays); shared == nil || life < MaxEphemeralSharedKeyTTL-time.Minute || life > MaxEphemeralSharedKeyTTL {
		t.Errorf("ephemeral 48h copy: shared=%+v ttl=%s", shared, life)
	}

	if shared, life := save("sync", &twoHours); shared == nil || life > auth.SharedKeyCopyLife || life < auth.SharedKeyCopyLife-time.Minute {
		t.Errorf("sync 2h copy: shared=%+v ttl=%s", shared, life)
	}

	past := time.Now().Add(-time.Second)
	if shared, _ := save("ephemeral", &past); shared != nil {
		t.Errorf("expired ephemeral key left a copy: %+v", shared)
	}
}
