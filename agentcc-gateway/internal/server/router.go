package server

import (
	"context"
	"net/http"
	"net/url"
	"sort"
	"strings"

	"github.com/futureagi/agentcc-gateway/internal/httppath"
	"github.com/futureagi/agentcc-gateway/internal/models"
)

// originalRawQueryKey preserves caller input before path parameters overwrite
// query keys. Delegated handlers must distinguish it from router-only params.
type originalRawQueryKey struct{}

// originalEscapedRouteURLKey holds the parsed URL before protecting an opaque
// parameter from path cleaning by middleware.
type originalEscapedRouteURLKey struct{}

// Route represents a registered route (kept for external access).
type Route struct {
	Method  string
	Pattern string
	Handler http.HandlerFunc
}

// routePart is a pre-parsed segment of a URL pattern.
type routePart struct {
	value      string // literal value, or param name if isParam
	isParam    bool
	isWildcard bool // true for trailing {name...}, matching one or more segments
}

// paramRoute is a parametric route with pre-parsed parts.
type paramRoute struct {
	method       string
	parts        []routePart
	handler      http.HandlerFunc
	escapedParam string
}

// paramKey indexes parametric routes by segment count and HTTP method.
type paramKey struct {
	segments int
	method   string
}

// Router is a fast HTTP router using O(1) static lookup and segment-indexed parametric matching.
type Router struct {
	// O(1) lookup for static routes: "METHOD /path" → handler.
	static map[string]http.HandlerFunc

	// Parametric routes indexed by (segment count, method) for fast narrowing.
	paramIndex map[paramKey][]paramRoute

	// Wildcard parametric routes ending in {name...} (matched after exact
	// static and fixed-segment parametric routes).
	wildcardRoutes []paramRoute

	// Routes that opt in to escaped segments are never matched on URL.Path.
	escapedRoutes []paramRoute

	// Track which paths exist (for 405 detection).
	// Key is the normalized path pattern.
	knownPaths map[string]bool

	// Every registration, in order, so callers (and tests) can enumerate the
	// route table instead of keeping a hand list in sync with it.
	routes []Route

	// Inspection registrations and optional dispatch wrapper.
	registrations map[string]RouteInspection
	dispatch      func(http.ResponseWriter, *http.Request, RouteInspection, http.HandlerFunc)

	// adminTarget, when set during route registration, redirects /-/ admin
	// routes to the dedicated admin listener's router.
	adminTarget *Router
}

// NewRouter creates a new router.
func NewRouter() *Router {
	return &Router{
		static:        make(map[string]http.HandlerFunc, 64),
		paramIndex:    make(map[paramKey][]paramRoute, 32),
		knownPaths:    make(map[string]bool, 64),
		registrations: make(map[string]RouteInspection, 64),
	}
}

// Handle registers a route.
func (rt *Router) Handle(method, pattern string, handler http.HandlerFunc) {
	rt.handleInspected(method, pattern, "", handler, RouteInspection{})
}

// HandleInspected registers a route with explicit inspection contract metadata.
func (rt *Router) HandleInspected(method, pattern string, handler http.HandlerFunc, contract models.InspectionContract) {
	rt.handleInspected(method, pattern, "", handler, RouteInspection{Contract: contract})
}

// InspectionInventory returns a stable, registration-derived coverage inventory.
func (rt *Router) InspectionInventory() []RouteInspection {
	out := make([]RouteInspection, 0, len(rt.registrations))
	for _, registration := range rt.registrations {
		registration.Variants = append([]models.InspectionContract(nil), registration.Variants...)
		out = append(out, registration)
	}
	sort.Slice(out, func(i, j int) bool {
		if out[i].Pattern != out[j].Pattern {
			return out[i].Pattern < out[j].Pattern
		}
		return out[i].Method < out[j].Method
	})
	return out
}

// handleEscapedParam lets one parameter contain escaped slashes or dot
// segments without relaxing canonical-path checks for other routes. Use only
// for routes whose handlers authenticate and validate the decoded value.
func (rt *Router) handleEscapedParam(method, pattern, param string, handler http.HandlerFunc) {
	rt.handleInspected(method, pattern, param, handler, RouteInspection{})
}

