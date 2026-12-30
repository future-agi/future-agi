package server

import (
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/catalog"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

// A Vercel key saved without a model list is listed with Vercel's catalog
// (orgModelObjectsForID), so a call of a listed model must run on that key.
func TestOrgRouteServesTheCatalogOfAVercelKeyWithoutModels(t *testing.T) {
	const listed = "anthropic/claude-sonnet-4"
	vercel := func(models ...string) *tenant.ProviderConfig {
		return &tenant.ProviderConfig{APIKey: "vercel-byok-key", Enabled: true, BaseURL: "https://vercel.example.com", APIFormat: "openai", Models: models}
	}
	for _, tc := range []struct {
		name      string
		providers map[string]*tenant.ProviderConfig
		model     string
		provider  string
		upstream  string
	}{
		{"a listed model", map[string]*tenant.ProviderConfig{"vercel-ai-gateway": vercel()}, listed, "vercel-ai-gateway", listed},
		{"behind the provider's name", map[string]*tenant.ProviderConfig{"vercel": vercel()}, "vercel/" + listed, "vercel", listed},
		{"a model the catalog does not have", map[string]*tenant.ProviderConfig{"vercel-ai-gateway": vercel()}, "anthropic/no-such-model", "", ""},
		{"an explicit list is the whole list", map[string]*tenant.ProviderConfig{"vercel-ai-gateway": vercel("openai/gpt-5")}, listed, "", ""},
		{"a key that is off", map[string]*tenant.ProviderConfig{"vercel-ai-gateway": {APIKey: "k", BaseURL: "https://vercel.example.com"}}, listed, "", ""},
		{"another provider without a list", map[string]*tenant.ProviderConfig{"some-proxy": vercel()}, listed, "", ""},
		{"a provider that names the model goes first", map[string]*tenant.ProviderConfig{
			"vercel-ai-gateway": vercel(),
			"zz-proxy":          {APIKey: "proxy-key", Enabled: true, BaseURL: "https://proxy.example.com", APIFormat: "openai", Models: []string{listed}},
		}, listed, "zz-proxy", listed},
	} {
		t.Run(tc.name, func(t *testing.T) {
			org := &tenant.OrgConfig{Providers: tc.providers}
			g := newManagedTestGateway(t, org)
			g.srv.handlers.catalog.Put(&catalog.Snapshot{
				ProviderID:    "fagi-managed",
				Source:        catalog.OriginLive,
				CatalogSource: catalog.SourceVercel,
				FetchedAt:     time.Now(),
				Models:        map[string]*catalog.Model{listed: sellableModel(listed)},
			})
			p, provider, upstream, _, err := g.srv.handlers.orgRouteFor(nil, "org-m", org, tc.model)
			if err != nil {
				t.Fatalf("orgRouteFor(%q): %v", tc.model, err)
			}
			if tc.provider == "" {
				if p != nil {
					t.Fatalf("orgRouteFor(%q) = %q, want no provider of the org", tc.model, provider)
				}
				return
			}
			if p == nil || provider != tc.provider || upstream != tc.upstream {
				t.Fatalf("orgRouteFor(%q) = provider %q, upstream %q (built: %v), want %q, %q", tc.model, provider, upstream, p != nil, tc.provider, tc.upstream)
			}
		})
	}
}
