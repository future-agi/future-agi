package connectors

import (
	"bytes"
	"os"
	"path/filepath"
	"strings"
	"testing"
)

func TestReadExternalBundleExplicitPath(t *testing.T) {
	gz, err := readExternalBundle("dist/catalog.json.gz", nil)
	if err != nil {
		t.Fatalf("readExternalBundle(dist/catalog.json.gz): %v", err)
	}
	if !bytes.Equal(mustGunzip(gz), BundleJSON) {
		t.Fatal("decompressed external bundle differs from BundleJSON")
	}

	missing := filepath.Join(t.TempDir(), "missing.json.gz")
	_, err = readExternalBundle(missing, []string{"dist/catalog.json.gz"})
	if err == nil {
		t.Fatal("expected error when explicit catalog path does not exist")
	}
	if !strings.Contains(err.Error(), envConnectorCatalogFile) {
		t.Fatalf("expected error to mention %s, got: %v", envConnectorCatalogFile, err)
	}
}

func TestReadExternalBundleFallbackOrder(t *testing.T) {
	missing := filepath.Join(t.TempDir(), "absent.json.gz")
	gz, err := readExternalBundle("", []string{missing, "dist/catalog.json.gz"})
	if err != nil {
		t.Fatalf("expected fallback to second candidate path, got error: %v", err)
	}
	if !bytes.Equal(mustGunzip(gz), BundleJSON) {
		t.Fatal("decompressed fallback bundle differs from BundleJSON")
	}

	dirPath := t.TempDir()
	_, err = readExternalBundle("", []string{dirPath, "dist/catalog.json.gz"})
	if err == nil {
		t.Fatal("expected non-ErrNotExist error when candidate path is a directory")
	}

	missing2 := filepath.Join(t.TempDir(), "absent2.json.gz")
	_, err = readExternalBundle("", []string{missing, missing2})
	if err == nil {
		t.Fatal("expected error when all default paths are missing")
	}
	for _, want := range []string{missing, missing2, envConnectorCatalogFile} {
		if !strings.Contains(err.Error(), want) {
			t.Fatalf("expected error %q to contain %q", err.Error(), want)
		}
	}
}

func TestDockerfilePackagesConnectorCatalogOnce(t *testing.T) {
	raw, err := os.ReadFile("../../Dockerfile")
	if err != nil {
		t.Fatalf("read Dockerfile: %v", err)
	}
	content := string(raw)

	wantGatewayBuild := `go build -tags external_connector_catalog -trimpath -ldflags="-s -w" -o agentcc-gateway ./cmd/agentcc/`
	if !strings.Contains(content, wantGatewayBuild) {
		t.Fatalf("Dockerfile missing external_connector_catalog build tag for agentcc-gateway: want %q", wantGatewayBuild)
	}
	wantConnectorsBuild := `go build -tags external_connector_catalog -trimpath -ldflags="-s -w" -o agentcc-connectors ./cmd/agentcc-connectors/`
	if !strings.Contains(content, wantConnectorsBuild) {
		t.Fatalf("Dockerfile missing external_connector_catalog build tag for agentcc-connectors: want %q", wantConnectorsBuild)
	}

	const copyLine = "COPY --from=builder /build/catalog/connectors/dist/catalog.json.gz /app/catalog.json.gz"
	if got := strings.Count(content, copyLine); got != 1 {
		t.Fatalf("Dockerfile: want exactly 1 %q, found %d", copyLine, got)
	}
}