func (rt *Router) handleInspected(method, pattern, escapedParam string, handler http.HandlerFunc, registration RouteInspection) {
	method = strings.ToUpper(method)
	pattern = httppath.Canonical(pattern)
	if rt.adminTarget != nil && strings.HasPrefix(pattern, "/-/") {
		rt.adminTarget.handleInspected(method, pattern, escapedParam, handler, registration)
		return
	}
	registration.Method, registration.Pattern = method, pattern
	if registration.Contract.Operation == "" {
		registration.Contract.Operation = method + " " + pattern
	}
	if registration.Auth == "" {
		registration.Auth = defaultInspectionAuth(pattern)
	}
	if registration.Contract.Input == models.InspectionUnknown && registration.Contract.Output == models.InspectionUnknown && registration.Contract.Reason == "" {
		registration.Contract.Reason = "no complete inspection contract registered"
	}
	if rt.registrations == nil {
		rt.registrations = make(map[string]RouteInspection, 64)
	}
	rt.registrations[method+" "+pattern] = registration
	original := handler
	wrapped := func(w http.ResponseWriter, r *http.Request) {
		// Trace spans name the matched route (http.route), never the raw path.
		r = r.WithContext(models.WithHTTPRoute(r.Context(), method, pattern))
		if rt.dispatch == nil {
			original(w, r)
			return
		}
		rt.dispatch(w, r, registration, original)
	}
	rt.handle(method, pattern, escapedParam, wrapped)
}

func (rt *Router) handle(method, pattern, escapedParam string, handler http.HandlerFunc) {
	// ServeHTTP serves only canonical paths, so a non-canonical pattern (an
	// operator-configured "/mcp/", say) would register a dead route.
	pattern = httppath.Canonical(pattern)
	rt.knownPaths[pattern] = true
	rt.routes = append(rt.routes, Route{Method: method, Pattern: pattern, Handler: handler})

	// Check if the pattern contains any parameters.
	if !strings.Contains(pattern, "{") {
		// Static route — O(1) lookup.
		key := method + " " + pattern
		rt.static[key] = handler
		return
	}

	// Parametric route — pre-parse and index by segment count (or wildcard slice).
	trimmed := strings.Trim(pattern, "/")
	rawParts := strings.Split(trimmed, "/")
	parts := make([]routePart, len(rawParts))
	hasWildcard := false
	for i, p := range rawParts {
		if i == len(rawParts)-1 && len(p) > 4 && p[0] == '{' && strings.HasSuffix(p, "...}") {
			parts[i] = routePart{value: p[1 : len(p)-4], isParam: true, isWildcard: true}
			hasWildcard = true
		} else if len(p) > 1 && p[0] == '{' && p[len(p)-1] == '}' {
			parts[i] = routePart{value: p[1 : len(p)-1], isParam: true}
		} else {
			parts[i] = routePart{value: p}
		}
	}

	route := paramRoute{method: method, parts: parts, handler: handler, escapedParam: escapedParam}
	if escapedParam != "" {
		rt.escapedRoutes = append(rt.escapedRoutes, route)
		return
	}
	if hasWildcard {
		rt.wildcardRoutes = append(rt.wildcardRoutes, route)
		return
	}
	pk := paramKey{segments: len(parts), method: method}
	rt.paramIndex[pk] = append(rt.paramIndex[pk], route)
}

// Routes returns every registered route in registration order. The slice is a
// copy; changing it does not change the router.
func (rt *Router) Routes() []Route {
	out := make([]Route, len(rt.routes))
	copy(out, rt.routes)
	return out
}

// ServeHTTP dispatches the request to the matching route.
//
// Ordinary routes reject noncanonical paths ("//v1/x", "/v1/x/", "/./v1/x",
// "/a/../v1/x") so their paths agree with middleware. Opt-in routes match a
// canonical escaped path and decode data only inside their registered params.
func (rt *Router) ServeHTTP(w http.ResponseWriter, r *http.Request) {
	path := r.URL.Path
	method := r.Method

	matchURL := r.URL
	if original, ok := r.Context().Value(originalEscapedRouteURLKey{}).(*url.URL); ok {
		matchURL = original
	}
	if route, params, known := rt.matchEscapedRoute(matchURL, method); known {
		if route == nil {
			writeMethodNotAllowed(w)
		} else {
			if matchURL != r.URL {
				original := *matchURL
				original.RawQuery = r.URL.RawQuery
				r.URL = &original
			}
			if hasUnsafePathParam(params) {
				models.WriteError(w, models.ErrBadRequest("invalid_path_param", "Path parameter contains disallowed characters"))
				return
			}
			dispatchParamRoute(route, w, r, params)
		}
		return
	}

	if !httppath.IsCanonical(path) {
		models.WriteError(w, models.ErrNotFound("non_canonical_path",
			"Unknown endpoint: "+path+" is not a canonical path; use "+httppath.Canonical(path)))
		return
	}

	// Phase 1: Try static O(1) lookup.
	if handler, ok := rt.static[method+" "+path]; ok {
		handler(w, r)
		return
	}

	// Phase 2: Try parametric routes indexed by segment count + method.
	trimmed := strings.Trim(path, "/")
	pathParts := strings.Split(trimmed, "/")
	segCount := len(pathParts)

	pk := paramKey{segments: segCount, method: method}
	if candidates, ok := rt.paramIndex[pk]; ok {
		for i := range candidates {
			route := &candidates[i]
			params, ok := matchParts(route.parts, pathParts)
			if !ok {
				continue
			}

			if hasUnsafePathParam(params) {
				models.WriteError(w, models.ErrBadRequest("invalid_path_param", "Path parameter contains disallowed characters"))
				return
			}
			dispatchParamRoute(route, w, r, params)
			return
		}
	}

	// Phase 2b: Try trailing wildcard parametric routes ({param...}) after
	// static and exact-segment routes so sibling routes take precedence.
	for i := range rt.wildcardRoutes {
		route := &rt.wildcardRoutes[i]
		if route.method != method {
			continue
		}
		params, ok := matchWildcardParts(route.parts, pathParts)
		if !ok {
			continue
		}
		if hasUnsafePathParam(params) {
			models.WriteError(w, models.ErrBadRequest("invalid_path_param", "Path parameter contains disallowed characters"))
			return
		}
		dispatchParamRoute(route, w, r, params)
		return
	}

	// Phase 3: Check for method-not-allowed (path matches but different method).
	if rt.isMethodNotAllowed(path, method, pathParts, segCount) {
		writeMethodNotAllowed(w)
		return
	}

	models.WriteError(w, models.ErrNotFound("not_found", rt.unknownEndpointMessage(method, path)))
}

