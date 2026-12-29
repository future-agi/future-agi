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
