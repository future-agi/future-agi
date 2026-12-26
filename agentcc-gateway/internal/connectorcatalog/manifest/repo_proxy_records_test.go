package manifest

import (
	"os"
	"slices"
	"testing"
)

// TestRepoCatalogDeclaresVendorAPIProxies pins the API destinations for providers
// whose existing vendor references document API access with their credentials.
// An MCP endpoint alone does not establish that its token works at the API.
func TestRepoCatalogDeclaresVendorAPIProxies(t *testing.T) {
	cat, err := validateRepoCatalog(os.DirFS(repoCatalogRoot))
	if err != nil {
		t.Fatalf("catalog/connectors is not valid:\n%v", err)
	}
	for _, c := range []struct {
		app, provider   string
		baseURL         string
		methods         []string
		source          string
		previousVersion string
	}{
		{
			app: "github", provider: "remote",
			baseURL:         "https://api.github.com",
			methods:         []string{"GET", "POST", "PUT", "PATCH", "DELETE"},
			source:          "https://docs.github.com/en/apps/creating-github-apps/authenticating-with-a-github-app/generating-a-user-access-token-for-a-github-app",
			previousVersion: "1.0.3",
		},
		{
			app: "linear", provider: "oauth-app",
			baseURL:         "https://api.linear.app",
			methods:         []string{"POST"},
			source:          "https://linear.app/developers/oauth-2-0-authentication",
			previousVersion: "1.0.0",
		},
		{
			app: "slack", provider: "mcp",
			baseURL:         "https://slack.com/api",
			methods:         []string{"GET", "POST"},
			source:          "https://docs.slack.dev/reference/methods/oauth.v2.user.access/",
			previousVersion: "1.0.1",
		},
		{
			app: "airtable", provider: "mcp",
			baseURL:         "https://api.airtable.com",
			methods:         []string{"GET", "POST", "PUT", "PATCH", "DELETE"},
			source:          "https://airtable.com/developers/web/api/oauth-reference",
			previousVersion: "1.1.0",
		},
	} {
		t.Run(c.app+"/"+c.provider, func(t *testing.T) {
			app := cat.App(c.app)
			if app == nil {
				t.Fatalf("no app %s", c.app)
			}
			p := app.Provider(c.provider)
			if p == nil {
				t.Fatalf("app %s has no provider %s", c.app, c.provider)
			}
			if p.Auth.Kind != AuthOAuth2 || p.Auth.OAuth2 == nil {
				t.Fatal("API proxy requires this provider's documented OAuth credential")
			}
			if p.XGateway == nil || p.XGateway.Proxy == nil {
				t.Fatal("provider has no x-gateway.proxy declaration")
			}
			proxy := p.XGateway.Proxy
			if proxy.BaseURL != c.baseURL || !slices.Equal(proxy.AllowedMethods, c.methods) {
				t.Errorf("proxy baseUrl %q methods %v; want %q %v", proxy.BaseURL, proxy.AllowedMethods, c.baseURL, c.methods)
			}
			if err := proxy.Validate(); err != nil {
				t.Errorf("invalid proxy declaration: %v", err)
			}
			if proxy.MaxRequestBytes != 0 || proxy.MaxResponseBytes != 0 {
				t.Error("proxy caps must be omitted to retain the runtime's 1 MiB defaults")
			}
			if !slices.ContainsFunc(p.Sources, func(s Source) bool {
				return s.Fact == "x-gateway.proxy.baseUrl" && s.URL == c.source
			}) {
				t.Errorf("proxy baseUrl has no source citing %s", c.source)
			}

			// Adding a proxy is a minor change even when auth and tools are unchanged.
			before := *p
			gatewayBefore := *p.XGateway
			gatewayBefore.Proxy = nil
			before.XGateway = &gatewayBefore
			before.Version = c.previousVersion
			if err := CheckVersionBump(&before, p); err != nil {
				t.Errorf("proxy addition requires a minor version bump: %v", err)
			}
		})
	}
}
