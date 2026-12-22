package auth

import (
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/config"
)

func TestNewKeyStoreRefusesMalformedExpiresAt(t *testing.T) {
	badRaw := "sk-agentcc-malformed-expiry-key-0001"
	goodRaw := "sk-agentcc-valid-expiry-key-0002"
	future := time.Now().UTC().Add(2 * time.Hour).Truncate(time.Second)

	ks := NewKeyStore(config.AuthConfig{
		Keys: []config.AuthKeyConfig{
			{
				Key:       badRaw,
				Name:      "bad-expiry",
				KeyType:   "byok",
				ExpiresAt: "2027-99-99 not-rfc3339",
			},
			{
				Key:       goodRaw,
				Name:      "good-expiry",
				KeyType:   "byok",
				ExpiresAt: future.Format(time.RFC3339),
			},
		},
	})

	if got := ks.Authenticate(badRaw); got != nil {
		t.Fatalf("malformed expires_at key authenticated as %+v, want nil", got)
	}
	if ks.configRefused["invalid_expires_at"] != 1 {
		t.Fatalf("configRefused[invalid_expires_at] = %d, want 1", ks.configRefused["invalid_expires_at"])
	}

	got := ks.Authenticate(goodRaw)
	if got == nil {
		t.Fatalf("valid sibling key failed to authenticate")
	}
	if got.ExpiresAt == nil || !got.ExpiresAt.Equal(future) {
		t.Fatalf("valid sibling key ExpiresAt = %v, want %v", got.ExpiresAt, future)
	}
}

func TestNewKeyStoreControlPlaneRefusesMalformedExpiresAtBeforeSeedRegistration(t *testing.T) {
	badSeed := "sk-agentcc-cp-malformed-expiry-0001"
	ks := NewKeyStore(config.AuthConfig{
		Keys: []config.AuthKeyConfig{
			{
				Key:       badSeed,
				Name:      "bad-seed",
				KeyType:   "internal",
				ExpiresAt: "tomorrow",
			},
		},
	}, true)

	if got := ks.Authenticate(badSeed); got != nil {
		t.Fatalf("malformed expires_at seed key authenticated as %+v, want nil", got)
	}
	if len(ks.configSeeds) != 0 {
		t.Fatalf("malformed expires_at seed key entered configSeeds: %v", ks.configSeeds)
	}
	if ks.configRefused["invalid_expires_at"] != 1 {
		t.Fatalf("configRefused[invalid_expires_at] = %d, want 1", ks.configRefused["invalid_expires_at"])
	}
}
