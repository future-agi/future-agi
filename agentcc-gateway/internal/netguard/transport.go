package netguard

import (
	"net"
	"net/http"
	"sync"
	"time"
)

// Transport returns a copy of http.DefaultTransport for requests to a
// destination someone other than the operator chose, such as a URL in an
// organization's guardrail or alerting config. It keeps the default
// transport's use of the operator's HTTP_PROXY, HTTPS_PROXY and NO_PROXY, and
// checks every request and connection as Proxied does: a host that is or
// resolves to an address not Allowed is refused before anything is sent.
// Redirects are new requests on the same transport, so they are checked too.
//
// TLS connections are opened over DialContext: the copy sets no
// DialTLSContext, which would open connections without the check.
func Transport(allowPrivate bool) *http.Transport {
	t := http.DefaultTransport.(*http.Transport).Clone()
	d := net.Dialer{Timeout: 30 * time.Second, KeepAlive: 30 * time.Second}
	t.DialContext, t.Proxy = Proxied(d, allowPrivate, http.ProxyFromEnvironment)
	t.DialTLSContext = nil
	return t
}

// shared holds the transports SharedTransport returns, one per allowPrivate
// value (index 0 for false, 1 for true).
var shared [2]struct {
	once sync.Once
	t    *http.Transport
}

// SharedTransport returns a Transport(allowPrivate) built on first use and
// shared by every caller that passes the same value. Clients that are rebuilt
// whenever an organization's config changes should use it: a dropped client
// then leaves no idle connections behind in a transport of its own. The
// transport keeps no per-caller state, so sharing it is safe. Callers must
// not modify it.
func SharedTransport(allowPrivate bool) *http.Transport {
	i := 0
	if allowPrivate {
		i = 1
	}
	s := &shared[i]
	s.once.Do(func() { s.t = Transport(allowPrivate) })
	return s.t
}
