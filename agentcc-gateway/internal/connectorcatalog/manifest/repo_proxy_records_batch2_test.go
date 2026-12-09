package manifest

import (
	"os"
	"slices"
	"testing"
)

// TestRepoCatalogDeclaresVendorAPIProxiesBatch2 pins destinations and the
// documented method subset, without changing how the connection authenticates.
func TestRepoCatalogDeclaresVendorAPIProxiesBatch2(t *testing.T) {
	cat, err := validateRepoCatalog(os.DirFS(repoCatalogRoot))
	if err != nil {
		t.Fatalf("catalog/connectors is not valid:\n%v", err)
	}
	for _, c := range []struct {
		app, provider            string
		baseURL                  string
		methods                  []string
		previousVersion, version string
		header, prefix           string
		baseSource, authSource   string
		methodSources            []string
	}{
		{
			app: "stripe", provider: "agent-key",
			baseURL: "https://api.stripe.com", methods: []string{"GET", "POST", "DELETE"},
			previousVersion: "1.0.0", version: "1.1.0",
			header: "Authorization", prefix: "Bearer ",
			baseSource: "https://docs.stripe.com/api/authentication.md",
			authSource: "https://docs.stripe.com/keys.md",
			methodSources: []string{
				"https://docs.stripe.com/api/customers/list.md",
				"https://docs.stripe.com/api/customers/create.md",
				"https://docs.stripe.com/api/customers/delete.md",
			},
		},
		{
			app: "cloudflare", provider: "api-token",
			baseURL: "https://api.cloudflare.com/client/v4", methods: []string{"GET", "POST", "PUT", "PATCH", "DELETE"},
			previousVersion: "1.1.0", version: "1.2.0",
			header: "Authorization", prefix: "Bearer ",
			baseSource: "https://developers.cloudflare.com/fundamentals/api/how-to/make-api-calls/index.md",
			authSource: "https://developers.cloudflare.com/fundamentals/api/how-to/make-api-calls/index.md",
			methodSources: []string{
				"https://developers.cloudflare.com/api/resources/dns/subresources/records/methods/list/",
				"https://developers.cloudflare.com/api/resources/dns/subresources/records/methods/create/",
				"https://developers.cloudflare.com/api/resources/dns/subresources/records/methods/update/",
				"https://developers.cloudflare.com/api/resources/dns/subresources/records/methods/edit/",
				"https://developers.cloudflare.com/api/resources/dns/subresources/records/methods/delete/",
			},
		},
		{
			app: "todoist", provider: "mcp",
			baseURL: "https://api.todoist.com/api/v1", methods: []string{"GET", "POST"},
			previousVersion: "1.0.0", version: "1.1.0",
			baseSource:    "https://developer.todoist.com/api/v1/",
			authSource:    "https://developer.todoist.com/api/v1/",
			methodSources: []string{"https://developer.todoist.com/api/v1/"},
		},
		{
			app: "exa", provider: "api-key",
			baseURL: "https://api.exa.ai", methods: []string{"POST"},
			previousVersion: "1.0.0", version: "1.1.0",
			header:        "x-api-key",
			baseSource:    "https://exa.ai/docs/reference/search.md",
			authSource:    "https://exa.ai/docs/reference/search.md",
			methodSources: []string{"https://exa.ai/docs/reference/search.md"},
		},
		{
			app: "firecrawl", provider: "api-key",
			baseURL: "https://api.firecrawl.dev", methods: []string{"GET", "POST", "DELETE"},
			previousVersion: "1.1.0", version: "1.2.0",
			header: "Authorization", prefix: "Bearer ",
			baseSource: "https://docs.firecrawl.dev/api-reference/introduction.md",
			authSource: "https://docs.firecrawl.dev/api-reference/introduction.md",
			methodSources: []string{
				"https://docs.firecrawl.dev/api-reference/endpoint/crawl-get.md",
				"https://docs.firecrawl.dev/api-reference/endpoint/crawl-post.md",
				"https://docs.firecrawl.dev/api-reference/endpoint/crawl-delete.md",
			},
		},
		{
			app: "resend", provider: "api-key",
			baseURL: "https://api.resend.com", methods: []string{"GET", "POST", "PATCH", "DELETE"},
			previousVersion: "1.1.0", version: "1.2.0",
			header: "Authorization", prefix: "Bearer ",
			baseSource: "https://resend.com/docs/api-reference/introduction.md",
			authSource: "https://resend.com/docs/api-reference/introduction.md",
			methodSources: []string{
				"https://resend.com/docs/api-reference/emails/retrieve-email.md",
				"https://resend.com/docs/api-reference/emails/send-email.md",
				"https://resend.com/docs/api-reference/emails/update-email.md",
				"https://resend.com/docs/api-reference/domains/delete-domain.md",
			},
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
			authFact := "auth.credentialParts"
			if c.app == "todoist" {
				authFact = "auth.oauth2"
				o := p.Auth.OAuth2
				if p.Auth.Kind != AuthOAuth2 || o == nil {
					t.Fatal("Todoist requires the existing OAuth credential")
				}
				if o.AuthorizeURL != "https://todoist.com/oauth/authorize" || o.TokenURL != "https://todoist.com/oauth/access_token" || !slices.Equal(o.Scopes, []string{"data:read_write"}) {
					t.Fatal("proxy addition must not replace Todoist OAuth endpoints or widen scopes")
				}
			} else {
				if p.Auth.Kind != AuthAPIKey || len(p.Auth.CredentialParts) != 1 {
					t.Fatal("proxy requires the existing single API-key credential")
				}
				part := p.Auth.CredentialParts[0]
				if part.In != "header" || part.Name != c.header || part.Prefix != c.prefix || !part.Secret {
					t.Fatal("credential placement must match the documented REST authentication")
				}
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
				t.Error("proxy caps must retain the runtime's defaults")
			}
			requireSource := func(fact, url string) {
				t.Helper()
				if !slices.ContainsFunc(p.Sources, func(s Source) bool {
					return s.Fact == fact && s.URL == url && s.FetchedAt == "2026-11-16"
				}) {
					t.Errorf("missing 2026-11-16 source for %s: %s", fact, url)
				}
			}
			requireSource("x-gateway.proxy.baseUrl", c.baseSource)
			requireSource(authFact, c.authSource)
			for _, url := range c.methodSources {
				requireSource("x-gateway.proxy.allowedMethods", url)
			}
			if p.Version != c.version {
				t.Errorf("version %s; want minor bump to %s", p.Version, c.version)
			}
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

// An API hostname or a matching bearer scheme alone does not establish that
// this provider's actual credential is usable there. Do not invent credentials,
// change their placement, or choose a tenant/region while adding declarations.
func TestRepoCatalogBatch2DoesNotInferAPICompatibility(t *testing.T) {
	cat, err := validateRepoCatalog(os.DirFS(repoCatalogRoot))
	if err != nil {
		t.Fatalf("catalog/connectors is not valid:\n%v", err)
	}
	for _, c := range []struct {
		app, provider, reason string
	}{
		{"stripe", "oauth", "MCP OAuth credential is not documented for direct Stripe API requests"},
		{"notion", "mcp", "MCP OAuth is not an API integration token"},
		{"notion", "mcp-token", "MCP token is documented for mcp.notion.com, not api.notion.com"},
		{"hubspot", "mcp", "MCP connector token compatibility with the CRM API is unproven"},
		{"sentry", "mcp", "MCP OAuth token compatibility with sentry.io/api is unproven"},
		{"asana", "mcp", "Asana explicitly restricts MCP app tokens to its MCP server"},
		{"atlassian", "rovo-mcp", "agent-interface OAuth scopes do not establish Jira/Confluence REST access"},
		{"atlassian", "service-account-key", "Rovo service-account credential REST scope compatibility is unproven"},
		{"zendesk", "mcp", "Bridge OAuth is unproven for REST and REST needs a tenant-specific host"},
		{"intercom", "mcp", "MCP OAuth token compatibility with the REST API is unproven"},
		{"intercom", "api-key", "one fixed proxy destination cannot preserve the record's US/EU region selection"},
		{"todoist", "local", "local_setup has no gateway-held HTTP credential"},
		{"vercel", "mcp", "the declared openid MCP grant does not establish REST API permissions"},
		{"tavily", "api-key", "REST requires bearer auth, not the declared tavilyApiKey query parameter"},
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
			if p.XGateway != nil && p.XGateway.Proxy != nil {
				t.Errorf("unexpected proxy declaration: %s", c.reason)
			}
		})
	}
}
