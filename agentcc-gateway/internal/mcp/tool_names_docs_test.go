package mcp

import (
	"os"
	"path/filepath"
	"strings"
	"testing"
)

// Regression test for OME-1476: verify gateway MCP namespace uses double underscore
// and FA docs show both the gateway (__) and local Omega CLI (_) cfdocs examples.
func TestMCPToolNamesGatewayDoubleUnderscoreAndDocs(t *testing.T) {
	reg := NewRegistry("__")
	reg.RegisterServer("cfdocs", []Tool{
		{Name: "search_cloudflare_documentation", Description: "Search Cloudflare docs"},
	})
	if _, ok := reg.ResolveTool("cfdocs__search_cloudflare_documentation"); !ok {
		t.Fatal("expected gateway registry to resolve cfdocs__search_cloudflare_documentation")
	}
	if _, ok := reg.ResolveTool("cfdocs_search_cloudflare_documentation"); ok {
		t.Fatal("gateway registry should not resolve single-underscore cfdocs_search_cloudflare_documentation")
	}

	root := filepath.Join("..", "..", "..")
	for _, rel := range []string{"agentcc-gateway/README.md", "INSTALLATION.md"} {
		data, err := os.ReadFile(filepath.Join(root, rel))
		if err != nil {
			t.Fatalf("read %s: %v", rel, err)
		}
		text := string(data)
		for _, want := range []string{
			"cfdocs__search_cloudflare_documentation",
			"cfdocs_search_cloudflare_documentation",
		} {
			if !strings.Contains(text, want) {
				t.Errorf("%s missing %q", rel, want)
			}
		}
	}
}
