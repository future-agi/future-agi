package connectors

import (
	"os"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/connectorcatalog/manifest"
)

// TestMarketplaceTwinsConsolidatedAndAliasResolvable pins the seven vendor
// MCP twins consolidated into their product: each twin stays in the catalog
// as a sunset alias whose replacedBy resolves to the product, and the
// product carries the twin's provider, so one card lists every auth method.
func TestMarketplaceTwinsConsolidatedAndAliasResolvable(t *testing.T) {
	cat, err := manifest.LoadDir(os.DirFS("."))
	if err != nil {
		t.Fatalf("LoadCatalog: %v", err)
	}
	pairs := [][2]string{
		{"grafana", "grafana-mcp"},
		{"axiom", "axiom-mcp"},
		{"clickhouse", "clickhouse-mcp"},
		{"digitalocean", "digitalocean-mcp"},
		{"github", "github-remote-mcp"},
		{"gitlab", "gitlab-remote-mcp"},
		{"incident-io", "incident-io-mcp"},
	}
	for _, pair := range pairs {
		canonID, twinID := pair[0], pair[1]
		twin := cat.App(twinID)
		if twin == nil {
			t.Fatalf("expected sunset alias record %s to remain present", twinID)
		}
		if twin.Lifecycle.Status != "sunset" || twin.Lifecycle.ReplacedBy != canonID {
			t.Fatalf("%s lifecycle = %+v, want status=sunset replacedBy=%s", twinID, twin.Lifecycle, canonID)
		}
		resolved, chain := manifest.ResolveAppAlias(cat, twinID)
		if resolved == nil || resolved.ID != canonID {
			t.Fatalf("ResolveAppAlias(%s) = %+v, want %s", twinID, resolved, canonID)
		}
		if len(chain) != 1 || chain[0] != twinID {
			t.Fatalf("ResolveAppAlias(%s) chain = %v, want [%s]", twinID, chain, twinID)
		}
		if resolved.Provider("vendor-mcp") == nil {
			t.Fatalf("canonical app %s missing consolidated vendor-mcp provider", canonID)
		}
	}
}
