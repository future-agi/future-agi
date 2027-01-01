// Package connectors is the connector catalog the gateway reads:
// the bundle agentcc-catalog build writes,
// dist/catalog.json.gz (compressed connector-catalog-bundle/v1), embedded at
// build time (or read from disk when built with -tags external_connector_catalog),
// or an operator's catalog directory (connectors.catalog_dir) in
// its place. Either is checked as the catalog's own records are:
// connector-manifest/v1, L0 and L1 (the catalog loader). A server added from
// the catalog (its catalog_ref) takes its declared credential parts from it.
package connectors

import (
	"bytes"
	"compress/gzip"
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

const envConnectorCatalogFile = "AGENTCC_CONNECTOR_CATALOG_FILE"

var defaultExternalBundlePaths = []string{
	"/app/catalog.json.gz",
	"/app/backend/agentcc/connector_catalog/catalog.json.gz",
}

func readExternalBundle(explicitPath string, defaults []string) ([]byte, error) {
	if p := strings.TrimSpace(explicitPath); p != "" {
		data, err := os.ReadFile(p)
		if err != nil {
			return nil, fmt.Errorf("failed reading %s (%s): %w", envConnectorCatalogFile, p, err)
		}
		return data, nil
	}
	var lastErr error
	for _, p := range defaults {
		data, err := os.ReadFile(p)
		if err == nil {
			return data, nil
		}
		lastErr = err
		if !errors.Is(err, os.ErrNotExist) {
			return nil, fmt.Errorf("failed reading connector catalog bundle %s: %w", p, err)
		}
	}
	if lastErr == nil {
		return nil, fmt.Errorf("no connector catalog bundle path configured (set %s)", envConnectorCatalogFile)
	}
	return nil, fmt.Errorf("connector catalog bundle not found at %s (set %s): %w", strings.Join(defaults, ", "), envConnectorCatalogFile, lastErr)
}

// bundleGzip is dist/catalog.json.gz, read once when the process starts and
// kept packed: whatever needs the bundle later unpacks these same bytes, also
// when the file they came from has changed since. bundleSize is its size
// unpacked.
var bundleGzip, bundleSize = mustCheckGzip(loadBundleJSONGzip())

// mustCheckGzip reads gz to its end and keeps nothing of it, so a damaged
// archive stops the start and not the request that first unpacks it.
func mustCheckGzip(gz []byte) ([]byte, int64) {
	var size int64
	r, err := gzip.NewReader(bytes.NewReader(gz))
	if err == nil {
		size, err = io.Copy(io.Discard, r)
	}
	if err != nil {
		panic("connectors: invalid embedded dist/catalog.json.gz: " + err.Error())
	}
	return gz, size
}

// BundleJSON unpacks the bundle that the process started with. Unpacked it is
// many times the size of bundleGzip, so a caller takes what it needs and lets it go.
func BundleJSON() []byte {
	data := make([]byte, bundleSize)
	r, err := gzip.NewReader(bytes.NewReader(bundleGzip))
	if err == nil {
		_, err = io.ReadFull(r, data)
	}
	if err != nil {
		panic("connectors: failed decompressing embedded dist/catalog.json.gz: " + err.Error())
	}
	return data
}

// Catalog is a loaded connector catalog and where it came from.
type Catalog struct {
	// Records are the catalog's apps, providers and platforms.
	Records *manifest.Catalog
	// Source names it in logs: the embedded bundle's version and sha256, or
	// the operator's directory.
	Source string
	// Set only by LoadSealed after validation of the exact embedded bytes.
	runtimeSnapshot *runtimeSnapshot
}

// Embedded decodes the embedded bundle and checks its records, once. Its
// catalog holds the records and none of the bundle's bytes (see LoadSealed).
var Embedded = sync.OnceValues(func() (*Catalog, error) {
	return embeddedFrom(BundleJSON())
})

// embeddedFrom is the admission of the embedded bundle's bytes: decoded,
// checked as the catalog's own records are, and refused if it holds no
// provider or a test-only record.
func embeddedFrom(data []byte) (*Catalog, error) {
	b, err := bundle.Decode(data)
	if err != nil {
		return nil, fmt.Errorf("the embedded connector catalog (dist/catalog.json): %w", err)
	}
	cat, err := b.Catalog()
	if err != nil {
		return nil, fmt.Errorf("the embedded connector catalog (dist/catalog.json): %w", err)
	}
	if len(b.Providers) == 0 {
		return nil, errors.New("the embedded connector catalog (dist/catalog.json) holds no provider")
	}
	if err := checkNoTestOnly(cat); err != nil {
		return nil, fmt.Errorf("the embedded connector catalog (dist/catalog.json): %w", err)
	}
	return &Catalog{Records: cat, Source: "embedded bundle " + b.Version + " (sha256 " + b.SHA256 + ")"}, nil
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

// LoadSealed is Load for a process that attests the bytes it serves
// (RuntimeSnapshot): the embedded bundle's catalog also keeps every provider
// record as the bundle states it. A directory is never sealed.
func LoadSealed(dir string) (*Catalog, error) {
	if dir != "" {
		return LoadDir(dir)
	}
	data := BundleJSON()
	cat, err := embeddedFrom(data)
	if err != nil {
		return nil, err
	}
	if cat.runtimeSnapshot, err = captureRuntimeSnapshot(cat.Records, data); err != nil {
		return nil, err
	}
	return cat, nil
}
