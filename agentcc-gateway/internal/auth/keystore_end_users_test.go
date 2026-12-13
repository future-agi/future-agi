package auth

import (
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/config"
)

// end_users is the key permission that lets a call act for an end user of the
// organization (X-Agentcc-End-User). Only the control plane sets it: it is a
// reserved metadata name a tenant cannot write, yet one the platform's create
// and key sync carry.
func TestEndUsersPermissionIsReservedAndPlatformSet(t *testing.T) {
	if !IsReservedMetadataKey("end_users") {
		t.Fatal("end_users is not reserved: a tenant could set it")
	}
	if names := NotPlatformSetMetadata(map[string]string{"end_users": "true"}); len(names) != 0 {
		t.Fatalf("the platform's create and sync refuse end_users: %v", names)
	}
}

func TestAllowsEndUsersReadsOnlyTheReservedEntry(t *testing.T) {
	ks := NewKeyStore(config.AuthConfig{})
	for metadata, want := range map[string]bool{"true": true, "false": false, "": false, "yes": false} {
		key := &APIKey{ID: "k", Metadata: map[string]string{"org_id": "org-a"}}
		if metadata != "" {
			key.Metadata["end_users"] = metadata
		}
		if got := ks.AllowsEndUsers(key); got != want {
			t.Errorf("end_users=%q: AllowsEndUsers = %v, want %v", metadata, got, want)
		}
	}
	if ks.AllowsEndUsers(nil) {
		t.Error("a nil key may act for end users")
	}
}
