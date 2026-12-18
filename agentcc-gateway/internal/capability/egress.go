package capability

import (
	"errors"
	"fmt"
	"net"
	"net/http"
	"net/url"
	"strings"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/netguard"
)

// ReasonVendorEndpointNotAllowed is why a managed call is refused before any
// hold: the operator's base_url for the vendor is not https with a host.
const ReasonVendorEndpointNotAllowed = "vendor_endpoint_not_allowed"

// The managed key travels only on the transport the core hands every adapter
// (VendorCall.Client), so one rule holds for all of them, not for one adapter:
//   - redirects are manual: a 3xx is the vendor's answer, never followed, so
//     the key cannot be carried to another host;
//   - https only, to the vendor's fixed host: the host of the operator's
//     base_url for the card's vendor, and no other;
//   - the dial is pinned to public addresses: the check runs on the address
//     actually dialled, after DNS (netguard), so a private or rebinding
//     address is refused.
//
// An adapter must send its vendor request through call.Client.

// refuseEndpoint is the 503 for a managed vendor whose operator base_url is
// not an https URL with a host. It runs before the hold, so nothing is held.
func (c *Core) refuseEndpoint(capability string, cand candidate) *models.APIError {
	if err := checkVendorURL(cand.cred.BaseURL, c.allowPrivate(capability, cand.vendor)); err != nil {
		return managedUnavailable(capability, ReasonVendorEndpointNotAllowed)
	}
	return nil
}

func checkVendorURL(base string, allowPrivate bool) error {
	u, err := url.Parse(base)
	if err != nil || u.Host == "" {
		return errors.New("vendor base_url has no host")
	}
	if u.Scheme != "https" && !(allowPrivate && u.Scheme == "http") {
		return fmt.Errorf("vendor base_url scheme %q is not https", u.Scheme)
	}
	return nil
}

// allowPrivate is whether vendor of capability may be plain http on a private
// address: every vendor when AllowPrivateVendorHosts is set, else only those
// named in PrivateVendorHosts.
func (c *Core) allowPrivate(capability, vendor string) bool {
	return c.opts.AllowPrivateVendorHosts || c.opts.PrivateVendorHosts[capability+"/"+vendor]
}

// vendorClient is the HTTP client an adapter sends a vendor request through.
func (c *Core) vendorClient(cred Credential) *http.Client {
	return c.vendorClientAllow(cred, c.opts.AllowPrivateVendorHosts)
}

// vendorClientAllow is vendorClient for a vendor that may (allowPrivate) or
// may not be plain http on a private address.
func (c *Core) vendorClientAllow(cred Credential, allowPrivate bool) *http.Client {
	base := c.egress
	if allowPrivate && !c.opts.AllowPrivateVendorHosts {
		base = c.egressPrivate
	}
	host := ""
	if u, err := url.Parse(cred.BaseURL); err == nil {
		host = strings.ToLower(u.Host)
	}
	return &http.Client{
		Transport:     &fixedHostTransport{base: base, host: host, allowPrivate: allowPrivate},
		CheckRedirect: func(*http.Request, []*http.Request) error { return http.ErrUseLastResponse },
	}
}

func newEgressTransport(allowPrivate bool) *http.Transport {
	dialer := net.Dialer{Timeout: 10 * time.Second}
	dial := netguard.DialContext(dialer, false) // public addresses only, never loopback or private
	if allowPrivate {
		dial = dialer.DialContext // the echo test vendors on loopback
	}
	return &http.Transport{
		Proxy:                 nil,
		DialContext:           dial,
		ForceAttemptHTTP2:     true,
		TLSHandshakeTimeout:   10 * time.Second,
		MaxIdleConnsPerHost:   8,
		IdleConnTimeout:       90 * time.Second,
		ResponseHeaderTimeout: 0,
	}
}

// fixedHostTransport refuses any request that is not https to the vendor's
// fixed host, then sends it on the pinned, public-only transport.
type fixedHostTransport struct {
	base         http.RoundTripper
	host         string
	allowPrivate bool
}

func (t *fixedHostTransport) RoundTrip(req *http.Request) (*http.Response, error) {
	if req.URL.Scheme != "https" && !(t.allowPrivate && req.URL.Scheme == "http") {
		return nil, errors.New("capability: vendor requests must be https")
	}
	if t.host == "" || strings.ToLower(req.URL.Host) != t.host {
		return nil, errors.New("capability: the vendor key is only sent to the vendor's fixed host")
	}
	return t.base.RoundTrip(req)
}
