package egress

import (
	"fmt"
	"net"
	"net/http"
	"net/url"
	"strconv"
	"strings"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/netguard"
)

// parseRuntimeAddr checks mcp.egress.connectors_runtime: one host:port with a
// port, never a CIDR and never a cloud-metadata address. Config load checks it
// too; the dialer does not trust the caller.
func parseRuntimeAddr(raw string) (string, error) {
	fail := func(why string) (string, error) {
		return "", fmt.Errorf("mcp.egress.connectors_runtime %q: %s", raw, why)
	}
	host, port, err := net.SplitHostPort(strings.TrimSpace(raw))
	if err != nil || host == "" || strings.ContainsAny(host, "/@, ") {
		return fail("must be host:port")
	}
	if n, err := strconv.Atoi(port); err != nil || n < 1 || n > 65535 {
		return fail("has an invalid port")
	}
	e, err := parseAllowEntry(net.JoinHostPort(host, port))
	if err != nil {
		return fail(err.Error())
	}
	if e.ip != nil && netguard.Classify(e.ip) == netguard.Forbidden {
		return fail("is a cloud-metadata or otherwise forbidden address")
	}
	if metadataHost[e.host] {
		return fail("is a cloud-metadata host name")
	}
	return net.JoinHostPort(normalizeHost(host), port), nil
}

var metadataHost = map[string]bool{
	"metadata.google.internal": true, "metadata": true, "instance-data": true,
	"metadata.azure.internal": true, "metadata.tencentyun.com": true,
}

// RuntimeGuard lets the clients it makes dial the connectors runtime for one
// endpoint each. It is a separate type so the Dialer's operator list stays the
// only way a Dialer is opened: nothing here changes d, and d's own clients
// never get the allowance.
type RuntimeGuard struct {
	d    *Dialer
	addr string
}

// NewRuntimeGuard checks addr (mcp.egress.connectors_runtime: host:port, no
// metadata) and returns the guard over d. d is the one the wiring installed.
func NewRuntimeGuard(d *Dialer, addr string) (*RuntimeGuard, error) {
	if d == nil {
		return nil, fmt.Errorf("mcp.egress.connectors_runtime needs the egress guard")
	}
	norm, err := parseRuntimeAddr(addr)
	if err != nil {
		return nil, err
	}
	return &RuntimeGuard{d: d, addr: norm}, nil
}

// Addr is the normalized runtime host:port.
func (g *RuntimeGuard) Addr() string { return g.addr }

// Client returns an HTTP client that may dial the connectors runtime for
// endpoint and for nothing else: the one URL <runtime>/<app>/mcp it was built
// for, over plain http. Every request it makes, a redirect hop included, must
// be a request to exactly that URL when it names the runtime; any other path,
// query or scheme there is refused before a connection is made. Requests to
// other hosts go through the ordinary guard, so a redirect off the runtime
// gets no allowance. An endpoint that is not on the runtime gets the ordinary
// client, which refuses private egress. sensitive and timeout are
// Dialer.HTTPClient's.
func (g *RuntimeGuard) Client(timeout time.Duration, endpoint string, sensitive ...string) *http.Client {
	u, err := url.Parse(endpoint)
	if g == nil {
		return nil
	}
	d := g.d
	if err != nil || u.Scheme != "http" || u.User != nil || u.RawQuery != "" || u.ForceQuery || u.Fragment != "" ||
		u.RawPath != "" || runtimeHostPort(u) != g.addr {
		return d.HTTPClient(timeout, sensitive...)
	}
	scoped := &Dialer{allow: append(append(allowList{}, d.allow...), runtimeEntry(g.addr)), timeout: d.timeout, tls: d.tls}
	c := scoped.HTTPClient(timeout, sensitive...)
	c.Transport.(*http.Transport).Proxy = onlyEndpoint(g.addr, u.Path)
	return c
}

func runtimeEntry(addr string) allowEntry {
	// Always matched by the name dialled, never by the address it resolves
	// to: a second host name for the same IP is not the runtime.
	host, port, _ := net.SplitHostPort(addr)
	return allowEntry{host: host, port: port}
}

// runtimeHostPort is the host:port a request to u dials, as the dialer reads
// it: the port as a number, so "0<port>" is the runtime's port too.
func runtimeHostPort(u *url.URL) string {
	port := u.Port()
	if port == "" {
		port = "80"
		if u.Scheme == "https" {
			port = "443"
		}
	}
	if n, err := strconv.ParseUint(port, 10, 64); err == nil {
		port = strconv.FormatUint(n, 10)
	}
	return net.JoinHostPort(normalizeHost(u.Hostname()), port)
}

// onlyEndpoint is installed as the transport's Proxy func, which the transport
// calls for every request it is about to send, a redirect hop included, before
// it connects; an error from it fails the request. It never names a proxy
// (the guard uses none: a proxy would be the address checked). A request to
// the runtime that is not the one endpoint is refused here, so no connection
// is made. "To the runtime" is decided on the host and the port as dialled
// (runtimeHostPort), so a zero-padded port is the runtime as well.
func onlyEndpoint(addr, path string) func(*http.Request) (*url.URL, error) {
	return func(req *http.Request) (*url.URL, error) {
		if runtimeHostPort(req.URL) == addr &&
			(req.URL.Scheme != "http" || req.URL.User != nil || req.URL.RawQuery != "" || req.URL.ForceQuery ||
				req.URL.RawPath != "" || req.URL.Path != path) {
			return nil, &RefusedError{Class: netguard.Private, Reason: ReasonNotAllowed}
		}
		return nil, nil
	}
}
