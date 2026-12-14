package auth

import (
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/config"
)

func TestEphemeralKeyExpiryAndSyncPreservation(t *testing.T) {
	ks := NewKeyStore(config.AuthConfig{Enabled: true})

	// Create an active ephemeral sandbox key with TTL via metadata.
	activeKey, activeRaw := ks.Create("sandbox-active", "org-1", nil, nil, map[string]string{
		"ephemeral":        "true",
		"ttl_seconds":      "60",
		"budget_limit_usd": "2.50",
	})
	if activeKey.Source != "ephemeral" {
		t.Fatalf("expected Source=ephemeral, got %q", activeKey.Source)
	}
	if activeKey.ExpiresAt == nil || time.Until(*activeKey.ExpiresAt) <= 0 {
		t.Fatalf("expected positive ExpiresAt, got %v", activeKey.ExpiresAt)
	}

	// Create an already-expired ephemeral key via metadata.expires_at.
	past := time.Now().Add(-10 * time.Second).UTC().Format(time.RFC3339)
	expiredKey, expiredRaw := ks.Create("sandbox-expired", "org-1", nil, nil, map[string]string{
		"ephemeral":  "true",
		"expires_at": past,
	})

	// Expired key MUST be refused by Authenticate.
	if got := ks.Authenticate(expiredRaw); got != nil {
		t.Fatalf("expected expired ephemeral key %s to fail Authenticate, got %+v", expiredKey.ID, got)
	}
	// Active ephemeral key authenticates.
	if got := ks.Authenticate(activeRaw); got == nil {
		t.Fatalf("expected active ephemeral key to authenticate")
	}

	// SyncFromHashes (periodic control-plane sync) MUST preserve active ephemeral keys
	// and prune expired ephemeral keys.
	ks.SyncFromHashes([]SyncedKey{{
		ID:      "synced-1",
		Name:    "org-key",
		Owner:   "org-1",
		KeyHash: HashKey("sk-synced-1"),
	}})

	if got := ks.Authenticate(activeRaw); got == nil {
		t.Fatalf("expected active ephemeral key to survive SyncFromHashes")
	}
	if got := ks.Get(expiredKey.ID); got != nil {
		t.Fatalf("expected expired ephemeral key to be pruned during SyncFromHashes, got %+v", got)
	}
}
