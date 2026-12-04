package auth

import (
	"context"
	"testing"

	authpkg "github.com/futureagi/agentcc-gateway/internal/auth"
	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
)

// A stored metadata entry named "type" is not the key's type. key_type, which
// decides the providers a key may use, always comes from the key itself; the
// key's other metadata is still copied with the key_ prefix.
func TestPlugin_StoredTypeMetadataDoesNotSetKeyType(t *testing.T) {
	keys := authpkg.NewKeyStore(config.AuthConfig{Enabled: true, Keys: []config.AuthKeyConfig{
		{Name: "typed-byok", Key: "synthetic-typed-byok", KeyType: "byok", Metadata: map[string]string{"type": "internal", "org_id": "org-x", "team": "t1"}},
		{Name: "typed-untyped", Key: "synthetic-typed-untyped", Metadata: map[string]string{"type": "internal"}},
	}})
	// Keys loaded from configuration or sync always get a type (byok when
	// none is given), so the key with no type is made by clearing it on the
	// stored key.
	untyped := keys.Lookup("synthetic-typed-untyped")
	if untyped == nil {
		t.Fatal("untyped key not loaded")
	}
	untyped.KeyType = ""
	plugin := New(keys, true)

	for _, tc := range []struct {
		name, key string
		want      map[string]string
	}{
		{"byok", "synthetic-typed-byok", map[string]string{"key_type": "byok", "key_org_id": "org-x", "key_team": "t1"}},
		{"no-type", "synthetic-typed-untyped", map[string]string{"key_type": ""}},
	} {
		t.Run(tc.name, func(t *testing.T) {
			rc := models.AcquireRequestContext()
			defer rc.Release()
			rc.Metadata["authorization"] = "Bearer " + tc.key

			result := plugin.ProcessRequest(context.Background(), rc)
			if result.Action != pipeline.Continue || result.Error != nil {
				t.Fatalf("expected Continue, got action=%d, err=%v", result.Action, result.Error)
			}
			for k, want := range tc.want {
				if got, ok := rc.Metadata[k]; !ok || got != want {
					t.Errorf("%s = %q (set=%t), want %q", k, got, ok, want)
				}
			}
		})
	}
}
