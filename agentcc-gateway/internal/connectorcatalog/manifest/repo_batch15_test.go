package manifest

import (
	"os"
	"testing"
)

// TestRepoCatalogHasBatch15 pins ten more toolkits whose vendor publishes a
// hosted MCP server: seven sign in with MCP OAuth (the client registers
// itself, so OSS's omega mcp login lists none of them) and three take the
// user's own key.
func TestRepoCatalogHasBatch15(t *testing.T) {
	cat, err := validateRepoCatalog(os.DirFS(repoCatalogRoot))
	if err != nil {
		t.Fatalf("catalog/connectors is not valid:\n%v", err)
	}
	for _, c := range []struct {
		app, provider, auth string
	}{
		{"bitly", "mcp", "mcp_oauth"},
		{"cartesia", "mcp", "mcp_oauth"},
		{"cloudconvert", "mcp", "mcp_oauth"},
		{"comfy-cloud", "api-key", "api_key"},
		{"gocardless", "mcp", "mcp_oauth"},
		{"instantly", "api-key", "api_key"},
		{"openrouter", "mcp", "mcp_oauth"},
		{"productive", "mcp", "mcp_oauth"},
		{"reply-io", "api-key", "api_key"},
		{"runway", "mcp", "mcp_oauth"},
	} {
		a := cat.App(c.app)
		if a == nil {
			t.Errorf("no app %s", c.app)
			continue
		}
		p := a.Provider(c.provider)
		if p == nil {
			t.Errorf("app %s has no provider %s", c.app, c.provider)
			continue
		}
		if p.Kind != "vendor_mcp" || p.Auth.Kind != c.auth {
			t.Errorf("app %s: kind %q auth %q, want vendor_mcp %s", c.app, p.Kind, p.Auth.Kind, c.auth)
		}
		if c.auth == "mcp_oauth" && len(OSSListed(a)) != 0 {
			t.Errorf("app %s: OSS lists a server, want none (MCP OAuth with a self-registering client)", c.app)
		}
	}
}
