package server

import (
	"net/http"
	"strings"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/httppath"
	"github.com/futureagi/agentcc-gateway/internal/providers/speech"
)

// sessionStreamRoutes are the GET routes that keep their connection open for
// a whole session: the speech vendor WebSocket relays, the MCP endpoint's SSE
// streams (GET {endpoint} and GET {endpoint}/sse) and, with virtual servers
// on, each virtual server's SSE stream (GET {endpoint}/v/{vs_id}).
// middleware.MaxInFlight does not count them, so one tenant's open sessions
// never take the slots of ordinary requests.
//
// /v1/realtime is not listed: its session tracker already caps each org's
// sessions, so it stays under the request gate. POST and DELETE on the MCP
// endpoints are ordinary requests.
type sessionStreamRoutes struct {
	paths    map[string]struct{}
	vsPrefix string // "{endpoint}/v/" when MCP virtual servers are served
}

// newSessionStreamRoutes lists the session stream routes New registers for
// cfg, in the canonical form the router registers them under (the MCP
// endpoint is configurable).
func newSessionStreamRoutes(cfg *config.Config) sessionStreamRoutes {
	s := sessionStreamRoutes{paths: make(map[string]struct{})}
	for _, ep := range speech.Endpoints() {
		s.paths[httppath.Canonical("/"+ep.Vendor+ep.Path)] = struct{}{}
	}
	if cfg.MCP.Enabled {
		endpoint := httppath.Canonical(mcpEndpoint(cfg))
		s.paths[endpoint] = struct{}{}
		s.paths[httppath.Canonical(strings.TrimSuffix(endpoint, "/")+"/sse")] = struct{}{}
		if cfg.MCP.VirtualServersEnabled {
			s.vsPrefix = strings.TrimSuffix(endpoint, "/") + "/v/"
		}
	}
	return s
}

// match reports a GET for one of the routes, on the path the router would
// serve it under: a non-canonical spelling is refused by the router, so it
// stays counted. Any other method on these paths is an ordinary request.
func (s sessionStreamRoutes) match(r *http.Request) bool {
	if r.Method != http.MethodGet {
		return false
	}
	p := r.URL.Path
	if _, ok := s.paths[p]; ok {
		return true
	}
	if s.vsPrefix == "" {
		return false
	}
	vsID, ok := strings.CutPrefix(p, s.vsPrefix)
	return ok && vsID != "" && !strings.Contains(vsID, "/") && httppath.IsCanonical(p)
}
