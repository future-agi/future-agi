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

// The metadata Django's sandbox_ephemeral_key sends for an RL session key, on
// a control-plane gateway: the key is created as ephemeral with the metadata
// expiry and the caller's identity, and keeps authenticating through a key
// sync that does not list it.
func TestEphemeralSandboxKeyFromDjangoMetadataOnControlPlane(t *testing.T) {
	ks := NewKeyStore(config.AuthConfig{Enabled: true}, true)
	const org = "2b1f3c4d-5e6f-4a7b-8c9d-0e1f2a3b4c5d"
	const user = "7c8d9e0f-1a2b-4c3d-8e4f-5a6b7c8d9e0f"
	exp := time.Now().Add(2 * time.Hour).UTC().Truncate(time.Microsecond)
	meta := map[string]string{
		"budget_limit_usd": "25.00",
		"budget_period":    "grant",
		"scope":            "simulate_sandbox",
		"run_id":           "rl-session-1",
		"ephemeral":        "true",
		"expires_at":       exp.Format("2006-01-02T15:04:05.000000-07:00"), // Python isoformat
		"ttl_seconds":      "7200",
		"max_spend_usd":    "25.00",
		"org_id":           org,
		"user_id":          user,
		"rl_session_id":    "1",
	}
	key, raw := ks.Create("sandbox-rl-session-1", "simulate-sandbox", []string{"gpt-4o-mini"}, nil, meta)
	if key == nil {
		t.Fatal("control-plane gateway refused the RL sandbox key")
	}
	if key.Source != "ephemeral" {
		t.Fatalf("Source = %q, want ephemeral", key.Source)
	}
	if key.ExpiresAt == nil || !key.ExpiresAt.Equal(exp) {
		t.Fatalf("ExpiresAt = %v, want %v", key.ExpiresAt, exp)
	}
	if got := ks.Identity(key); got.UserID != user || got.OrgID != org {
		t.Fatalf("Identity = %+v, want org %s user %s", got, org, user)
	}
	if ks.Authenticate(raw) == nil {
		t.Fatal("RL sandbox key does not authenticate")
	}

	ks.SyncFromHashes([]SyncedKey{{
		ID:       "synced-1",
		Name:     "org-key",
		Owner:    "org-1",
		KeyHash:  HashKey("sk-synced-1"),
		Metadata: map[string]string{"org_id": org, "user_id": user},
	}})
	if ks.Authenticate(raw) == nil {
		t.Fatal("RL sandbox key was dropped by a key sync that does not list it")
	}
}

func TestEphemeralKeySurvivesControlPlaneSyncPastGraceAndPrunesOnEmptyPull(t *testing.T) {
	now := time.Now().UTC()
	ks := NewKeyStore(config.AuthConfig{Enabled: true}, true)
	ks.SetClock(func() time.Time { return now })

	liveExpiry := now.Add(2 * time.Hour)
	liveKey, liveRaw := ks.CreateExpiring(
		"sandbox-job-1",
		"simulate-sandbox",
		[]string{"vertex_ai/gemini-3.7-flash"},
		nil,
		map[string]string{
			"ephemeral":    "true",
			"org_id":       "org-a",
			"workspace_id": "ws-a",
			"user_id":      "sandbox:job-1",
		},
		"off",
		&liveExpiry,
	)
	if liveKey == nil || liveKey.Source != "ephemeral" {
		t.Fatalf("expected ephemeral live key, got %+v", liveKey)
	}
	unlistedSynced, _ := ks.Create("unlisted-sync", "person", nil, nil, map[string]string{
		"org_id":  "org-a",
		"user_id": "user-1",
	})
	if unlistedSynced == nil {
		t.Fatal("expected control-plane store to create unlisted sync key")
	}

	now = now.Add(config.DefaultKeySyncGrace + time.Minute)
	pull733(t, ks, map[string]interface{}{
		"status": true,
		"result": []map[string]interface{}{{
			"id":       "listed-1",
			"key_hash": HashKey("sk-listed-1"),
			"metadata": map[string]string{"org_id": "org-a", "user_id": "user-1"},
		}},
		"config_conflicts": []string{},
		"snapshot":         map[string]interface{}{"complete": true, "issued_ever": 1},
	})
	if ks.Get(liveKey.ID) == nil || ks.Authenticate(liveRaw) == nil {
		t.Fatal("live ephemeral key was dropped by control-plane sync past grace window")
	}
	if ks.Get(unlistedSynced.ID) != nil {
		t.Fatal("unlisted non-ephemeral sync key was not dropped past grace window")
	}

	shortExpiry := now.Add(time.Minute)
	expiredKey, expiredRaw := ks.CreateExpiring(
		"sandbox-expired",
		"simulate-sandbox",
		nil,
		nil,
		map[string]string{
			"ephemeral": "true",
			"org_id":    "org-a",
			"user_id":   "sandbox:expired",
		},
		"off",
		&shortExpiry,
	)
	if expiredKey == nil {
		t.Fatal("expected short-lived ephemeral key to be created")
	}

	now = now.Add(2 * time.Minute)
	pull733(t, ks, map[string]interface{}{
		"status":           true,
		"result":           []interface{}{},
		"complete":         true,
		"config_conflicts": []string{},
		"snapshot":         map[string]interface{}{"complete": true, "issued_ever": 1},
	})
	if ks.Get(liveKey.ID) == nil || ks.Authenticate(liveRaw) == nil {
		t.Fatal("live ephemeral key was dropped by complete empty control-plane sync")
	}
	if ks.Get(expiredKey.ID) != nil || ks.Lookup(expiredRaw) != nil {
		t.Fatal("expired ephemeral key was not pruned by complete empty control-plane sync")
	}
}
