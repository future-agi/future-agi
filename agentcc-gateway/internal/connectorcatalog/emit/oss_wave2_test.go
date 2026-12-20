package emit

import (
	"os"
	"path/filepath"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/connectorcatalog/manifest"
)

// wave2Root is agentcc-gateway/catalog/connectors, from this package.
var wave2Root = filepath.Join("..", "..", "..", "catalog", "connectors")

// TestOAuthWave2OSSListing pins what OSS receives of catalog OAuth wave 2.
// Every wave 2 app is a hosted MCP server that signs in with OAuth that OSS's
// omega mcp login cannot complete (self-registering clients, a pre-registered
// client of the organization's own, or a per-tenant sign-in), so none is
// listed in OSS.
func TestOAuthWave2OSSListing(t *testing.T) {
	cat, err := manifest.LoadDir(os.DirFS(wave2Root))
	if err != nil {
		t.Fatalf("catalog/connectors does not load:\n%v", err)
	}
	for _, c := range []struct{ app, provider string }{
		{"microsoft-entra-id", "admin-mcp"},
		{"miro", "mcp"},
		{"help-scout", "mcp"},
		{"capsule-crm", "mcp"},
		{"basecamp", "mcp"},
		{"front", "mcp"},
		{"elevenlabs", "mcp"},
		{"railway", "mcp"},
	} {
		a := cat.App(c.app)
		if a == nil {
			t.Errorf("app %s is not in the catalog", c.app)
			continue
		}
		if a.Provider(c.provider) == nil {
			t.Errorf("app %s has no provider %s", c.app, c.provider)
			continue
		}
		if listed := manifest.OSSListed(a); len(listed) != 0 {
			t.Errorf("app %s: OSS lists %d server(s), want none", c.app, len(listed))
		}
	}
}
