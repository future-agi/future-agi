package mcp

import (
	"os"
	"path/filepath"
	"strings"
	"testing"
)

func TestGatewayVsCLIToolNamingDocsExample(t *testing.T) {
	reg := NewRegistry("__")
	reg.RegisterServer("cfdocs", []Tool{
		{Name: "search_cloudflare_documentation", Description: "Search Cloudflare docs"},
	})

	const gatewayName = "cfdocs__search_cloudflare_documentation"
	const cliName = "cfdocs_search_cloudflare_documentation"

	if got, ok := reg.ResolveTool(gatewayName); !ok || got.OrigName != "search_cloudflare_documentation" {
		t.Fatalf("expected gateway registry to expose %q, got ok=%v tool=%+v", gatewayName, ok, got)
	}
	if _, ok := reg.ResolveTool(cliName); ok {
		t.Fatalf("expected gateway registry with double-underscore separator not to expose CLI name %q", cliName)
	}

	repoRoot := filepath.Join("..", "..", "..")
	for _, rel := range []string{
		filepath.Join("docs", "gateway", "mcp.md"),
		"INSTALLATION.md",
		filepath.Join("agentcc-gateway", "README.md"),
	} {
		raw, err := os.ReadFile(filepath.Join(repoRoot, rel))
		if err != nil {
			t.Fatalf("read %s: %v", rel, err)
		}
		text := string(raw)
		if !strings.Contains(text, gatewayName) || !strings.Contains(text, cliName) {
			t.Errorf("%s must show both %q and %q side by side", rel, gatewayName, cliName)
		}
	}
}
