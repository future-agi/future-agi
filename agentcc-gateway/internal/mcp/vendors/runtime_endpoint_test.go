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
