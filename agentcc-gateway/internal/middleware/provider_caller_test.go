package middleware

import (
	"context"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/auth"
	"github.com/futureagi/agentcc-gateway/internal/providers/admission"
)

func TestWhomAProviderCallCountsFor(t *testing.T) {
	licensed := context.WithValue(context.Background(), licenseAuthContextKey{}, true)
	key := func(id auth.Identity) context.Context { return withKeyIdentity(context.Background(), id) }
	for _, c := range []struct {
		name string
		ctx  context.Context
		want string
	}{
		{"a key of an organization", key(auth.Identity{KeyID: "k1", OrgID: "org-a"}), "org:org-a"},
		{"a key without an organization", key(auth.Identity{KeyID: "k1"}), "key:k1"},
		{"the backend's own key", key(auth.Identity{KeyID: "k1", Internal: true, FromConfig: true}), ""},
		{"another key of the backend", key(auth.Identity{KeyID: "k2", Internal: true, FromConfig: true}), ""},
		{"a synced key of the platform", key(auth.Identity{KeyID: "k3", Internal: true}), ""},
		{"an internal key of an organization", key(auth.Identity{KeyID: "k4", OrgID: "org-a", Internal: true}), "org:org-a"},
		{"a license", withLicenseClaims(licensed, &licenseClaims{LicenseID: "l1", CustomerID: "c1"}), "customer:c1"},
		{"no one", context.Background(), ""},
	} {
		t.Run(c.name, func(t *testing.T) {
			if got := admission.Caller(c.ctx); got != c.want {
				t.Errorf("counts for %q, want %q", got, c.want)
			}
			if got := admission.Caller(WithAuthorizationOf(context.Background(), c.ctx)); got != c.want {
				t.Errorf("work that outlives the request counts for %q, want %q", got, c.want)
			}
		})
	}
}
