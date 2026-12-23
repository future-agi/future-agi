package middleware

import (
	"cmp"
	"net/http"
	"strings"
	"sync"
	"sync/atomic"

	"github.com/futureagi/agentcc-gateway/internal/httppath"
	"github.com/futureagi/agentcc-gateway/internal/models"
)

// MaxInFlight returns middleware that sheds excess concurrent data-plane
// requests with HTTP 503 Service Unavailable and Retry-After: 1 before auth or
// quota Redis work runs. When limit <= 0, shedding is disabled.
//
// These never take a slot and are never shed:
//   - the health probes, so liveness/readiness checks stay green under
//     overload;
//   - the /-/ control plane. Without a dedicated admin listener it shares this
//     handler, and key revocation and sync, org config pushes, reload and
//     metrics must keep working during the very overload the gate sheds;
//   - requests an exempt predicate reports true for. The server passes its
//     long-lived streams (speech vendor WebSocket relays, the MCP SSE
//     streams): each holds its connection for a whole session, so counting
//     them would let one tenant's open sessions fill the gate and shed every
//     other tenant's requests.
func MaxInFlight(limit int, exempt ...func(*http.Request) bool) func(http.Handler) http.Handler {
	if limit <= 0 {
		return func(next http.Handler) http.Handler { return next }
	}
	var current atomic.Int64
	maxAllowed := int64(limit)
	return func(next http.Handler) http.Handler {
		return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
			if inFlightUncounted(r, exempt) {
				next.ServeHTTP(w, r)
				return
			}
			if current.Add(1) > maxAllowed {
				current.Add(-1)
				models.WriteError(w, &models.APIError{
					Status:     http.StatusServiceUnavailable,
					Type:       models.ErrTypeServer,
					Code:       "server_overloaded",
					Message:    "Gateway is temporarily overloaded; please retry after backoff",
					RetryAfter: "1",
				})
				return
			}
			defer current.Add(-1)
			next.ServeHTTP(w, r)
		})
	}
}

func inFlightUncounted(r *http.Request, exempt []func(*http.Request) bool) bool {
	if isHealthProbePath(r.URL.Path) || isControlPlanePath(r.URL.Path) {
		return true
	}
	for _, e := range exempt {
		if e != nil && e(r) {
			return true
		}
	}
	return false
}

// isControlPlanePath reports a path under /-/, decided on its canonical form
// as KeyAuth decides (httppath): "/-/../v1/chat/completions" is the data-plane
// path it names and stays counted. The router serves only canonical paths, and
// its escaped-parameter routes are all under /-/orgs/, so a request this
// passes reaches no data-plane handler directly. The one /-/ route that serves
// data-plane work, /-/delegated/v1/chat/completions, re-enters the whole chain
// as /v1/chat/completions, and that inner pass takes a slot.
func isControlPlanePath(path string) bool {
	return strings.HasPrefix(httppath.Canonical(path), "/-/")
}

func isHealthProbePath(path string) bool {
	switch path {
	case "/healthz", "/readyz", "/livez":
		return true
	default:
		return false
	}
}

// MaxInFlightPerOrg returns middleware that, once maxInFlight data-plane
// requests are in progress, refuses more from an authenticated organization
// (or an API key without one) that already has share of them. One tenant's slow
// or retrying upstream provider then cannot shut the others out, and a tenant
// alone may still use every slot. The MaxInFlight gate in front must admit more
// than maxInFlight, or no slot is left for the others.
//
// An internal key without an organization can carry the platform's calls for
// many customers, so its share is at least half of maxInFlight.
//
// With hardCap, share also holds below maxInFlight, but not for that key, nor
// for requests that name no tenant (auth off, MCP sign-in): those share one
// count, and a cap would hold for all of them together.
//
// It runs after KeyAuth so tenant identity comes only from the authenticated
// key or license token, never from caller-supplied headers. When maxInFlight <= 0, the gateway
// is never full. When share <= 0, per-org shedding is disabled.
func MaxInFlightPerOrg(share, maxInFlight int, hardCap bool, exempt ...func(*http.Request) bool) func(http.Handler) http.Handler {
	if share <= 0 {
		return func(next http.Handler) http.Handler { return next }
	}
	var (
		mu     sync.Mutex
		total  int
		counts = make(map[string]int)
	)
	return func(next http.Handler) http.Handler {
		return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
			if inFlightUncounted(r, exempt) {
				next.ServeHTTP(w, r)
				return
			}
			tenantKey, internal := inFlightTenant(r)
			limit, capped := share, hardCap && tenantKey != ""
			if internal {
				limit, capped = max(share, maxInFlight/2), false
			}
			mu.Lock()
			full := maxInFlight > 0 && total >= maxInFlight
			if counts[tenantKey] >= limit && (full || capped) {
				mu.Unlock()
				writeGateError(w, r, &models.APIError{
					Status:     http.StatusServiceUnavailable,
					Type:       models.ErrTypeServer,
					Code:       "org_overloaded",
					Message:    "Organization has too many concurrent in-flight requests; please retry after backoff",
					RetryAfter: "1",
				})
				return
			}
			total++
			counts[tenantKey]++
			mu.Unlock()
			defer func() {
				mu.Lock()
				total--
				if counts[tenantKey] <= 1 {
					delete(counts, tenantKey)
				} else {
					counts[tenantKey]--
				}
				mu.Unlock()
			}()
			next.ServeHTTP(w, r)
		})
	}
}

// inFlightTenant is the tenant a request counts for, "" when nothing names one,
// and whether that is an internal key without an organization.
func inFlightTenant(r *http.Request) (key string, internal bool) {
	if id, ok := KeyIdentity(r.Context()); ok {
		switch {
		case id.OrgID != "":
			return "org:" + id.OrgID, false
		case id.KeyID != "":
			return "key:" + id.KeyID, id.Internal
		}
	}
	if c := GetLicenseClaims(r.Context()); c != nil {
		return "license:" + cmp.Or(c.CustomerID, c.LicenseID), false
	}
	return "", false
}
