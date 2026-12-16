package manifest

import (
	"os"
	"strings"
	"testing"
)

// TestHostSelectorMatch: a host selector says how a person names its host
// (`hostMatch`): "exact" picks one of its hosts as written (Mailgun's two
// regions), "subdomain" types their own host under one (an ActiveCampaign
// account, a Shopify shop). A customer-set part may show an example of its
// value (`placeholder`). Only a host selector has a host match, and only a
// customer-set part has a placeholder.
func TestHostSelectorMatch(t *testing.T) {
	const p = "apps/close/providers/close-mcp.yaml"
	const scope = "    - in: header\n      name: Close-Scope\n      secret: false\n"
	const selector = scope + "      source: customer\n      kind: host_selector\n      hosts: [close.example.com]\n"
	for _, match := range []string{"exact", "subdomain"} {
		t.Run(match+" loads", func(t *testing.T) {
			fsys := fixture(t)
			edit(t, fsys, p, scope, selector+"      hostMatch: "+match+"\n      placeholder: https://yours.close.example.com\n")
			part := mustLoad(t, fsys).App("close").Provider("close-mcp").Auth.CredentialParts[1]
			if part.HostMatch != match || part.Placeholder != "https://yours.close.example.com" {
				t.Fatalf("hostMatch = %q, placeholder = %q", part.HostMatch, part.Placeholder)
			}
		})
	}
	t.Run("a customer part that is no host selector may show a placeholder", func(t *testing.T) {
		fsys := fixture(t)
		edit(t, fsys, p, scope, scope+"      source: customer\n      placeholder: org-123\n")
		if got := mustLoad(t, fsys).App("close").Provider("close-mcp").Auth.CredentialParts[1].Placeholder; got != "org-123" {
			t.Fatalf("placeholder = %q", got)
		}
	})
	long := "https://" + strings.Repeat("a", 100) + ".close.example.com"
	cases := []struct {
		name, new string
		want      []string
	}{
		{"a host match is exact or subdomain", selector + "      hostMatch: any\n", []string{"/auth/credentialParts/1/hostMatch"}},
		{"a host match belongs to a host selector", scope + "      source: customer\n      hostMatch: exact\n",
			[]string{"/auth/credentialParts/1/hostMatch: only a host selector has a host match"}},
		{"a placeholder belongs to a customer-set part", scope + "      value: fixed\n      placeholder: org-123\n",
			[]string{"/auth/credentialParts/1/placeholder: only a customer-set part has a placeholder"}},
		{"a placeholder is short", selector + "      placeholder: " + long + "\n", []string{"/auth/credentialParts/1/placeholder"}},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			fsys := fixture(t)
			edit(t, fsys, p, scope, tc.new)
			wantLoadError(t, fsys, append([]string{p}, tc.want...)...)
		})
	}
}

// TestRepoHostSelectorsSayHowTheHostIsNamed: ActiveCampaign's account and
// Shopify's shop are typed as the customer's own host under the vendor's
// domain, each with an example; Mailgun's region is one of its two hosts,
// chosen as "Region".
func TestRepoHostSelectorsSayHowTheHostIsNamed(t *testing.T) {
	cat, err := validateRepoCatalog(os.DirFS(repoCatalogRoot))
	if err != nil {
		t.Fatalf("catalog/connectors is not valid:\n%v", err)
	}
	if len(cat.Apps) == 0 {
		t.Skip("static catalog records not present in this tree")
	}
	selector := func(app string) CredentialPart {
		t.Helper()
		for _, part := range cat.App(app).Provider("futureagi-rest").Auth.CredentialParts {
			if part.Kind == "host_selector" {
				return part
			}
		}
		t.Fatalf("%s has no host selector", app)
		return CredentialPart{}
	}
	for app, want := range map[string]string{
		"activecampaign": "https://youraccount.api-us1.com",
		"shopify":        "https://your-store.myshopify.com",
	} {
		part := selector(app)
		if part.HostMatch != "subdomain" || part.Placeholder != want {
			t.Errorf("%s: hostMatch = %q, placeholder = %q; want subdomain, %q", app, part.HostMatch, part.Placeholder, want)
		}
	}
	mg := selector("mailgun")
	if mg.HostMatch != "exact" || mg.Label != "Region" || mg.Help != "The region your sending domain was created in." {
		t.Errorf("mailgun: hostMatch = %q, label = %q, help = %q", mg.HostMatch, mg.Label, mg.Help)
	}
}
