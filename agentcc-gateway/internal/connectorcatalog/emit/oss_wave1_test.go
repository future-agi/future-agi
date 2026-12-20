package emit

import (
	"os"
	"path/filepath"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/connectorcatalog/manifest"
)

// wave1Root is agentcc-gateway/catalog/connectors, from this package.
var wave1Root = filepath.Join("..", "..", "..", "catalog", "connectors")

// TestOAuthWave1OSSListing pins what OSS receives of catalog OAuth wave 1.
// Every wave 1 app is a hosted MCP server that signs in with CIMD or dynamic
// client registration, and OSS's omega mcp login cannot self-register, so each
// is excluded from the OSS listing. The apps whose vendor offers no official
// hosted OAuth MCP server (Shopify, QuickBooks) are not in the catalog at all.
func TestOAuthWave1OSSListing(t *testing.T) {
	cat, err := manifest.LoadDir(os.DirFS(wave1Root))
	if err != nil {
		t.Fatalf("catalog/connectors does not load:\n%v", err)
	}
	for _, c := range []struct{ app, provider string }{
		{"typeform", "mcp"},
		{"greenhouse", "mcp"},
		{"launchdarkly", "mcp"},
		{"clay", "mcp"},
		{"jotform", "mcp"},
		{"amazon", "mcp"},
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
			t.Errorf("app %s: OSS lists %d server(s), want none (it cannot sign in to a CIMD/DCR-only server)", c.app, len(listed))
		}
	}
	// Shopify and QuickBooks have no official hosted OAuth MCP server; they are
	// present only as our own REST connectors, never as MCP sign-in providers or
	// OSS listings.
	for _, id := range []string{"shopify", "quickbooks"} {
		if a := cat.App(id); a != nil {
			for _, p := range a.Providers {
				if p.Kind != manifest.KindREST {
					t.Errorf("%s provider %s is %s, but its vendor offers no official hosted OAuth MCP server", id, p.ID, p.Kind)
				}
			}
			if listed := manifest.OSSListed(a); len(listed) != 0 {
				t.Errorf("%s: OSS lists %d server(s), want none", id, len(listed))
			}
		}
	}
}
