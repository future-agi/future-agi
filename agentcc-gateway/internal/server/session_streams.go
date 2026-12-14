package server

import "net/http"

// sessionStreamRoutes holds the paths of the GET routes that keep their
// connection open for a whole session: the speech vendor WebSocket relays and
// the MCP SSE stream. middleware.InFlightLimit does not count them, so open
// sessions never take the slots of ordinary requests.
//
// /v1/realtime is not listed: its own tracker caps each org's sessions, so it
// stays under the request gate.
type sessionStreamRoutes map[string]struct{}

func (s sessionStreamRoutes) add(path string) { s[path] = struct{}{} }

// match reports a GET for one of the paths, compared the way the router
// compares a static route. Any other method on these paths (MCP POST) is an
// ordinary request.
func (s sessionStreamRoutes) match(r *http.Request) bool {
	if r.Method != http.MethodGet {
		return false
	}
	_, ok := s[r.URL.Path]
	return ok
}
