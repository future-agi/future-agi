// Package connectors is the connector catalog the gateway reads:
// the bundle agentcc-catalog build writes,
// dist/catalog.json.gz (compressed connector-catalog-bundle/v1), embedded at
// build time, or an operator's catalog directory (connectors.catalog_dir) in
// its place. Either is checked as the catalog's own records are:
// connector-manifest/v1, L0 and L1 (the catalog loader). A server added from
// the catalog (its catalog_ref) takes its declared credential parts from it.
package connectors

import (
	"bytes"
	"compress/gzip"
	_ "embed"
	"errors"
	"fmt"
	"io"
	"os"
	"strings"
	"sync"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/connectorcatalog/bundle"
	"github.com/futureagi/agentcc-gateway/internal/connectorcatalog/manifest"
)

//go:embed dist/catalog.json.gz
var bundleJSONGzip []byte

// BundleJSON is dist/catalog.json as built (decompressed from the embedded gzip bundle).
var BundleJSON = mustGunzip(bundleJSONGzip)

// Capture the build-embedded bytes before any external caller can mutate the
// legacy exported slice. Admission and revision evidence use this same copy.
var embeddedCatalogJSON = string(BundleJSON)

func mustGunzip(gz []byte) []byte {
	r, err := gzip.NewReader(bytes.NewReader(gz))
	if err != nil {
		panic("connectors: invalid embedded dist/catalog.json.gz: " + err.Error())
	}
	defer r.Close()
	out, err := io.ReadAll(r)
	if err != nil {
		panic("connectors: failed decompressing embedded dist/catalog.json.gz: " + err.Error())
	}
	return out
}

// Catalog is a loaded connector catalog and where it came from.
type Catalog struct {
	// Records are the catalog's apps, providers and platforms.
	Records *manifest.Catalog
	// Source names it in logs: the embedded bundle's version and sha256, or
	// the operator's directory.
	Source string
	// Set only by Embedded after validation of the exact embedded bytes.
	runtimeSnapshot *runtimeSnapshot
}

// Embedded decodes the embedded bundle and checks its records, once.
var Embedded = sync.OnceValues(func() (*Catalog, error) {
	return embeddedFrom([]byte(embeddedCatalogJSON))
})

// embeddedFrom is the admission of the embedded bundle's bytes: decoded,
// checked as the catalog's own records are, refused if it holds a test-only
// record, and captured as the runtime snapshot.
func embeddedFrom(data []byte) (*Catalog, error) {
	b, err := bundle.Decode(data)
	if err != nil {
		return nil, fmt.Errorf("the embedded connector catalog (dist/catalog.json): %w", err)
	}
	cat, err := b.Catalog()
	if err != nil {
		return nil, fmt.Errorf("the embedded connector catalog (dist/catalog.json): %w", err)
	}
	if err := checkNoTestOnly(cat); err != nil {
		return nil, fmt.Errorf("the embedded connector catalog (dist/catalog.json): %w", err)
	}
	snapshot, err := captureRuntimeSnapshot(cat, data)
	if err != nil {
		return nil, err
	}
	return &Catalog{Records: cat, Source: "embedded bundle " + b.Version + " (sha256 " + b.SHA256 + ")", runtimeSnapshot: snapshot}, nil
}

// LoadDir reads an operator's catalog directory (the catalog/connectors
// layout: apps/<app-id>/app.yaml, apps/<app-id>/providers/<provider-id>.yaml,
// platforms/<platform-id>.yaml) and checks its records as agentcc-catalog
// does (the schema and L0, L1); a directory that is missing, not one, or
// holds no app is refused, never read as an empty catalog.
func LoadDir(dir string) (*Catalog, error) {
	info, err := os.Stat(dir)
	if err != nil || !info.IsDir() {
		return nil, fmt.Errorf("connectors.catalog_dir %s is not a directory", dir)
	}
	cat, err := manifest.LoadDir(os.DirFS(dir))
	if err != nil {
		return nil, fmt.Errorf("connectors.catalog_dir %s: the records are not valid:\n%w", dir, err)
	}
	if err := manifest.CheckL1(cat); err != nil {
		return nil, fmt.Errorf("connectors.catalog_dir %s: the records fail L1:\n%w", dir, err)
	}
	if len(cat.Apps) == 0 {
		return nil, errors.New("connectors.catalog_dir " + dir + " holds no app (apps/<app-id>/app.yaml)")
	}
	if testOnly := manifest.TestOnly(cat); len(testOnly) > 0 && !config.AllowTestConnectors() {
		return nil, fmt.Errorf("connectors.catalog_dir %s holds test-only records (%s): they are admitted only on a staging gateway that sets %s=1; "+
			"remove them from the directory, or leave the gateway without a catalog directory", dir, strings.Join(testOnly, ", "), config.EnvAllowTestConnectors)
	}
	return &Catalog{Records: cat, Source: "connectors.catalog_dir " + dir}, nil
}

// checkNoTestOnly refuses a catalog that holds a test-only record (lifecycle
// status test), whatever AGENTCC_ALLOW_TEST_CONNECTORS says: the embedded
// catalog is what every deployment ships, and a mock connector is never in it.
func checkNoTestOnly(cat *manifest.Catalog) error {
	if testOnly := manifest.TestOnly(cat); len(testOnly) > 0 {
		return fmt.Errorf("holds test-only records (%s), which are never part of the embedded catalog", strings.Join(testOnly, ", "))
	}
	return nil
}

// Load is the catalog the gateway uses: the operator's directory when dir is
// set, else the embedded bundle.
func Load(dir string) (*Catalog, error) {
	if dir != "" {
		return LoadDir(dir)
	}
	return Embedded()
}
