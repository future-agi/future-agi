//go:build !external_connector_catalog

package connectors

import (
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"testing"
)

// The image is built with this tag, and no other test run is.
func TestTheBuildThatReadsTheBundleFromAFile(t *testing.T) {
	file, err := filepath.Abs("dist/catalog.json.gz")
	if err != nil {
		t.Fatal(err)
	}
	tests := []string{"TestExternalBundleIsReadOnce", "TestExternalBundleDamagedStopsTheStart", "TestTheBundleIsKeptPacked"}
	cmd := exec.Command("go", "test", "-count=1", "-v", "-tags", "external_connector_catalog", "-run", "^("+strings.Join(tests, "|")+")$", ".")
	cmd.Env = append(os.Environ(), envConnectorCatalogFile+"="+file)
	out, err := cmd.CombinedOutput()
	if err != nil {
		t.Fatalf("%v\n%s", err, out)
	}
	for _, name := range tests {
		if !strings.Contains(string(out), "--- PASS: "+name+" ") {
			t.Errorf("%s did not run\n%s", name, out)
		}
	}
}
