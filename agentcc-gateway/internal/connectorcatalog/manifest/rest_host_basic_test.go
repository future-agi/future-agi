package manifest

import (
	"strings"
	"testing"
)

// restKeyProvider is a rest api_key provider with the parts given, for the
// rules that read a provider and its app alone.
func restKeyProvider(kind string, parts ...CredentialPart) (*App, *Provider) {
	p := &Provider{App: "shop", ID: "futureagi-rest", Kind: kind, path: "apps/shop/providers/futureagi-rest.yaml",
		Auth: Auth{Kind: AuthAPIKey, CredentialParts: parts}}
	a := &App{ID: "shop", Vendor: Vendor{Name: "Shop", Domains: []string{"shop.example.com", "example.org"}}, Providers: []*Provider{p}}
	return a, p
}

var (
	secretKey   = CredentialPart{In: "header", Name: "X-Shop-Key", Secret: true, Label: "Key"}
	hostPart    = CredentialPart{In: "header", Name: "X-Shop-URL", Source: "customer", Kind: "host_selector", Hosts: []string{"shop.example.com"}, Label: "Shop"}
	userPart    = CredentialPart{In: "header", Name: "X-Mj-Key", Secret: true, Label: "Key", BasicRole: "user"}
	passwdPart  = CredentialPart{In: "header", Name: "X-Mj-Secret", Secret: true, Label: "Secret", BasicRole: "password"}
	basicUserKV = CredentialPart{In: "header", Name: "X-Mg-Key", Secret: true, Label: "Key", BasicUser: "api"}
)

func ruleErrors(a *App, p *Provider) string {
	errs := checkCredentialParts(p)
	errs = append(errs, checkProviderInCatalog(&Catalog{Apps: []*App{a}}, a, p, nil)...)
	var b strings.Builder
	for _, e := range errs {
		b.WriteString(e.Error() + "\n")
	}
	return b.String()
}

// TestRestProviderMayDeclareOneHostSelector: a rest provider's selector part
// names vendor hosts that are each under the app's vendor.domains, so the
// runtime can only ever be sent to the vendor's own domains.
func TestRestProviderMayDeclareOneHostSelector(t *testing.T) {
	a, p := restKeyProvider(KindREST, secretKey, hostPart)
	if got := ruleErrors(a, p); got != "" {
		t.Fatalf("a rest provider with one host selector: %s", got)
	}

	other := hostPart
	other.Hosts = []string{"evil.example.net"}
	a, p = restKeyProvider(KindREST, secretKey, other)
	if got := ruleErrors(a, p); !strings.Contains(got, "hosts/0") || !strings.Contains(got, "vendor.domains") {
		t.Errorf("a host outside vendor.domains was accepted: %q", got)
	}

	lookalike := hostPart
	lookalike.Hosts = []string{"eexample.org"} // ends with example.org's letters, not on a label boundary
	a, p = restKeyProvider(KindREST, secretKey, lookalike)
	if got := ruleErrors(a, p); !strings.Contains(got, "vendor.domains") {
		t.Errorf("a lookalike suffix was accepted: %q", got)
	}

	sub := hostPart
	sub.Hosts = []string{"eu.shop.example.com"}
	a, p = restKeyProvider(KindREST, secretKey, sub)
	if got := ruleErrors(a, p); got != "" {
		t.Errorf("a subdomain of a vendor domain was refused: %q", got)
	}

	second := hostPart
	second.Name = "X-Shop-URL-2"
	a, p = restKeyProvider(KindREST, secretKey, hostPart, second)
	if got := ruleErrors(a, p); !strings.Contains(got, "one host selector") {
		t.Errorf("two host selectors were accepted: %q", got)
	}

	withPorts := hostPart
	withPorts.Ports = []int{8443}
	a, p = restKeyProvider(KindREST, secretKey, withPorts)
	if got := ruleErrors(a, p); got != "" {
		t.Errorf("a selector with a listed port: %q", got)
	}
}

// TestBasicFormsAreDeclaredOnRestProviders: HTTP Basic is declared three ways
// through credential parts: today's literal password (scheme basic), a literal
// user with the key as the password (basicUser), or two secret parts combined
// as user:password (basicRole). The last two are rest-only: the gateway does
// not compose them for a vendor MCP server.
func TestBasicFormsAreDeclaredOnRestProviders(t *testing.T) {
	for _, c := range []struct {
		name  string
		parts []CredentialPart
	}{
		{"a literal user with the key as password", []CredentialPart{basicUserKV}},
		{"two secret parts as user and password", []CredentialPart{userPart, passwdPart}},
		{"the existing literal password", []CredentialPart{{In: "header", Name: "Authorization", Secret: true, Scheme: "basic", BasicPassword: "X", Label: "Key"}}},
	} {
		t.Run(c.name, func(t *testing.T) {
			a, p := restKeyProvider(KindREST, c.parts...)
			if got := ruleErrors(a, p); got != "" {
				t.Fatalf("refused: %s", got)
			}
		})
	}

	refused := []struct {
		name, want string
		kind       string
		parts      []CredentialPart
	}{
		{"basicUser on a vendor MCP provider", "only a rest provider", KindVendorMCP, []CredentialPart{basicUserKV}},
		{"basicRole on a vendor MCP provider", "only a rest provider", KindVendorMCP, []CredentialPart{userPart, passwdPart}},
		{"a user role with no password role", "user and one password", KindREST, []CredentialPart{userPart}},
		{"two user roles", "user and one password", KindREST, []CredentialPart{userPart, {In: "header", Name: "X-Other", Secret: true, Label: "K", BasicRole: "user"}, passwdPart}},
		{"a role beside a basicUser", "basicRole and basicUser", KindREST, []CredentialPart{userPart, passwdPart, basicUserKV}},
		{"a role on the Authorization header", "not Authorization", KindREST, []CredentialPart{{In: "header", Name: "Authorization", Secret: true, Label: "K", BasicRole: "user"}, passwdPart}},
		{"a basicUser on the Authorization header", "not Authorization", KindREST, []CredentialPart{{In: "header", Name: "Authorization", Secret: true, Label: "K", BasicUser: "api"}}},
		{"a role on a non-secret part", "secret", KindREST, []CredentialPart{{In: "header", Name: "X-Mj-Key", Label: "K", BasicRole: "user", Source: "customer"}, passwdPart}},
		{"a role in the query", "header", KindREST, []CredentialPart{{In: "query", Name: "key", Secret: true, Label: "K", BasicRole: "user"}, passwdPart}},
		{"a role with a prefix", "prefix", KindREST, []CredentialPart{{In: "header", Name: "X-Mj-Key", Secret: true, Label: "K", BasicRole: "user", Prefix: "Key "}, passwdPart}},
		{"a basicUser with a colon", "basicUser", KindREST, []CredentialPart{{In: "header", Name: "X-Mg-Key", Secret: true, Label: "K", BasicUser: "a:b"}}},
		{"a basicUser beside a basicPassword", "basicUser", KindREST, []CredentialPart{{In: "header", Name: "X-Mg-Key", Secret: true, Label: "K", BasicUser: "api", BasicPassword: "X"}}},
		{"an unknown role", "basicRole", KindREST, []CredentialPart{{In: "header", Name: "X-Mj-Key", Secret: true, Label: "K", BasicRole: "admin"}, passwdPart}},
	}
	for _, c := range refused {
		t.Run(c.name, func(t *testing.T) {
			a, p := restKeyProvider(c.kind, c.parts...)
			if got := ruleErrors(a, p); !strings.Contains(got, c.want) {
				t.Fatalf("errors %q do not say %q", got, c.want)
			}
		})
	}
}
