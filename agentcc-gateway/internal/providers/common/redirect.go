package common

import (
	"fmt"
	"net"
	"net/http"
	"strings"

	"github.com/futureagi/agentcc-gateway/internal/netguard"
)

const maxProviderRedirects = 10

// sensitiveRedirectHeaders are stripped whenever an upstream provider redirects
// to a different origin (scheme or host:port).
var sensitiveRedirectHeaders = []string{
	"Authorization",
	"Proxy-Authorization",
	"Cookie",
	"x-api-key",
	"api-key",
	"x-goog-api-key",
	"X-Amz-Security-Token",
	"X-Amz-Date",
	"X-Amz-Content-Sha256",
}

// ProviderCheckRedirect returns an http.Client.CheckRedirect policy for
// upstream LLM providers that:
//  1. Caps redirect chains at 10 hops.
//  2. Refuses non-HTTP(S) schemes, HTTPS-to-HTTP downgrades, and URL userinfo.
//  3. Blocks redirects to cloud metadata hosts, forbidden/link-local IPs, and
//     cross-boundary redirects from public origins into loopback or private IPs
//     (defense-in-depth alongside netguard.DialContext).
//  4. Strips Authorization, x-api-key, api-key, x-goog-api-key, Cookie, AWS
//     SigV4 headers, and any provider-configured custom headers on cross-origin
//     redirects (judged against via[0] so A -> B -> B cannot restore credentials).
func ProviderCheckRedirect(customHeaders map[string]string) func(req *http.Request, via []*http.Request) error {
	extraKeys := make([]string, 0, len(customHeaders))
	for k := range customHeaders {
		if trimmed := strings.TrimSpace(k); trimmed != "" {
			extraKeys = append(extraKeys, trimmed)
		}
	}

	return func(req *http.Request, via []*http.Request) error {
		if len(via) >= maxProviderRedirects {
			return fmt.Errorf("stopped after %d redirects", maxProviderRedirects)
		}
		if req == nil || req.URL == nil || len(via) == 0 || via[0] == nil || via[0].URL == nil {
			return fmt.Errorf("refusing redirect with missing URL")
		}

		origin := via[0].URL
		scheme := strings.ToLower(req.URL.Scheme)
		if scheme != "http" && scheme != "https" {
			return fmt.Errorf("refusing redirect to unsupported scheme %q", req.URL.Scheme)
		}
		if strings.EqualFold(origin.Scheme, "https") && scheme != "https" {
			return fmt.Errorf("refusing redirect from https to %s: would downgrade provider credentials", req.URL.Scheme)
		}
		if req.URL.User != nil {
			return fmt.Errorf("refusing redirect with embedded URL credentials")
		}

		targetHost := strings.TrimSuffix(strings.ToLower(req.URL.Hostname()), ".")
		if targetHost == "" || netguard.IsMetadataHost(targetHost) {
			return fmt.Errorf("refusing redirect to forbidden metadata host")
		}

		// Strip IPv6 zone identifier before parsing IP literal.
		ipHost := targetHost
		if i := strings.IndexByte(ipHost, '%'); i >= 0 {
			ipHost = ipHost[:i]
		}
		if ip := net.ParseIP(ipHost); ip != nil {
			targetClass := netguard.Classify(ip)
			switch targetClass {
			case netguard.Forbidden:
				return fmt.Errorf("refusing redirect to forbidden address class (%s)", targetClass)
			case netguard.Loopback:
				if !originHasClass(origin, netguard.Loopback) {
					return fmt.Errorf("refusing redirect from non-loopback origin to loopback address")
				}
			case netguard.Private:
				if !originHasClass(origin, netguard.Private) && !originHasClass(origin, netguard.Loopback) {
					return fmt.Errorf("refusing redirect from public origin to private network address")
				}
			}
		} else if targetHost == "localhost" && !originIsLocalhost(origin) {
			return fmt.Errorf("refusing redirect to localhost")
		}

		// Strip credentials and configured custom headers whenever the redirect
		// crosses origin boundaries (scheme or host:port), always comparing
		// against via[0] so Go's header copy cannot restore dropped headers on hop 2.
		if !strings.EqualFold(req.URL.Scheme, origin.Scheme) || !strings.EqualFold(req.URL.Host, origin.Host) {
			for _, h := range sensitiveRedirectHeaders {
				req.Header.Del(h)
			}
			for _, k := range extraKeys {
				req.Header.Del(k)
			}
		}
		return nil
	}
}

func originHasClass(u interface{ Hostname() string }, want netguard.Class) bool {
	if u == nil {
		return false
	}
	host := u.Hostname()
	if i := strings.IndexByte(host, '%'); i >= 0 {
		host = host[:i]
	}
	ip := net.ParseIP(host)
	return ip != nil && netguard.Classify(ip) == want
}

func originIsLocalhost(u interface{ Hostname() string }) bool {
	if u == nil {
		return false
	}
	host := strings.TrimSuffix(strings.ToLower(u.Hostname()), ".")
	if host == "localhost" {
		return true
	}
	return originHasClass(u, netguard.Loopback)
}
