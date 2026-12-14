package middleware

import (
	"net/http"
	"strings"

	"github.com/futureagi/agentcc-gateway/internal/models"
)

// InFlightLimit bounds concurrent active data-plane requests before
// auth/downstream work runs. Saturated requests shed immediately with 503
// server_overloaded and Retry-After: 1 so load spikes never exhaust Redis pools
// or turn valid keys into 401s.
//
// These never take a slot and are never shed:
//   - the health probes;
//   - the /-/ control plane. Without a dedicated admin listener it shares this
//     handler, and key revocation and sync, org config pushes, reload and
//     metrics must keep working during the very overload the gate sheds;
//   - requests exempt reports true for. The server passes its long-lived
//     streams (speech vendor WebSocket relays, the MCP SSE stream): each holds
//     its connection for a whole session, so counting them would let one
//     tenant's open sessions fill the gate and shed every other tenant's
//     requests. exempt may be nil.
func InFlightLimit(limit int, exempt func(*http.Request) bool) func(http.Handler) http.Handler {
	if limit <= 0 {
		return func(next http.Handler) http.Handler { return next }
	}
	sem := make(chan struct{}, limit)
	return func(next http.Handler) http.Handler {
		return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
			if inFlightUncounted(r) || (exempt != nil && exempt(r)) {
				next.ServeHTTP(w, r)
				return
			}
			select {
			case sem <- struct{}{}:
				defer func() { <-sem }()
				next.ServeHTTP(w, r)
			default:
				models.WriteError(w, &models.APIError{
					Status:     http.StatusServiceUnavailable,
					Type:       models.ErrTypeServer,
					Code:       "server_overloaded",
					Message:    "Gateway is temporarily overloaded; retry shortly",
					RetryAfter: "1",
				})
			}
		})
	}
}

// inFlightUncounted reports the health probes and the /-/ control plane, with
// the prefix match KeyAuth uses for the control plane. The router matches
// paths literally and no data-plane route starts with /-/ or with a parameter,
// so a /-/ path never reaches a data-plane handler.
func inFlightUncounted(r *http.Request) bool {
	switch r.URL.Path {
	case "/healthz", "/readyz", "/livez":
		return true
	}
	return strings.HasPrefix(r.URL.Path, "/-/")
}
