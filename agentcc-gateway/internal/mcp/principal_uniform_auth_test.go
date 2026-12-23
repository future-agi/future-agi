package mcp

import (
	"net/http"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/auth"
	"github.com/futureagi/agentcc-gateway/internal/config"
)

func TestMCPRejectedKeyStatesMatchUnknownKeyResponse(t *testing.T) {
	s := newTestServer(t)
	t.Cleanup(s.Close)
	m8BindStaticOrg(s, m8Org)

	org := map[string]string{"org_id": m8Org}
	ks := auth.NewKeyStore(config.AuthConfig{Keys: []config.AuthKeyConfig{
		{Name: "revoked", Key: "uniform-revoked-key", Metadata: org},
		{Name: "expired", Key: "uniform-expired-key", Metadata: org, ExpiresAt: time.Now().Add(-time.Hour).UTC().Format(time.RFC3339)},
		{Name: "inactive", Key: "uniform-inactive-key", Metadata: org},
	}})
	for _, k := range ks.List() {
		switch k.Name {
		case "revoked":
			if !ks.Revoke(k.ID) {
				t.Fatal("cannot revoke test key")
			}
		case "inactive":
			disabled := "disabled"
			if _, ok := ks.Update(k.ID, auth.KeyUpdate{Status: &disabled}); !ok {
				t.Fatal("cannot disable test key")
			}
		}
	}
	s.SetIdentity(Identity{Keys: ks})

	unknownResp := mcpRequest(s, http.MethodPost, bearer("uniform-unknown-key"))
	requireAuthError(t, unknownResp, AuthInvalidAPIKey, "unknown key")
	wantBody := unknownResp.Body.String()

	for _, tc := range []struct {
		name string
		key  string
	}{
		{name: "revoked", key: "uniform-revoked-key"},
		{name: "expired", key: "uniform-expired-key"},
		{name: "inactive", key: "uniform-inactive-key"},
	} {
		t.Run(tc.name, func(t *testing.T) {
			w := mcpRequest(s, http.MethodPost, bearer(tc.key))
			requireAuthError(t, w, AuthInvalidAPIKey, tc.name+" key")
			if w.Body.String() != wantBody {
				t.Fatalf("%s key body = %s, want identical to unknown key body %s", tc.name, w.Body.String(), wantBody)
			}
		})
	}
}
