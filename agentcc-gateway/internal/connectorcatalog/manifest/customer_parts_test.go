package manifest

import "testing"

// TestCustomerPartSource: a non-secret credential part may declare
// `source: customer`, a value each customer sets rather than a constant
// the catalog carries. Only a non-secret part with no value declares it,
// and only that one word is a source.
func TestCustomerPartSource(t *testing.T) {
	const p = "apps/close/providers/close-mcp.yaml"
	const scope = "    - in: header\n      name: Close-Scope\n      secret: false\n"
	t.Run("a customer-set part loads", func(t *testing.T) {
		fsys := fixture(t)
		edit(t, fsys, p, scope, scope+"      source: customer\n")
		cat := mustLoad(t, fsys)
		part := cat.App("close").Provider("close-mcp").Auth.CredentialParts[1]
		if part.Source != "customer" || part.Secret || part.Value != "" {
			t.Fatalf("part = %+v, want a non-secret customer part with no value", part)
		}
	})
	cases := []struct {
		name, old, new string
		want           []string
	}{
		{"a secret part is not customer-set", "      name: Close-API-Key\n      secret: true\n", "      name: Close-API-Key\n      secret: true\n      source: customer\n",
			[]string{"/auth/credentialParts/0/source: a customer-set part is not a secret"}},
		{"a customer-set part has no value", scope, scope + "      source: customer\n      value: abc\n",
			[]string{"/auth/credentialParts/1/source: a customer-set part has no value"}},
		{"a customer-set part has no prefix", scope, scope + "      source: customer\n      prefix: \"Org \"\n",
			[]string{"/auth/credentialParts/1/source: a customer-set part carries no prefix"}},
		{"the only source is customer", scope, scope + "      source: operator\n",
			[]string{"/auth/credentialParts/1/source"}},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			fsys := fixture(t)
			edit(t, fsys, p, tc.old, tc.new)
			wantLoadError(t, fsys, append([]string{p}, tc.want...)...)
		})
	}
}
