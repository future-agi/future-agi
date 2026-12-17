package capability

import (
	"fmt"
	"net/http"
	"net/url"
	"slices"

	"github.com/futureagi/agentcc-gateway/internal/config"
)

// The fetch capability, shared by every fetch vendor adapter. Each adapter
// registers through ensureCapability with fetchSpec, so adapters added by
// separate changes agree on one Spec.
const (
	FetchCapability = "fetch"
	// FetchEndpointType is the endpoint type fetch calls are logged under.
	FetchEndpointType = "fetch"
	// maxFetchURLLen bounds the url a fetch request may name.
	maxFetchURLLen = 2048
)

var fetchSpec = Spec{Class: ClassStatelessCrossVendor, EndpointType: FetchEndpointType}

// ensureCapability registers capability with spec unless it is already
// registered with that same spec.
func ensureCapability(reg *Registry, capability string, spec Spec) error {
	if have, ok := reg.Spec(capability); ok {
		if have != spec {
			return fmt.Errorf("capability %q is already registered with a different spec", capability)
		}
		return nil
	}
	return reg.RegisterCapability(capability, spec)
}

// validFetchURL checks the url a fetch request names: http(s), a host, no
// credentials, bounded length.
func validFetchURL(raw string) error {
	if raw == "" || len(raw) > maxFetchURLLen {
		return fmt.Errorf("url is required and at most %d bytes", maxFetchURLLen)
	}
	u, err := url.Parse(raw)
	if err != nil || (u.Scheme != "http" && u.Scheme != "https") || u.Hostname() == "" || u.User != nil {
		return fmt.Errorf("url must be an http(s) URL without credentials")
	}
	return nil
}

// fetchRequest is the fetch capability's request body; an adapter maps only
// the fields it supports.
type fetchRequest struct {
	URL             string `json:"url"`
	Format          string `json:"format"`
	OnlyMainContent *bool  `json:"only_main_content"`
}

// fetchAdapters are the fetch vendors this gateway has an adapter for, by
// vendor id (the id of the vendor's price card).
func fetchAdapters() map[string]Adapter {
	return map[string]Adapter{
		FirecrawlVendor: FirecrawlAdapter{Client: http.DefaultClient},
		JinaVendor:      JinaAdapter{Client: http.DefaultClient},
	}
}

// registerFetch registers fetch and its adapters when the operator
// configured a fetch capability. capabilities.fetch.defaults.vendors, when
// set, names which of them register (a name with no adapter is ignored); else
// all do. The capability is registered once, under fetchSpec, and only when at
// least one vendor registers.
func registerFetch(reg *Registry, cfg *config.Config) error {
	fetch, ok := cfg.Capabilities.PerCapability[FetchCapability]
	if !ok {
		return nil
	}
	adapters := fetchAdapters()
	var vendors []string
	if names := pinnedProviders(map[string]interface{}{"provider": fetch.Defaults["vendors"]}); len(names) > 0 {
		for _, n := range names {
			if adapters[n] != nil && !slices.Contains(vendors, n) {
				vendors = append(vendors, n)
			}
		}
	} else {
		for v := range adapters {
			vendors = append(vendors, v)
		}
	}
	if len(vendors) == 0 {
		return nil
	}
	if err := ensureCapability(reg, FetchCapability, fetchSpec); err != nil {
		return err
	}
	for _, v := range slices.Sorted(slices.Values(vendors)) {
		if err := reg.Register(FetchCapability, v, adapters[v]); err != nil {
			return err
		}
	}
	return nil
}
