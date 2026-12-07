package external

import (
	"net"
	"net/url"
	"strings"

	"github.com/futureagi/agentcc-gateway/internal/netguard"
)

// vendorQueryKeys names, per provider, the one query parameter its adapter
// adds to its own endpoint when the endpoint has none: ibm.go appends
// version= (the watsonx.ai API version) unless the endpoint already carries
// one. Writing that parameter out still sends the call to the same resource,
// so it is left out of the comparison for that provider only.
var vendorQueryKeys = map[string]string{"ibm_ai": "version"}

// canonicalEndpoint is the request target an endpoint URL names on the wire:
// its scheme and host without case, a trailing dot on the host or the
// scheme's default port, then its path (case kept, without a trailing slash)
// and query as written. A query is part of the target: an adapter that
// appends its own path to the endpoint (crowdstrike) puts that path in the
// query instead. A fragment is not: a client never sends it, so an endpoint
// with one calls the same host and resource as the same URL without it (an
// appended path that lands in the fragment is not sent either). Comparing
// with the fragment would let "#anything" on the provider's own endpoint pass
// for an endpoint of its own and skip the provider's credential rule.
// dropQueryKey, when not empty, names a query parameter left out (see
// vendorQueryKeys). It is false for an endpoint that is not an absolute http
// or https URL, or that carries user info, which is never the provider's own
// endpoint.
func canonicalEndpoint(raw, dropQueryKey string) (string, bool) {
	u, err := url.Parse(strings.TrimSpace(raw))
	if err != nil || u.User != nil || u.Opaque != "" || u.Host == "" {
		return "", false
	}
	scheme := strings.ToLower(u.Scheme)
	if scheme != "http" && scheme != "https" {
		return "", false
	}
	host := strings.TrimSuffix(strings.ToLower(u.Hostname()), ".")
	if host == "" {
		return "", false
	}
	port := u.Port()
	if (scheme == "https" && port == "443") || (scheme == "http" && port == "80") {
		port = ""
	}
	if port != "" || strings.Contains(host, ":") {
		// An IPv6 address keeps its brackets.
		host = net.JoinHostPort(host, port)
		if port == "" {
			host = strings.TrimSuffix(host, ":")
		}
	}
	target := scheme + "://" + host + strings.TrimRight(u.EscapedPath(), "/")
	if query := withoutQueryKey(u.RawQuery, dropQueryKey); query != "" {
		target += "?" + query
	}
	return target, true
}

// refuseFragment returns errInvalidEndpoint for an endpoint that an adapter
// appends its own path or query to (crowdstrike, aporia, ibm_ai, lasso) when
// the endpoint has a fragment: a "#", even with nothing after it. What is
// appended after a fragment becomes part of it, and a fragment is never sent,
// so the request would go to the endpoint's own resource, not the one the
// adapter means to call: a configuration problem, found when the check is
// built (preflight), with nothing sent. An adapter that calls its endpoint as
// written (lakera and the others) sends the same request with or without a
// fragment, so it keeps one (see canonicalEndpoint).
func refuseFragment(endpoint string) error {
	if strings.Contains(endpoint, "#") {
		return errInvalidEndpoint
	}
	return nil
}

// withoutQueryKey returns rawQuery without its key= parameters, the others
// kept as written and in order. An empty key keeps rawQuery as it is.
func withoutQueryKey(rawQuery, key string) string {
	if key == "" || rawQuery == "" {
		return rawQuery
	}
	kept := make([]string, 0, strings.Count(rawQuery, "&")+1)
	for _, pair := range strings.Split(rawQuery, "&") {
		if name, _, _ := strings.Cut(pair, "="); name == key {
			continue
		}
		kept = append(kept, pair)
	}
	return strings.Join(kept, "&")
}

// redactURLError returns err, a request's transport error, with the URL it
// names cut down to scheme, host and path (netguard.RedactURLError, which the
// webhook and evaluation checks share): user info, the query and the fragment
// can carry a credential, and the error reaches the gateway's logs. Any other
// error is returned as it is.
func redactURLError(err error) error {
	return netguard.RedactURLError(err)
}
