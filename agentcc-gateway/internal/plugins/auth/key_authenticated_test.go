package auth

import (
	"context"
	"net/http"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/models"
)

// TH-15424: a key that authenticates but is refused on its own policy (a
// model outside allowed_models) still has its identity written and is marked
// KeyAuthenticated, so the refusal can be logged against the key and its org.
// A key that does not authenticate is never marked and gets no identity.
func TestPlugin_KeyAuthenticatedOnPolicyRefusal(t *testing.T) {
	ks := newTestKeyStore()
	p := New(ks, true)

	rc := models.AcquireRequestContext()
	defer rc.Release()
	rc.Model = "gpt-4o-mini" // test-key may use only gpt-4o
	rc.Metadata["authorization"] = "Bearer sk-agentcc-test-key-123"

	result := p.ProcessRequest(context.Background(), rc)
	if result.Error == nil || result.Error.Status != http.StatusForbidden || result.Error.Code != "model_not_permitted" {
		t.Fatalf("result error = %+v, want 403 model_not_permitted", result.Error)
	}
	if !rc.Flags.KeyAuthenticated {
		t.Error("KeyAuthenticated = false, want true: the key authenticated before its model check")
	}
	if rc.Metadata["auth_key_id"] == "" || rc.Metadata["auth_key_name"] != "test-key" {
		t.Errorf("auth_key_id = %q, auth_key_name = %q; want the key's identity on a policy refusal",
			rc.Metadata["auth_key_id"], rc.Metadata["auth_key_name"])
	}
}

func TestPlugin_KeyNotAuthenticatedOnLoginRefusal(t *testing.T) {
	for _, tc := range []struct {
		name string
		p    *Plugin
		key  string
	}{
		{"unknown key", New(newTestKeyStore(), true), "sk-agentcc-wrong-key"},
		{"no key", New(newTestKeyStore(), true), ""},
		{"expired key", New(newExpiredKeyStore(), true), "sk-agentcc-expired"},
	} {
		t.Run(tc.name, func(t *testing.T) {
			rc := models.AcquireRequestContext()
			defer rc.Release()
			rc.Model = "gpt-4o"
			if tc.key != "" {
				rc.Metadata["authorization"] = "Bearer " + tc.key
			}
			result := tc.p.ProcessRequest(context.Background(), rc)
			if result.Error == nil || result.Error.Status != http.StatusUnauthorized {
				t.Fatalf("result error = %+v, want 401", result.Error)
			}
			if rc.Flags.KeyAuthenticated {
				t.Error("KeyAuthenticated = true for a key that did not authenticate")
			}
			if id := rc.Metadata["auth_key_id"]; id != "" {
				t.Errorf("auth_key_id = %q, want none for a key that did not authenticate", id)
			}
		})
	}
}
