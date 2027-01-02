package manifest

import (
	"os"
	"slices"
	"testing"
)

// TestRepoCatalogListsBatch4Connectors pins the vendor-documented, fixed hosted
// endpoints and single-header credentials for six previously absent apps.
// Written before the records; evidence was read on 2026-11-16. This is a static
// catalog regression test, not a live authentication or conformance claim.
func TestRepoCatalogListsBatch4Connectors(t *testing.T) {
	cat, err := validateRepoCatalog(os.DirFS(repoCatalogRoot))
	if err != nil {
		t.Fatalf("catalog/connectors is not valid:\n%v", err)
	}
	for _, c := range []struct {
		app, url, header, prefix string
		source, pricingSource    string
		pricing, label, help     string
	}{
		{
			app: "dub", url: "https://mcp.dub.sh/mcp/dub-partners",
			header:        "Mcp-Dub-Token",
			source:        "https://dub.co/docs/mcp-server.md",
			pricingSource: "https://dub.co/help/article/free-trial.md",
			pricing:       "vendor_plan", label: "Dub API key",
			help: "Use a Dub API key for headless clients; do not share or commit it. Header-authenticated connections are not listed in the Connections card; revoke access by deleting the API key.",
		},
		{
			app: "inngest", url: "https://api.inngest.com/mcp",
			header: "Authorization", prefix: "Bearer ",
			source:        "https://www.inngest.com/docs-markdown/ai-dev-tools/mcp",
			pricingSource: "https://www.inngest.com/docs-markdown/durable-execution/limits",
			pricing:       "vendor_plan", label: "Inngest API key",
			help: "Use an Inngest API key, not a signing key; keep it out of source control and use the narrowest access needed. Some Cloud MCP tools change data; review tool calls before approval, especially in production.",
		},
		{
			app: "knock", url: "https://mcp.knock.app/mcp",
			header: "Authorization", prefix: "Bearer ",
			source:        "https://docs.knock.app/ai/mcp-server.md",
			pricingSource: "https://docs.knock.app/mapi-reference/billing/retrieve_summary.md",
			pricing:       "vendor_plan", label: "Knock service token",
			help: "Have an account owner or admin create a service token in Settings > Service tokens; it inherits full Management API access. Service-token sessions skip consent and enable all MCP capabilities, including deprecated ones; treat the token as a secret.",
		},
		{
			app: "mem0", url: "https://mcp.mem0.ai/mcp",
			header: "Authorization", prefix: "Bearer ",
			source:        "https://docs.mem0.ai/platform/mem0-mcp.md",
			pricingSource: "https://docs.mem0.ai/platform/pricing.md",
			pricing:       "vendor_metered", label: "Mem0 Platform API key",
			help: "Use a Mem0 Platform API key; keep it out of committed files. Memories live in your Mem0 account; free-plan adds require a separate LLM key after 30 days, billed by that provider.",
		},
		{
			app: "perigon", url: "https://mcp.perigon.io/v1/mcp",
			header: "Authorization", prefix: "Bearer ",
			source:        "https://perigon.io/docs/api/mcp",
			pricingSource: "https://perigon.io/docs/api/overview",
			pricing:       "vendor_plan", label: "Perigon API key",
			help: "Get a Perigon API key from the dashboard. Every tool permitted by the key is enabled by default, including Signal Insights sandbox tools; tool filtering does not expand permissions.",
		},
		{
			app: "rebrandly", url: "https://mcp.rebrandly.com/v1/mcp",
			header:        "REBRANDLY_API_KEY",
			source:        "https://developers.rebrandly.com/docs/mcp-installation.md",
			pricingSource: "https://developers.rebrandly.com/docs/mcp-installation.md",
			pricing:       "vendor_plan", label: "Rebrandly API key",
			help: "Create a dedicated API key from your Rebrandly profile > API > New API key; do not share or reuse it. Your account permissions and plan limits still apply.",
		},
	} {
		t.Run(c.app+"/api-key", func(t *testing.T) {
			app := cat.App(c.app)
			if app == nil {
				t.Fatalf("no app %s", c.app)
			}
			p := app.Provider("api-key")
			if p == nil {
				t.Fatal("missing api-key provider")
			}
			if app.Version != "1.0.0" || p.Version != "1.0.0" {
				t.Error("new app and provider must start at version 1.0.0")
			}
			if app.DefaultProvider != p.ID {
				t.Error("the documented api-key provider must remain the default provider")
			}
			for _, extra := range app.Providers {
				if extra.ID != p.ID && extra.ID != "mcp-oauth" && extra.ID != "managed" {
					t.Errorf("unexpected extra provider %q alongside documented api-key provider", extra.ID)
				}
			}
			if p.Kind != KindVendorMCP || p.Publisher != "vendor" || p.Transport.Kind != "http" || p.Auth.Kind != AuthAPIKey {
				t.Error("want vendor-published vendor_mcp over HTTP with api_key auth")
			}
			if !p.Hosted || p.Trusted || p.Quality.Tier != "listed" {
				t.Error("new records must be hosted, untrusted, and listed without review claims")
			}
			if p.VendorStatus.Label != "unknown" {
				t.Error("do not infer a GA, beta, or preview label absent an explicit vendor statement")
			}
			if p.Transport.URL != c.url || len(p.Transport.URLVariables) != 0 {
				t.Errorf("want fixed URL %q without tenant or regional variables; got %q", c.url, p.Transport.URL)
			}
			if p.Auth.OAuth2 != nil || p.Auth.ClientApproval != nil {
				t.Error("single-header credentials must not depend on OAuth setup or client approval")
			}
			if len(p.Auth.CredentialParts) != 1 {
				t.Fatalf("credential parts count %d; want exactly one", len(p.Auth.CredentialParts))
			}
			part := p.Auth.CredentialParts[0]
			if part.In != "header" || part.Name != c.header || part.Prefix != c.prefix || !part.Secret || part.Value != "" {
				t.Errorf("want a secret %s header with prefix %q and no stored value", c.header, c.prefix)
			}
			if part.Label != c.label || part.Help != c.help || part.HelpURL != c.source {
				t.Error("credential label, help, or help URL differs from the documented setup and warnings")
			}
			if p.Tools.Source != "upstream_mcp" || p.Tools.DefaultPosture != "ask" || len(p.AllTools()) != 0 {
				t.Error("discover tools upstream and ask before use; do not invent a curated tool list")
			}
			if p.Pricing.Model != c.pricing || p.Pricing.Source != c.pricingSource {
				t.Error("pricing model must retain its vendor documentation source")
			}
			assertSource := func(sources []Source, fact, url string) {
				t.Helper()
				if !slices.ContainsFunc(sources, func(s Source) bool {
					return s.Fact == fact && s.URL == url && s.FetchedAt == "2026-11-16"
				}) {
					t.Errorf("missing source for %s at %s fetched on 2026-11-16", fact, url)
				}
			}
			assertSource(app.Sources, "vendor.domains", c.source)
			for _, fact := range []string{"kind", "publisher", "transport.kind", "transport.url", "hosted", "accountModes", "auth.kind", "auth.credentialParts", "tools.source"} {
				assertSource(p.Sources, fact, c.source)
			}
			assertSource(p.Sources, "pricing.model", c.pricingSource)
			if c.app == "knock" {
				assertSource(p.Sources, "auth.credentialParts", "https://docs.knock.app/developer-tools/service-tokens.md")
			}
			if c.app == "mem0" {
				assertSource(p.Sources, "auth.credentialParts", c.pricingSource)
			}
			if !slices.ContainsFunc(OSSListed(app), func(s OSSServer) bool { return s.ID == c.app && s.Provider == p }) {
				t.Errorf("OSS does not list %s with its stable app ID", c.app)
			}
		})
	}
}
