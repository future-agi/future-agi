package common

import (
	"net/url"
	"strings"
)

// VendorAt is vendor when baseURL is on one of its hosts, else "". A host that
// starts with a dot stands for every name under it.
func VendorAt(baseURL, vendor string, hosts ...string) string {
	u, err := url.Parse(baseURL)
	if err != nil || u.Scheme != "https" {
		return ""
	}
	for _, host := range hosts {
		if name := strings.ToLower(u.Hostname()); name == host || host[0] == '.' && strings.HasSuffix(name, host) {
			return vendor
		}
	}
	return ""
}
