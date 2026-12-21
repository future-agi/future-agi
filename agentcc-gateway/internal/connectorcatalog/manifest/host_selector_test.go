package manifest

import "testing"

// TestHostSelectorPart: a customer-set part may be declared a host selector,
// `kind: host_selector`, which carries the vendor domains its value's host
// must be on (`hosts`) and, only when the vendor serves one, the ports it
// may name (`ports`). A host selector is a non-secret customer-set part with
// no value and no prefix; hosts and ports belong to no other part.
func TestHostSelectorPart(t *testing.T) {
	const p = "apps/close/providers/close-mcp.yaml"
	const scope = "    - in: header\n      name: Close-Scope\n      secret: false\n"
	const selector = scope + "      source: customer\n      kind: host_selector\n"
	t.Run("a host selector loads", func(t *testing.T) {
		fsys := fixture(t)
		edit(t, fsys, p, scope, selector+"      hosts: [close.example.com, close.example.net]\n      ports: [8443]\n")
		part := mustLoad(t, fsys).App("close").Provider("close-mcp").Auth.CredentialParts[1]
		if part.Kind != "host_selector" || part.Source != "customer" || len(part.Hosts) != 2 || part.Hosts[0] != "close.example.com" ||
			len(part.Ports) != 1 || part.Ports[0] != 8443 {
			t.Fatalf("part = %+v", part)
		}
	})
	cases := []struct {
		name, new string
		want      []string
	}{
		{"it names its vendor domains", selector,
			[]string{"/auth/credentialParts/1/hosts: a host selector names the vendor domains its host must be on"}},
		{"it is customer-set", scope + "      kind: host_selector\n      hosts: [close.example.com]\n",
			[]string{"/auth/credentialParts/1/kind: a host selector is a customer-set part"}},
		{"it has no value", selector + "      hosts: [close.example.com]\n      value: https://close.example.com\n",
			[]string{"/auth/credentialParts/1/source: a customer-set part has no value"}},
		{"a domain is a lower-case A-label domain", selector + "      hosts: [Close.Example.com]\n", []string{"/auth/credentialParts/1/hosts/0"}},
		{"a domain is not an IP address", selector + "      hosts: ['127.0.0.1']\n", []string{"/auth/credentialParts/1/hosts/0"}},
		{"a domain has two labels at least", selector + "      hosts: [com]\n", []string{"/auth/credentialParts/1/hosts/0"}},
		{"a domain has no trailing dot", selector + "      hosts: ['close.example.com.']\n", []string{"/auth/credentialParts/1/hosts/0"}},
		{"a domain has no scheme or path", selector + "      hosts: ['https://close.example.com']\n", []string{"/auth/credentialParts/1/hosts/0"}},
		{"a domain is listed once", selector + "      hosts: [close.example.com, close.example.com]\n", []string{"/auth/credentialParts/1/hosts"}},
		{"a port is a port", selector + "      hosts: [close.example.com]\n      ports: [0]\n", []string{"/auth/credentialParts/1/ports"}},
		{"hosts belong to a host selector", scope + "      source: customer\n      hosts: [close.example.com]\n",
			[]string{"/auth/credentialParts/1/hosts: only a host selector has hosts"}},
		{"ports belong to a host selector", scope + "      source: customer\n      ports: [8443]\n",
			[]string{"/auth/credentialParts/1/ports: only a host selector has ports"}},
		{"the only kind is host_selector", scope + "      source: customer\n      kind: secret\n", []string{"/auth/credentialParts/1/kind"}},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			fsys := fixture(t)
			edit(t, fsys, p, scope, tc.new)
			wantLoadError(t, fsys, append([]string{p}, tc.want...)...)
		})
	}
}
