package manifest

import (
	"errors"
	"net/url"
	"slices"
	"strings"
)

// Proxy fixes the vendor destination; omitted caps default to 1 MiB at runtime.
type Proxy struct {
	BaseURL          string   `json:"baseUrl" schema:"ref=httpsUrl"`
	AllowedMethods   []string `json:"allowedMethods" schema:"ref=httpMethod,len=1..5,unique"`
	MaxRequestBytes  int      `json:"maxRequestBytes,omitempty" schema:"range=1..8388608"`
	MaxResponseBytes int      `json:"maxResponseBytes,omitempty" schema:"range=1..8388608"`
}

// Validate also protects runtime callers that did not use the strict loader.
func (p *Proxy) Validate() error {
	bad := errors.New("/x-gateway/proxy: requires a fixed public https baseUrl, unique HTTP methods and bounded positive caps")
	if p == nil {
		return bad
	}
	u, err := url.Parse(p.BaseURL)
	if err != nil || checkHTTPSURL(p.BaseURL) != nil || strings.ContainsAny(p.BaseURL, "{}%\\?#") || strings.Contains(u.Path, "..") || strings.Contains(u.Path, "//") {
		return bad
	}
	if len(p.AllowedMethods) == 0 || len(p.AllowedMethods) > 5 || p.MaxRequestBytes < 0 || p.MaxRequestBytes > 8388608 || p.MaxResponseBytes < 0 || p.MaxResponseBytes > 8388608 {
		return bad
	}
	for i, method := range p.AllowedMethods {
		if !slices.Contains([]string{"GET", "POST", "PUT", "PATCH", "DELETE"}, method) || slices.Contains(p.AllowedMethods[:i], method) {
			return bad
		}
	}
	return nil
}
