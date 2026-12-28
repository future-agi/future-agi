package auth

import (
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/config"
)

func TestNewKeySurvivesWalkBeforeSaveAndDropsOnNextWalk(t *testing.T) {
	now := time.Date(2030, 6, 1, 10, 0, 0, 0, time.UTC)
	ks := NewKeyStore(config.AuthConfig{})
	ks.SetClock(func() time.Time { return now })

	other := SyncedKey{ID: "key_other", Name: "other", KeyHash: HashKey("sk-other-key")}
	ks.SyncFromHashes([]SyncedKey{other})

	created, raw := ks.Create("fresh", "owner", nil, nil, nil)
	if ks.Authenticate(raw) == nil {
		t.Fatal("newly created key did not authenticate")
	}

	// First walk runs before the control plane has persisted the new key:
	// the sync grace window keeps the key alive.
	now = now.Add(5 * time.Second)
	ks.SyncFromHashes([]SyncedKey{other})
	if ks.Authenticate(raw) == nil {
		t.Fatal("newly created key was dropped by the first walk before save")
	}

	// Subsequent walk after the grace window drops the key if still absent.
	now = now.Add(2 * time.Minute)
	ks.SyncFromHashes([]SyncedKey{other})
	if ks.Authenticate(raw) != nil || ks.Get(created.ID) != nil {
		t.Fatal("unpersisted key was not dropped on subsequent walk")
	}
}

func TestApplyRevocationCarriesVersion(t *testing.T) {
	t.Run("hash message with version advances key version", func(t *testing.T) {
		ks := NewKeyStore(config.AuthConfig{})
		raw := "sk-agentcc-rev-ver-1"
		hash := HashKey(raw)
		ks.SyncFromHashes([]SyncedKey{{
			ID:      "key_rev_ver_1",
			Name:    "original",
			KeyHash: hash,
			Version: 2,
		}})

		msg := FormatRevocationMessage(hash, true, 5)
		if msg != "sha256:"+hash+"@5" {
			t.Fatalf("FormatRevocationMessage = %q", msg)
		}
		if !ks.ApplyRevocation(msg) {
			t.Fatal("ApplyRevocation returned false")
		}
		if ks.Authenticate(raw) != nil {
			t.Fatal("revoked key still authenticated")
		}

		// A stale versioned update (version 4 < 5) must not overwrite the key.
		staleName := "stale-rename"
		got, err := ks.UpdateVersioned("key_rev_ver_1", 4, &staleName, nil, nil, nil, nil)
		if err != nil {
			t.Fatalf("UpdateVersioned: %v", err)
		}
		if got.Name != "original" {
			t.Errorf("Name = %q, want %q (stale update should be ignored)", got.Name, "original")
		}
	})

	t.Run("id message with version advances key version and legacy message still works", func(t *testing.T) {
		ks := NewKeyStore(config.AuthConfig{})
		rawA := "sk-agentcc-rev-ver-a"
		rawB := "sk-agentcc-rev-ver-b"
		ks.SyncFromHashes([]SyncedKey{
			{ID: "key_rev_a", Name: "alpha", KeyHash: HashKey(rawA), Version: 1},
			{ID: "key_rev_b", Name: "beta", KeyHash: HashKey(rawB), Version: 1},
		})

		if !ks.ApplyRevocation(FormatRevocationMessage("key_rev_a", false, 3)) {
			t.Fatal("versioned ID ApplyRevocation returned false")
		}
		if ks.Authenticate(rawA) != nil {
			t.Fatal("key_rev_a still authenticated")
		}
		staleName := "stale-alpha"
		got, err := ks.UpdateVersioned("key_rev_a", 2, &staleName, nil, nil, nil, nil)
		if err != nil {
			t.Fatalf("UpdateVersioned: %v", err)
		}
		if got.Name != "alpha" {
			t.Errorf("Name = %q, want %q", got.Name, "alpha")
		}

		// Unversioned legacy broadcast remains supported.
		if !ks.ApplyRevocation("sha256:" + HashKey(rawB)) {
			t.Fatal("legacy unversioned ApplyRevocation returned false")
		}
		if ks.Authenticate(rawB) != nil {
			t.Fatal("key_rev_b still authenticated")
		}
	})

	t.Run("stale versioned revoke fails closed and keeps higher version", func(t *testing.T) {
		ks := NewKeyStore(config.AuthConfig{})
		raw := "sk-agentcc-rev-stale"
		hash := HashKey(raw)
		ks.SyncFromHashes([]SyncedKey{{
			ID:      "key_rev_stale",
			Name:    "v5-name",
			KeyHash: hash,
			Version: 5,
		}})

		if !ks.ApplyRevocation(FormatRevocationMessage(hash, true, 3)) {
			t.Fatal("stale versioned ApplyRevocation must still revoke (fail-closed)")
		}
		if ks.Authenticate(raw) != nil {
			t.Fatal("revoked key still authenticated after stale versioned revoke")
		}
		staleName := "v4-name"
		got, err := ks.UpdateVersioned("key_rev_stale", 4, &staleName, nil, nil, nil, nil)
		if err != nil {
			t.Fatalf("UpdateVersioned: %v", err)
		}
		if got.Name != "v5-name" {
			t.Errorf("Name = %q, want %q (higher version must be preserved)", got.Name, "v5-name")
		}
	})

	t.Run("leading plus rejected and legacy id ending in at-digits falls back", func(t *testing.T) {
		ks := NewKeyStore(config.AuthConfig{})
		rawPlain := "sk-agentcc-rev-plain"
		rawAt := "sk-agentcc-rev-at"
		ks.SyncFromHashes([]SyncedKey{
			{ID: "key_plain", Name: "plain", KeyHash: HashKey(rawPlain), Version: 1},
			{ID: "key_legacy@123", Name: "legacy-at", KeyHash: HashKey(rawAt), Version: 1},
		})

		if ks.ApplyRevocation("key_plain@+5") {
			t.Fatal("ApplyRevocation accepted leading plus in version suffix")
		}
		if ks.Authenticate(rawPlain) == nil {
			t.Fatal("key_plain was unexpectedly revoked by malformed suffix")
		}

		if !ks.ApplyRevocation("key_legacy@123") {
			t.Fatal("ApplyRevocation failed to fall back to exact legacy key ID ending in @digits")
		}
		if ks.Authenticate(rawAt) != nil {
			t.Fatal("key_legacy@123 still authenticated after exact ID fallback revoke")
		}
	})

	t.Run("config key versioned revoke does not record sync version", func(t *testing.T) {
		rawCfg := "sk-agentcc-rev-cfg"
		ks := NewKeyStore(config.AuthConfig{
			Keys: []config.AuthKeyConfig{{
				Key:  rawCfg,
				Name: "cfg-key",
			}},
		})
		cfgKey := ks.Authenticate(rawCfg)
		if cfgKey == nil {
			t.Fatal("config key did not authenticate")
		}
		if !ks.ApplyRevocation(FormatRevocationMessage(cfgKey.KeyHash, true, 9)) {
			t.Fatal("ApplyRevocation returned false for standalone config key")
		}
		if ks.versions[cfgKey.ID] != 0 {
			t.Fatalf("ks.versions[%q] = %d, want 0 for config key", cfgKey.ID, ks.versions[cfgKey.ID])
		}
	})
}
