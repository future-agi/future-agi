//go:build external_connector_catalog

package connectors

import (
	"bytes"
	"encoding/json"
	"os"
	"path/filepath"
	"strings"
	"testing"
)

// The file is replaced while the process runs: what the process started with
// is what it goes on using.
func TestExternalBundleIsReadOnce(t *testing.T) {
	packed, err := os.ReadFile("dist/catalog.json.gz")
	if err != nil {
		t.Fatal(err)
	}
	if file := os.Getenv(startFixture); file != "" {
		if err := os.WriteFile(file, []byte("another file"), 0o600); err != nil {
			t.Fatal(err)
		}
		if !bytes.Equal(bundleGzip, packed) || !json.Valid(BundleJSON()) {
			t.Fatal("not the bundle the process started with")
		}
		return
	}
	file := filepath.Join(t.TempDir(), "catalog.json.gz")
	if err := os.WriteFile(file, packed, 0o600); err != nil {
		t.Fatal(err)
	}
	if out, err := startProcess(t, "TestExternalBundleIsReadOnce", startFixture+"="+file, envConnectorCatalogFile+"="+file); err != nil {
		t.Fatalf("%v\n%s", err, out)
	}
}

func TestExternalBundleDamagedStopsTheStart(t *testing.T) {
	if os.Getenv(startFixture) != "" {
		return
	}
	packed, err := os.ReadFile("dist/catalog.json.gz")
	if err != nil {
		t.Fatal(err)
	}
	// The last eight bytes are the checksum and the size of the content.
	checksum := bytes.Clone(packed)
	checksum[len(checksum)-8] ^= 1
	for name, content := range map[string][]byte{
		"not an archive": []byte("{}"), "cut short": packed[:len(packed)/2], "a wrong checksum": checksum,
	} {
		t.Run(name, func(t *testing.T) {
			file := filepath.Join(t.TempDir(), "catalog.json.gz")
			if err := os.WriteFile(file, content, 0o600); err != nil {
				t.Fatal(err)
			}
			out, err := startProcess(t, "TestExternalBundleDamagedStopsTheStart", envConnectorCatalogFile+"="+file)
			if err == nil || !strings.Contains(out, "connectors: invalid embedded dist/catalog.json.gz") {
				t.Fatalf("the process started: %v\n%s", err, out)
			}
		})
	}
}
