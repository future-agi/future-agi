//go:build !external_connector_catalog

package connectors

import _ "embed"

//go:embed dist/catalog.json.gz
var bundleJSONGzip []byte

func loadBundleJSONGzip() []byte {
	return bundleJSONGzip
}
