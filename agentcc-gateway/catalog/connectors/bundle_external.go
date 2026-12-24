//go:build external_connector_catalog

package connectors

import "os"

func loadBundleJSONGzip() []byte {
	data, err := readExternalBundle(os.Getenv(envConnectorCatalogFile), defaultExternalBundlePaths)
	if err != nil {
		panic("connectors: " + err.Error())
	}
	return data
}
