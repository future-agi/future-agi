package emit

import (
	"os"
	"path/filepath"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/connectorcatalog/manifest"
)

// wave4Root is agentcc-gateway/catalog/connectors, from this package.
var wave4Root = filepath.Join("..", "..", "..", "catalog", "connectors")

// TestOAuthWave4OSSListing pins what OSS receives of catalog OAuth wave 4.
// Every wave 4 app is a hosted MCP server that signs in with a self-registering
// OAuth client (CIMD or dynamic registration), which OSS's omega mcp login
// cannot complete, so none is listed in OSS.
func TestOAuthWave4OSSListing(t *testing.T) {
	cat, err := manifest.LoadDir(os.DirFS(wave4Root))
	if err != nil {
		t.Fatalf("catalog/connectors does not load:\n%v", err)
	}
	for _, app := range []string{
		"shippo", "gumroad", "mollie", "pendo",
		"productboard", "coinbase", "customer-io", "livechat-text",
	} {
		a := cat.App(app)
		if a == nil {
			t.Errorf("app %s is not in the catalog", app)
			continue
		}
		if a.Provider("mcp") == nil {
			t.Errorf("app %s has no provider mcp", app)
			continue
		}
		if listed := manifest.OSSListed(a); len(listed) != 0 {
			t.Errorf("app %s: OSS lists %d server(s), want none", app, len(listed))
		}
	}
}
