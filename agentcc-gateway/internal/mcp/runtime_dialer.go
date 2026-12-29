package mcp

import (
	"net/http"
	"time"
)

// runtimeDialer is the Dialer of a server declared as a connectors-runtime
// server: dials go through the guard as they do for every server, but its HTTP
// client is the one that may reach the runtime for the server's own URL.
type runtimeDialer struct {
	Dialer
	url  string
	make func(timeout time.Duration, endpoint string, sensitive ...string) *http.Client
}

// HTTPClient makes upstreamHTTPClient use the scoped client.
func (r runtimeDialer) HTTPClient(timeout time.Duration, sensitive ...string) *http.Client {
	return r.make(timeout, r.url, sensitive...)
}
