package emit

import (
	"os"
	"path/filepath"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/connectorcatalog/manifest"
)

// Wave 6 of the OAuth hosted-MCP connectors. Each added app signs in with
// the vendor's own authorization server, which registers clients itself
// (dcr or cimd), so OSS's `omega mcp login` cannot sign in to it and the OSS
// registry leaves it out; EE reads a pre-registered client from its
// environment and gets none. Apps the vendor's own pages could not confirm
// are skipped, and a skipped app must stay absent. ActiveCampaign left this
// list when it was added as a REST connector over its API key: it was
// skipped here only for having no MCP OAuth path. BambooHR left it when its
// vendor documented an MCP server of its own.
var (
	wave6Added   = []string{"folk", "hibob"}
	wave6Skipped = []string{"dynamics365", "metabase", "okta", "rippling", "zoho-desk", "heap"}
)

func repoCatalog6(t *testing.T) *manifest.Catalog {
	t.Helper()
	cat, err := manifest.LoadDir(os.DirFS(filepath.Join("..", "..", "..", "catalog", "connectors")))
	if err != nil {
		t.Fatal(err)
	}
	return cat
}

func TestOSSWave6AppsAreListedByTheCatalogButLeftOutOfOSS(t *testing.T) {
	cat := repoCatalog6(t)
	byID := map[string]*manifest.App{}
	for _, a := range cat.Apps {
		byID[a.ID] = a
	}
	for _, id := range wave6Added {
		app := byID[id]
		if app == nil {
			t.Errorf("%s: not in the catalog", id)
			continue
		}
		p := app.Provider("mcp")
		if p == nil || p.Kind != manifest.KindVendorMCP || p.Auth.Kind != manifest.AuthOAuth2 || p.Auth.OAuth2 == nil || !p.Auth.OAuth2.PKCE {
			t.Errorf("%s: want a vendor_mcp oauth2 provider with PKCE", id)
			continue
		}
		if got := len(manifest.EligibleForOSS(app)); got != 1 {
			t.Errorf("%s: %d OSS-eligible servers, want 1", id, got)
		}
		if listed := manifest.OSSListed(app); len(listed) != 0 {
			t.Errorf("%s: OSS lists it, but its OAuth server accepts only self-registering clients", id)
		}
		if _, ok := manifest.EligibleForEE(app); ok {
			t.Errorf("%s: EE would receive it, but it has no pre-registered client", id)
		}
	}
	for _, id := range wave6Skipped {
		if app := byID[id]; app != nil {
			for _, p := range app.Providers {
				if p.Kind != manifest.KindREST {
					t.Errorf("%s: skipped in wave 6 for MCP OAuth, but has non-REST provider %s (%s)", id, p.ID, p.Kind)
				}
			}
			if listed := manifest.OSSListed(app); len(listed) != 0 {
				t.Errorf("%s: OSS lists %d server(s), want none", id, len(listed))
			}
		}
	}
}
