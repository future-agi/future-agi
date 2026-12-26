package auth

import (
	"context"
	"testing"
	"time"

	authpkg "github.com/futureagi/agentcc-gateway/internal/auth"
	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
)

// TH-14033: every request records which of its key's secrets authenticated it,
// so Request Logs can show when a rotated key's previous secret was last used.
func TestPlugin_RecordsWhichSecretAuthenticated(t *testing.T) {
	ks := authpkg.NewKeyStore(config.AuthConfig{Enabled: true})
	key := authpkg.SyncedKey{ID: "key_slot", Name: "slot", KeyHash: authpkg.HashKey("sk-agentcc-slot-old"),
		Metadata: map[string]string{"org_id": "org-slot"}}
	ks.LoadFromHashes([]authpkg.SyncedKey{key})
	expires := time.Now().Add(time.Hour)
	key.KeyHash = authpkg.HashKey("sk-agentcc-slot-new")
	key.PrevKeyHash = authpkg.HashKey("sk-agentcc-slot-old")
	key.PrevExpiresAt = &expires
	if ks.LoadFromHashes([]authpkg.SyncedKey{key}) != 1 {
		t.Fatal("rotation push not loaded")
	}
	p := New(ks, true)

	for raw, want := range map[string]string{
		"sk-agentcc-slot-new": authpkg.SecretSlotCurrent,
		"sk-agentcc-slot-old": authpkg.SecretSlotPrevious,
	} {
		rc := models.AcquireRequestContext()
		rc.Metadata["authorization"] = "Bearer " + raw
		// A caller's own metadata cannot stand in for the marker.
		rc.Metadata[SecretSlotMetadata] = "forged"
		result := p.ProcessRequest(context.Background(), rc)
		if result.Action != pipeline.Continue {
			t.Fatalf("%s: expected Continue, got %v", want, result.Error)
		}
		if got := rc.Metadata["auth_key_id"]; got != "key_slot" {
			t.Fatalf("%s: auth_key_id = %q, want the same key for both secrets", want, got)
		}
		if got := rc.Metadata[SecretSlotMetadata]; got != want {
			t.Fatalf("auth_key_slot = %q, want %q", got, want)
		}
		// The request log export keeps the marker (it is not a credential).
		if got := models.ExportMetadata(rc.Metadata)[SecretSlotMetadata]; got != want {
			t.Fatalf("exported auth_key_slot = %q, want %q", got, want)
		}
		rc.Release()
	}
}
