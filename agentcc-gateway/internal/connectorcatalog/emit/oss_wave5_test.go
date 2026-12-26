package emit

import (
	"os"
	"path/filepath"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/connectorcatalog/manifest"
)

// wave5Root is agentcc-gateway/catalog/connectors, from this package.
var wave5Root = filepath.Join("..", "..", "..", "catalog", "connectors")

// TestOAuthWave5OSSListing pins what OSS receives of catalog OAuth wave 5.
// Every wave 5 app is a hosted MCP server whose OAuth sign-in OSS's omega mcp
// login cannot complete (a self-registering client, a vendor-approved client,
// or a pre-registered client of the organization's own), so none is listed.
func TestOAuthWave5OSSListing(t *testing.T) {
	cat, err := manifest.LoadDir(os.DirFS(wave5Root))
	if err != nil {
		t.Fatalf("catalog/connectors does not load:\n%v", err)
	}
	for _, app := range []string{
		"personio", "evernote", "freshbooks", "have-i-been-pwned",
		"kit", "kustomer", "tableau", "webex",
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