func writeMethodNotAllowed(w http.ResponseWriter) {
	models.WriteError(w, &models.APIError{
		Status:  http.StatusMethodNotAllowed,
		Type:    models.ErrTypeInvalidRequest,
		Code:    "method_not_allowed",
		Message: "Method not allowed for this endpoint",
	})
}

// hasUnsafePathParam rejects decoded path parameters containing query/fragment
// delimiters ('?', '#'), backslashes, or ASCII control characters so a crafted
// encoded parameter (e.g. /v1/threads/runs%3F) can never alter the upstream URL
// path or query string.
func hasUnsafePathParam(params map[string]string) bool {
	for _, v := range params {
		for i := 0; i < len(v); i++ {
			b := v[i]
			if b == '?' || b == '#' || b == '\\' || b < 0x20 || b == 0x7f {
				return true
			}
		}
	}
	return false
}

func dispatchParamRoute(route *paramRoute, w http.ResponseWriter, r *http.Request, params map[string]string) {
	if len(params) > 0 {
		// Preserve caller query input for handlers that distinguish it from params.
		r = r.WithContext(context.WithValue(r.Context(), originalRawQueryKey{}, r.URL.RawQuery))
		setPathParams(r, params)
	}
	route.handler(w, r)
}

// matchEscapedRoute recognizes only the opted-in org admin routes. In
// particular, escaped separators or dots in the org segment never turn into
// structure, and encoded literals never match. Only the run ID can decode to
// a noncanonical segment, and the admin handler validates it as data.
func (rt *Router) matchEscapedRoute(u *url.URL, method string) (*paramRoute, map[string]string, bool) {
	if len(rt.escapedRoutes) == 0 || !strings.HasPrefix(u.Path, "/-/orgs/") {
		return nil, nil, false
	}
	escaped := u.EscapedPath()
	if !httppath.IsCanonical(escaped) {
		return nil, nil, false
	}
	parts := strings.Split(escaped[1:], "/")
	known := false
	for i := range rt.escapedRoutes {
		route := &rt.escapedRoutes[i]
		if len(parts) != len(route.parts) {
			continue
		}
		params, ok := matchParts(route.parts, parts)
		if !ok {
			continue
		}
		for name, value := range params {
			decoded, err := url.PathUnescape(value)
			if err != nil || (name != route.escapedParam &&
				(strings.Contains(decoded, "/") || decoded == "." || decoded == "..")) {
				ok = false
				break
			}
			params[name] = decoded
		}
		if ok {
			if route.method == method {
				return route, params, true
			}
			known = true
		}
	}
	return nil, nil, known
}

// preserveEscapedRoutePath keeps a matched opaque parameter in one segment
// for the path-based middleware too. Otherwise a run ID containing escaped
// dot segments could make those gates mistake the route for e.g. a /v1 path.
// Only a known, structurally matched admin route gets this projection; this
// cannot redirect an unrecognized request into any handler.
func (rt *Router) preserveEscapedRoutePath(next http.Handler) http.Handler {
	return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.URL.RawPath != "" {
			if _, _, known := rt.matchEscapedRoute(r.URL, ""); known {
				original := r.URL
				projected := *original
				projected.Path, projected.RawPath = original.EscapedPath(), ""
				r = r.WithContext(context.WithValue(r.Context(), originalEscapedRouteURLKey{}, original))
				r.URL = &projected
			}
		}
		next.ServeHTTP(w, r)
	})
}

