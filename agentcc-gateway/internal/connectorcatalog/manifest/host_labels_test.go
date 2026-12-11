package manifest

import (
	"os"
	"testing"
)

// TestHostSelectorLabels: a host selector may give each of its hosts a short
// label in words (`hostLabels`, host to label), which a person choosing a
// region reads instead of the host. A label is for a host the part names, and
// only a host selector has them.
func TestHostSelectorLabels(t *testing.T) {
	const p = "apps/close/providers/close-mcp.yaml"
	const scope = "    - in: header\n      name: Close-Scope\n      secret: false\n"
	const selector = scope + "      source: customer\n      kind: host_selector\n      hosts: [close.example.com, close.example.net]\n"
	t.Run("labels load", func(t *testing.T) {
		fsys := fixture(t)
		edit(t, fsys, p, scope, selector+"      hostLabels: {close.example.com: US, close.example.net: EU}\n")
		part := mustLoad(t, fsys).App("close").Provider("close-mcp").Auth.CredentialParts[1]
		if part.HostLabels["close.example.com"] != "US" || part.HostLabels["close.example.net"] != "EU" || len(part.HostLabels) != 2 {
			t.Fatalf("hostLabels = %v", part.HostLabels)
		}
	})
	t.Run("a label for some hosts only loads", func(t *testing.T) {
		fsys := fixture(t)
		edit(t, fsys, p, scope, selector+"      hostLabels: {close.example.com: US}\n")
		if got := mustLoad(t, fsys).App("close").Provider("close-mcp").Auth.CredentialParts[1].HostLabels; len(got) != 1 {
			t.Fatalf("hostLabels = %v", got)
		}
	})
	cases := []struct {
		name, new string
		want      []string
	}{
		{"a label is for a host the part names", selector + "      hostLabels: {other.example.com: US}\n",
			[]string{"/auth/credentialParts/1/hostLabels: other.example.com is not one of the part's hosts"}},
		{"a label is not empty", selector + "      hostLabels: {close.example.com: ''}\n", []string{"/auth/credentialParts/1/hostLabels"}},
		{"a label is short", selector + "      hostLabels: {close.example.com: 'a label that is far too long to read in a choice'}\n",
			[]string{"/auth/credentialParts/1/hostLabels"}},
		{"a label is for a host name", selector + "      hostLabels: {'Close.Example.com': US}\n", []string{"/auth/credentialParts/1/hostLabels"}},
		{"labels belong to a host selector", scope + "      source: customer\n      hostLabels: {close.example.com: US}\n",
			[]string{"/auth/credentialParts/1/hostLabels: only a host selector has host labels"}},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			fsys := fixture(t)
			edit(t, fsys, p, scope, tc.new)
			wantLoadError(t, fsys, append([]string{p}, tc.want...)...)
		})
	}
}

// TestRepoMailgunNamesItsRegions: Mailgun's two hosts read as US and EU, and
// the record keeps no default, so the person chooses.
func TestRepoMailgunNamesItsRegions(t *testing.T) {
	cat, err := validateRepoCatalog(os.DirFS(repoCatalogRoot))
	if err != nil {
		t.Fatalf("catalog/connectors is not valid:\n%v", err)
	}
	if len(cat.Apps) == 0 {
		t.Skip("static catalog records not present in this tree")
	}
	var sel *CredentialPart
	for i, part := range cat.App("mailgun").Provider("futureagi-rest").Auth.CredentialParts {
		if part.Kind == "host_selector" {
			sel = &cat.App("mailgun").Provider("futureagi-rest").Auth.CredentialParts[i]
		}
	}
	if sel == nil {
		t.Fatal("mailgun has no host selector")
	}
	if sel.HostLabels["api.mailgun.net"] != "US" || sel.HostLabels["api.eu.mailgun.net"] != "EU" || len(sel.HostLabels) != 2 {
		t.Fatalf("hostLabels = %v", sel.HostLabels)
	}
	if sel.Value != "" {
		t.Fatalf("the selector has a default: %q", sel.Value)
	}
}
