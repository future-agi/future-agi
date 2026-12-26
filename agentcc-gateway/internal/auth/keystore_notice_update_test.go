package auth

import (
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/config"
)

func TestLoadFromHashes_AppliesPrefixAndExpiryUpdatesOnNotice(t *testing.T) {
	now := time.Date(2030, 5, 1, 12, 0, 0, 0, time.UTC)
	ks := NewKeyStore(config.AuthConfig{})
	ks.SetClock(func() time.Time { return now })

	raw := "sk-agentcc-notice-key-1"
	hash := HashKey(raw)
	initialExpiry := now.Add(24 * time.Hour)
	if n := ks.LoadFromHashes([]SyncedKey{{
		ID:        "key_notice_1",
		Name:      "notice-key",
		KeyHash:   hash,
		KeyPrefix: "sk-old",
		ExpiresAt: &initialExpiry,
	}}); n != 1 {
		t.Fatalf("initial LoadFromHashes = %d, want 1", n)
	}

	updatedExpiry := now.Add(2 * time.Hour)
	ks.LoadFromHashes([]SyncedKey{{
		ID:        "key_notice_1",
		Name:      "notice-key",
		KeyHash:   hash,
		KeyPrefix: "sk-new",
		ExpiresAt: &updatedExpiry,
	}})

	got := ks.Get("key_notice_1")
	if got == nil {
		t.Fatal("key missing after notice update")
	}
	if got.KeyPrefix != "sk-new" {
		t.Errorf("KeyPrefix = %q, want %q", got.KeyPrefix, "sk-new")
	}
	if got.ExpiresAt == nil || !got.ExpiresAt.Equal(updatedExpiry) {
		t.Errorf("ExpiresAt = %v, want %v", got.ExpiresAt, updatedExpiry)
	}
}

func TestLoadFromHashes_AppliesImmediateHashRotationOnNotice(t *testing.T) {
	now := time.Date(2030, 5, 1, 12, 0, 0, 0, time.UTC)
	ks := NewKeyStore(config.AuthConfig{})
	ks.SetClock(func() time.Time { return now })

	oldRaw := "sk-agentcc-rotate-old"
	newRaw := "sk-agentcc-rotate-new"
	oldHash := HashKey(oldRaw)
	newHash := HashKey(newRaw)
	if n := ks.LoadFromHashes([]SyncedKey{{
		ID:        "key_rotate_now",
		Name:      "rotate-now",
		KeyHash:   oldHash,
		KeyPrefix: "sk-old",
	}}); n != 1 {
		t.Fatalf("initial LoadFromHashes = %d, want 1", n)
	}

	newExpiry := now.Add(48 * time.Hour)
	if n := ks.LoadFromHashes([]SyncedKey{{
		ID:          "key_rotate_now",
		Name:        "rotate-now",
		KeyHash:     newHash,
		KeyPrefix:   "sk-new",
		PrevKeyHash: oldHash,
		ExpiresAt:   &newExpiry,
	}}); n != 1 {
		t.Fatalf("rotation LoadFromHashes = %d, want 1", n)
	}

	if ks.Authenticate(oldRaw) != nil {
		t.Error("old secret still authenticated after immediate zero-grace rotation")
	}
	got := ks.Authenticate(newRaw)
	if got == nil {
		t.Fatal("new secret failed to authenticate after notice rotation")
	}
	if got.ID != "key_rotate_now" || got.KeyPrefix != "sk-new" {
		t.Errorf("got = (%q, %q), want (%q, %q)", got.ID, got.KeyPrefix, "key_rotate_now", "sk-new")
	}
	if got.ExpiresAt == nil || !got.ExpiresAt.Equal(newExpiry) {
		t.Errorf("ExpiresAt = %v, want %v", got.ExpiresAt, newExpiry)
	}
}
