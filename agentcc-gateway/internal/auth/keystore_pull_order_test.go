package auth

import (
	"crypto/sha256"
	"encoding/hex"
	"sync/atomic"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/config"
)

func testSHA256Hex(raw string) string {
	sum := sha256.Sum256([]byte(raw))
	return hex.EncodeToString(sum[:])
}

func TestApplyPulledKeys_OverlappingWalksOlderNeverReplacesNewer(t *testing.T) {
	ks := NewKeyStore(config.AuthConfig{})
	olderPull := ks.BeginKeySyncPull()
	newerPull := ks.BeginKeySyncPull()

	newerHash := testSHA256Hex("gw-newer-key")
	olderHash := testSHA256Hex("gw-older-key")

	loaded, ok := ks.ApplyPulledKeys(newerPull, []SyncedKey{
		{ID: "key_newer", KeyHash: newerHash, Name: "newer"},
	})
	if !ok || loaded != 1 {
		t.Fatalf("ApplyPulledKeys(newerPull) = (%d, %v), want (1, true)", loaded, ok)
	}

	// Older walk finishes later and must not overwrite the newer key set.
	loaded, ok = ks.ApplyPulledKeys(olderPull, []SyncedKey{
		{ID: "key_older", KeyHash: olderHash, Name: "older"},
	})
	if ok || loaded != 0 {
		t.Fatalf("ApplyPulledKeys(olderPull) = (%d, %v), want (0, false)", loaded, ok)
	}
	if ks.Lookup("gw-newer-key") == nil {
		t.Fatalf("newer key was dropped by superseded older walk")
	}
	if ks.Lookup("gw-older-key") != nil {
		t.Fatalf("older key from superseded walk was loaded")
	}
}

func TestLoadFromHashes_RechecksLegacyBalanceUnderLock(t *testing.T) {
	ks := NewKeyStore(config.AuthConfig{
		Keys: []config.AuthKeyConfig{
			{Key: "gw-config-managed", Name: "cfg-managed", KeyType: "managed"},
		},
	})
	var calls atomic.Int32
	ks.SetLegacyConfigBalanceCheck(func(id string) bool {
		// First (pre-lock) check sees no balance; second (under-lock) check sees one.
		return calls.Add(1) >= 2 && id == "key_1"
	})

	syncedHash := testSHA256Hex("gw-synced-collision")
	added := ks.LoadFromHashes([]SyncedKey{
		{ID: "key_1", KeyHash: syncedHash, Name: "colliding"},
	})
	if added != 0 {
		t.Fatalf("LoadFromHashes added %d keys, want 0 when under-lock legacy balance check refuses key_1", added)
	}
	if ks.Lookup("gw-synced-collision") != nil {
		t.Fatalf("refused key should not be present in store")
	}
}
