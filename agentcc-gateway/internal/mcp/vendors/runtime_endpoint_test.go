package vendors

import (
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/connectorcatalog/manifest"
)

// RuntimeEndpoint names the one URL a catalog record's server may dial on the
// connectors runtime: <runtime>/<app>/mcp for a futureagi-rest provider of a
// futureagi publisher, and nothing else.
func TestRuntimeEndpointOnlyForCatalogDeclaredCalls(t *testing.T) {
	cat := servedSetCatalog(t, []string{"org"})
	gate, err := NewClientAdmission(cat, "")
	if err != nil {
		t.Fatal(err)
	}
	const addr = "agentcc-connectors:8790"
	ref := func(app string) string {
		return app + "/futureagi-rest@" + cat.App(app).Provider("futureagi-rest").Version
	}
	for _, tc := range []struct {
		name, ref, url, addr string
		want                 bool
	}{
		{"declared", ref("google-docs"), "http://" + addr + "/google-docs/mcp", addr, true},
		{"older patch of the shipped major", "google-docs/futureagi-rest@" + major(cat) + ".0.0", "http://" + addr + "/google-docs/mcp", addr, true},
		{"another major version", "google-docs/futureagi-rest@99.0.0", "http://" + addr + "/google-docs/mcp", addr, false},
		{"no catalog ref (org-supplied)", "", "http://" + addr + "/google-docs/mcp", addr, false},
		{"unknown app", "nope/futureagi-rest@1.0.0", "http://" + addr + "/nope/mcp", addr, false},
		{"other provider", "google-docs/vendor-mcp@1.0.0", "http://" + addr + "/google-docs/mcp", addr, false},
		{"another app's path", ref("google-docs"), "http://" + addr + "/google-drive/mcp", addr, false},
		{"path traversal", ref("google-docs"), "http://" + addr + "/google-docs/mcp/../google-drive/mcp", addr, false},
		{"query", ref("google-docs"), "http://" + addr + "/google-docs/mcp?x=1", addr, false},
		{"https", ref("google-docs"), "https://" + addr + "/google-docs/mcp", addr, false},
		{"other host", ref("google-docs"), "http://evil:8790/google-docs/mcp", addr, false},
		{"userinfo", ref("google-docs"), "http://u@" + addr + "/google-docs/mcp", addr, false},
		{"runtime unset", ref("google-docs"), "http://" + addr + "/google-docs/mcp", "", false},
	} {
		t.Run(tc.name, func(t *testing.T) {
			if got := gate.RuntimeEndpoint(tc.ref, tc.url, tc.addr); got != tc.want {
				t.Fatalf("RuntimeEndpoint = %v, want %v", got, tc.want)
			}
		})
	}
}

func major(cat *manifest.Catalog) string {
	return majorVersion(cat.App("google-docs").Provider("futureagi-rest").Version)
}


func TestRuntimeEndpointAdmitsManagedRESTProviders(t *testing.T) {
	managed := &manifest.Provider{
		App:       "brave-search",
		ID:        "managed",
		Version:   "1.0.1",
		Kind:      manifest.KindREST,
		Publisher: "futureagi",
		Auth:      manifest.Auth{Kind: manifest.AuthManagedVendor},
	}
	nonManagedWithManagedID := &manifest.Provider{
		App:       "fake-managed",
		ID:        "managed",
		Version:   "1.0.0",
		Kind:      manifest.KindREST,
		Publisher: "futureagi",
		Auth:      manifest.Auth{Kind: manifest.AuthAPIKey},
	}
	vendorMCPManaged := &manifest.Provider{
		App:       "perplexity",
		ID:        "managed",
		Version:   "1.0.0",
		Kind:      manifest.KindVendorMCP,
		Publisher: "futureagi",
		Auth:      manifest.Auth{Kind: manifest.AuthManagedVendor},
	}
	cat := &manifest.Catalog{Apps: []*manifest.App{
		{ID: "brave-search", Providers: []*manifest.Provider{managed}},
		{ID: "fake-managed", Providers: []*manifest.Provider{nonManagedWithManagedID}},
		{ID: "perplexity", Providers: []*manifest.Provider{vendorMCPManaged}},
	}}
	gate, err := NewClientAdmission(cat, "")
	if err != nil {
		t.Fatal(err)
	}
	const addr = "agentcc-connectors:8090"
	for _, tc := range []struct {
		name, ref, url, addr string
		want                 bool
	}{
		{"managed REST exact", "brave-search/managed@1.0.1", "http://" + addr + "/brave-search/mcp", addr, true},
		{"managed REST older patch", "brave-search/managed@1.0.0", "http://" + addr + "/brave-search/mcp", addr, true},
		{"managed REST wrong major", "brave-search/managed@2.0.0", "http://" + addr + "/brave-search/mcp", addr, false},
		{"managed REST wrong path", "brave-search/managed@1.0.1", "http://" + addr + "/serper/mcp", addr, false},
		{"managed REST https refused", "brave-search/managed@1.0.1", "https://" + addr + "/brave-search/mcp", addr, false},
		{"managed id without managed_vendor auth", "fake-managed/managed@1.0.0", "http://" + addr + "/fake-managed/mcp", addr, false},
		{"managed vendor_mcp not connectors runtime", "perplexity/managed@1.0.0", "http://" + addr + "/perplexity/mcp", addr, false},
	} {
		t.Run(tc.name, func(t *testing.T) {
			if got := gate.RuntimeEndpoint(tc.ref, tc.url, tc.addr); got != tc.want {
				t.Fatalf("RuntimeEndpoint(%q, %q, %q) = %v, want %v", tc.ref, tc.url, tc.addr, got, tc.want)
			}
		})
	}
}
