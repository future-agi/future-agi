package accountpool

import (
	"context"
	"fmt"
	"net"
	"net/http"
	"net/url"
	"strings"
	"sync/atomic"
	"syscall"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/netguard"
)

// allowInsecureLoopbackForTest may ONLY be toggled inside *_test.go so unit tests
// using httptest.Server on loopback can exercise OAuth & live model fetch flows
// without weakening production SSRF defenses.
var allowInsecureLoopbackForTest atomic.Bool

// refuseRedirects prevents HTTP clients from following 301/302/307/308 redirects
// during OAuth token exchange, token refresh, or live model discovery.
func refuseRedirects(_ *http.Request, _ []*http.Request) error {
	return http.ErrUseLastResponse
}

// isSafeOAuthURL validates outbound OAuth and provider BaseURL destinations.
// In production:
//   - Scheme MUST be strictly https.
//   - Userinfo credentials in the URL are rejected.
//   - Loopback (127.0.0.0/8, ::1, localhost, *.localhost), RFC1918 (10/8, 172.16/12, 192.168/16),
//     CGNAT (100.64/10), ULA (fc00::/7), link-local/cloud metadata (169.254/16, fe80::/10,
//     metadata.google.internal, etc.), unspecified (0.0.0.0, ::), and multicast/broadcast IPs
//     are ALL refused.
func isSafeOAuthURL(raw string) bool {
	trimmed := strings.TrimSpace(raw)
	if trimmed == "" || strings.ContainsAny(trimmed, " \t\r\n") {
		return false
	}
	u, err := url.Parse(trimmed)
	if err != nil || u.Host == "" || u.User != nil {
		return false
	}
	scheme := strings.ToLower(u.Scheme)
	if scheme != "https" && scheme != "http" {
		return false
	}
	host := strings.ToLower(strings.TrimSuffix(u.Hostname(), "."))
	if host == "" || strings.Contains(host, "%") {
		return false
	}
	if netguard.IsMetadataHost(host) {
		return false
	}

	isLoopbackHost := host == "localhost" || strings.HasSuffix(host, ".localhost")
	if ip := net.ParseIP(host); ip != nil {
		cls := netguard.Classify(ip)
		if cls == netguard.Loopback {
			return allowInsecureLoopbackForTest.Load()
		}
		if cls != netguard.Public {
			return false
		}
		return scheme == "https"
	}

	if isLoopbackHost {
		return allowInsecureLoopbackForTest.Load()
	}
	return scheme == "https"
}

// ssrfSafeDialContext resolves DNS and refuses any connection whose destination IP
// is not strictly public (loopback, RFC1918, CGNAT, ULA, link-local, cloud metadata,
// unspecified, multicast, broadcast, or embedded IPv4-in-IPv6 private/forbidden ranges).
func ssrfSafeDialContext() func(ctx context.Context, network, address string) (net.Conn, error) {
	base := net.Dialer{
		Timeout:   10 * time.Second,
		KeepAlive: 30 * time.Second,
	}
	prodDial := netguard.DialContext(base, false)
	return func(ctx context.Context, network, address string) (net.Conn, error) {
		if !allowInsecureLoopbackForTest.Load() {
			return prodDial(ctx, network, address)
		}
		// Test-only mode: still block metadata hosts and all non-loopback private/forbidden IPs.
		if host, _, err := net.SplitHostPort(address); err == nil && netguard.IsMetadataHost(host) {
			return nil, fmt.Errorf("refused to connect: cloud metadata host is not allowed")
		}
		d := base
		d.Control = func(_, addr string, _ syscall.RawConn) error {
			host, _, err := net.SplitHostPort(addr)
			if err != nil {
				return fmt.Errorf("refused to connect: invalid address")
			}
			if idx := strings.IndexByte(host, '%'); idx >= 0 {
				host = host[:idx]
			}
			ip := net.ParseIP(host)
			if ip == nil {
				return fmt.Errorf("refused to connect: invalid IP")
			}
			cls := netguard.Classify(ip)
			if cls != netguard.Public && cls != netguard.Loopback {
				return &netguard.BlockedError{IP: ip, Class: cls}
			}
			return nil
		}
		return d.DialContext(ctx, network, address)
	}
}

// newSSRFSafeHTTPClient creates an HTTP client hardened against SSRF and redirect attacks.
func newSSRFSafeHTTPClient(timeout time.Duration) *http.Client {
	if timeout <= 0 {
		timeout = 15 * time.Second
	}
	transport := &http.Transport{
		DialContext:           ssrfSafeDialContext(),
		ForceAttemptHTTP2:     true,
		MaxIdleConns:          32,
		IdleConnTimeout:       60 * time.Second,
		TLSHandshakeTimeout:   10 * time.Second,
		ExpectContinueTimeout: 1 * time.Second,
	}
	return &http.Client{
		Timeout:       timeout,
		Transport:     transport,
		CheckRedirect: refuseRedirects,
	}
}

// wrapHTTPClientNoRedirect returns an SSRF-safe client if c is nil, or a shallow copy
// of c with CheckRedirect forced to refuseRedirects so redirects are never followed.
func wrapHTTPClientNoRedirect(c *http.Client, defaultTimeout time.Duration) *http.Client {
	if c == nil {
		return newSSRFSafeHTTPClient(defaultTimeout)
	}
	cp := *c
	cp.CheckRedirect = refuseRedirects
	return &cp
}
