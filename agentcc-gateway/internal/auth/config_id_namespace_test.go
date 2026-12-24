package auth

import (
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/config"
)

func TestControlPlaneConfigKeyUsesCfgNamespaceAndAvoidsLegacyKey1Collision(t *testing.T) {
	rawInternal := "sk-agentcc-internal-deployment"
	rawLegacy := "sk-agentcc-legacy-synced"

	ks := NewKeyStore(config.AuthConfig{
		Keys: []config.AuthKeyConfig{
			{Name: "internal", Key: rawInternal, KeyType: "internal"},
		},
	}, true)

	synced := ks.SyncFromHashes([]SyncedKey{
		{
			ID:       "key_1",
			Name:     "legacy",
			KeyHash:  HashKey(rawLegacy),
			Metadata: map[string]string{"org_id": "org-1", "user_id": "user-1"},
		},
	})
	if synced != 1 {
		t.Fatalf("SyncFromHashes synced = %d, want 1", synced)
	}

	gotLegacy := ks.Authenticate(rawLegacy)
	if gotLegacy == nil || gotLegacy.ID != "key_1" {
		t.Fatalf("legacy key auth = %+v, want ID key_1", gotLegacy)
	}
	gotInternal := ks.Authenticate(rawInternal)
	if gotInternal == nil || gotInternal.ID != "cfg_1" {
		t.Fatalf("internal config key auth = %+v, want ID cfg_1", gotInternal)
	}
	if id := ks.Identity(gotInternal); !id.Internal || !id.FromConfig {
		t.Fatalf("identity = %+v, want an internal key from the config", id)
	}
	if !ks.ConfigKeyNotRevocable("cfg_1") {
		t.Fatal("cfg_1 must remain non-revocable")
	}
	if ks.ConfigKeyNotRevocable("key_1") {
		t.Fatal("synced legacy key_1 must be revocable")
	}

	ok, hash := ks.RevokeWithIdentity("key_1")
	if !ok || hash != HashKey(rawLegacy) {
		t.Fatalf("RevokeWithIdentity(key_1) = (%v, %q), want (true, %q)", ok, hash, HashKey(rawLegacy))
	}
	if ks.Authenticate(rawLegacy) != nil {
		t.Fatal("revoked legacy key_1 must no longer authenticate")
	}
	if ks.Authenticate(rawInternal) == nil {
		t.Fatal("cfg_1 must remain active after revoking legacy key_1")
	}
}