// ServesPath reports whether a registered route matches path under any
// method. It matches the way ServeHTTP does, so ServeHTTP answers a path it
// rejects with 404 and runs no handler.
func (rt *Router) ServesPath(path string) bool {
	if _, _, ok := rt.matchEscapedRoute(&url.URL{Path: path}, ""); ok {
		return true
	}
	if rt.knownPaths[path] {
		return true
	}
	pathParts := strings.Split(strings.Trim(path, "/"), "/")
	for pk, candidates := range rt.paramIndex {
		if pk.segments != len(pathParts) {
			continue
		}
		for i := range candidates {
			if _, ok := matchParts(candidates[i].parts, pathParts); ok {
				return true
			}
		}
	}
	for i := range rt.wildcardRoutes {
		if _, ok := matchWildcardParts(rt.wildcardRoutes[i].parts, pathParts); ok {
			return true
		}
	}
	return false
}

// requireKeyForServedPaths applies keyAuth to every /v1/ request and to every
// request whose path a route serves. A request for any other path reaches the
// router's 404 without a key check: no handler runs for it, and an unknown
// path keeps answering 404 rather than 401.
func requireKeyForServedPaths(rt *Router, keyAuth func(http.Handler) http.Handler, next http.Handler) http.Handler {
	authenticated := keyAuth(next)
	return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if !strings.HasPrefix(r.URL.Path, "/v1/") && !rt.ServesPath(r.URL.Path) {
			if _, _, ok := rt.matchEscapedRoute(r.URL, ""); !ok {
				next.ServeHTTP(w, r)
				return
			}
		}
		authenticated.ServeHTTP(w, r)
	})
}

// isMethodNotAllowed checks if the path exists for a different method.
func (rt *Router) isMethodNotAllowed(path, method string, pathParts []string, segCount int) bool {
	// Check static routes for other methods.
	methods := [...]string{"GET", "POST", "PUT", "DELETE", "PATCH"}
	for _, m := range methods {
		if m == method {
			continue
		}
		if _, ok := rt.static[m+" "+path]; ok {
			return true
		}
	}

	// Check parametric routes for other methods.
	for _, m := range methods {
		if m == method {
			continue
		}
		pk := paramKey{segments: segCount, method: m}
		if candidates, ok := rt.paramIndex[pk]; ok {
			for i := range candidates {
				if _, ok := matchParts(candidates[i].parts, pathParts); ok {
					return true
				}
			}
		}
	}

	// Check wildcard parametric routes for other methods.
	for i := range rt.wildcardRoutes {
		if rt.wildcardRoutes[i].method == method {
			continue
		}
		if _, ok := matchWildcardParts(rt.wildcardRoutes[i].parts, pathParts); ok {
			return true
		}
	}

	return false
}

// matchWildcardParts matches route parts ending in a trailing wildcard param
// ({name...}) against one or more path segments.
func matchWildcardParts(parts []routePart, pathParts []string) (map[string]string, bool) {
	if len(pathParts) < len(parts) {
		return nil, false
	}
	var params map[string]string
	for i, part := range parts {
		if part.isWildcard {
			if params == nil {
				params = make(map[string]string, 2)
			}
			params[part.value] = strings.Join(pathParts[i:], "/")
			return params, true
		}
		if part.isParam {
			if params == nil {
				params = make(map[string]string, 2)
			}
			params[part.value] = pathParts[i]
			continue
		}
		if part.value != pathParts[i] {
			return nil, false
		}
	}
	return params, len(pathParts) == len(parts)
}

// matchParts matches pre-parsed route parts against path segments.
// Returns extracted params on match, nil on mismatch.
func matchParts(parts []routePart, pathParts []string) (map[string]string, bool) {
	// Length already guaranteed by segment-count indexing.
	var params map[string]string

	for i, part := range parts {
		if part.isParam {
			if params == nil {
				params = make(map[string]string, 2) // most routes have 1-2 params
			}
			params[part.value] = pathParts[i]
			continue
		}
		if part.value != pathParts[i] {
			return nil, false
		}
	}

	return params, true
}

// setPathParams efficiently encodes path params into the request's query string.
// Fast path: if no existing query string, build it directly without parsing.
func setPathParams(r *http.Request, params map[string]string) {
	if r.URL.RawQuery == "" {
		// Fast path: no existing query params — build directly.
		var b strings.Builder
		first := true
		for k, v := range params {
			if !first {
				b.WriteByte('&')
			}
			b.WriteString(url.QueryEscape(k))
			b.WriteByte('=')
			b.WriteString(url.QueryEscape(v))
			first = false
		}
		r.URL.RawQuery = b.String()
	} else {
		// Slow path: merge with existing query params.
		q := r.URL.Query()
		for k, v := range params {
			q.Set(k, v)
		}
		r.URL.RawQuery = q.Encode()
	}
}
