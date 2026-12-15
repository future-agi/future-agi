package auth

import (
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/config"
	gatewayadmin "github.com/futureagi/agentcc-gateway/internal/contracts/generated"
)

// OME-1524: SyncedKey carries the control plane's original created_at timestamp
// through SyncedKeyFromContract and syncedKeyToAPIKey, and repeated key syncs
// never overwrite created_at with the sync time.
func TestOME1524_SyncedKeyPreservesCreatedAtAcrossTwoSyncs(t *testing.T) {
	ks := NewKeyStore(config.AuthConfig{})
	clock := time.Date(2026, 12, 12, 10, 0, 0, 0, time.UTC)
	ks.SetClock(func() time.Time { return clock })

	rawKey := "sk-agentcc-ome1524-test-key"
	keyHash := HashKey(rawKey)
	origStr := "2025-02-14T08:30:00Z"
	origTime, _ := time.Parse(time.RFC3339, origStr)
	name := "legacy-key"

	wire := &gatewayadmin.SyncedKey{
		ID:        "key_ome1524",
		Name:      &name,
		KeyHash:   keyHash,
		CreatedAt: &origStr,
	}
	sk, err := SyncedKeyFromContract(wire)
	if err != nil {
		t.Fatalf("SyncedKeyFromContract: %v", err)
	}
	if sk.CreatedAt == nil || !sk.CreatedAt.Equal(origTime) {
		t.Fatalf("SyncedKey.CreatedAt = %v, want %v", sk.CreatedAt, origTime)
	}

	// First sync.
	if n := ks.SyncFromHashes([]SyncedKey{sk}); n != 1 {
		t.Fatalf("first SyncFromHashes = %d, want 1", n)
	}
	got1 := ks.Snapshot(ks.Get("key_ome1524"))
	if got1 == nil || !got1.CreatedAt.Equal(origTime) {
		t.Fatalf("after first sync CreatedAt = %v, want %v", got1, origTime)
	}

	// Advance clock by 2 hours and sync again (with created_at present).
	clock = clock.Add(2 * time.Hour)
	if n := ks.SyncFromHashes([]SyncedKey{sk}); n != 1 {
		t.Fatalf("second SyncFromHashes = %d, want 1", n)
	}
	got2 := ks.Snapshot(ks.Get("key_ome1524"))
	if got2 == nil || !got2.CreatedAt.Equal(origTime) {
		t.Fatalf("after second sync CreatedAt = %v, want %v", got2.CreatedAt, origTime)
	}

	// Advance clock again and re-sync from an older control plane omitting created_at:
	// the previously stored created_at must still be preserved.
	clock = clock.Add(2 * time.Hour)
	skWithoutCreatedAt := sk
	skWithoutCreatedAt.CreatedAt = nil
	if n := ks.SyncFromHashes([]SyncedKey{skWithoutCreatedAt}); n != 1 {
		t.Fatalf("third SyncFromHashes = %d, want 1", n)
	}
	got3 := ks.Snapshot(ks.Get("key_ome1524"))
	if got3 == nil || !got3.CreatedAt.Equal(origTime) {
		t.Fatalf("after third sync without created_at, CreatedAt = %v, want preserved %v", got3.CreatedAt, origTime)
	}
}
