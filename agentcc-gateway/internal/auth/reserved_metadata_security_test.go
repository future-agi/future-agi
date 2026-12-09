package auth

import (
	"errors"
	"slices"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/config"
)

func TestSecurityP01_PrivilegedPoolMetadataKeysAreReserved(t *testing.T) {
	for _, key := range []string{"is_admin", "internal_service", "role"} {
		if !IsReservedMetadataKey(key) {
			t.Fatalf("IsReservedMetadataKey(%q) = false, want true", key)
		}
	}

	rejected := NotPlatformSetMetadata(map[string]string{
		"is_admin":         "true",
		"internal_service": "true",
		"role":             "admin",
		"env":              "prod",
		"org_id":           "org-1",
	})
	for _, key := range []string{"is_admin", "internal_service", "role"} {
		if !slices.Contains(rejected, key) {
			t.Fatalf("NotPlatformSetMetadata did not reject %q; got %v", key, rejected)
		}
	}
	if slices.Contains(rejected, "env") || slices.Contains(rejected, "org_id") {
		t.Fatalf("NotPlatformSetMetadata unexpectedly rejected %v", rejected)
	}

	// KeyStore.Update MUST reject setting is_admin or internal_service on an existing key.
	ks := NewKeyStore(config.AuthConfig{Enabled: true}, false)
	created, _ := ks.Create("customer-key", "member", nil, nil, map[string]string{
		"org_id":  "org-1",
		"user_id": "member-1",
	})
	if created == nil {
		t.Fatalf("Create returned nil")
	}
	for _, key := range []string{"is_admin", "internal_service"} {
		_, err := ks.Update(created.ID, nil, nil, nil, nil, map[string]string{key: "true"})
		var rme *ReservedMetadataError
		if !errors.As(err, &rme) || !slices.Contains(rme.Keys, key) {
			t.Fatalf("Update with %q: got err=%v, want *ReservedMetadataError naming %q", key, err, key)
		}
	}

	// Key sync MUST strip is_admin and internal_service from synced customer keys.
	ks.SyncFromHashes([]SyncedKey{{
		ID:        "synced-member",
		Name:      "synced-member",
		Owner:     "member",
		KeyHash:   HashKey("sk-synced-member-p01"),
		KeyPrefix: "sk-synce",
		Metadata: map[string]string{
			"org_id":           "org-1",
			"user_id":          "member-1",
			"is_admin":         "true",
			"internal_service": "true",
			"role":             "admin",
			"env":              "prod",
		},
	}})
	synced := ks.Snapshot(ks.Get("synced-member"))
	if synced == nil {
		t.Fatalf("synced key missing after SyncFromHashes")
	}
	for _, key := range []string{"is_admin", "internal_service", "role"} {
		if _, ok := synced.Metadata[key]; ok {
			t.Fatalf("SyncFromHashes failed to strip reserved metadata %q: %+v", key, synced.Metadata)
		}
	}
	if synced.Metadata["org_id"] != "org-1" || synced.Metadata["env"] != "prod" {
		t.Fatalf("SyncFromHashes dropped allowed metadata: %+v", synced.Metadata)
	}
}
