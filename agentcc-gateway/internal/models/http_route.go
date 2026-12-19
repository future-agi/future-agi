package models

import "context"

type httpRouteKey struct{}

// HTTPRoute is the inbound request's method and the route pattern the router
// matched it to ("POST", "/v1/chat/completions"). The pattern, not the path,
// so a path parameter never becomes a trace attribute or span name.
type HTTPRoute struct {
	Method string
	Route  string
}

// WithHTTPRoute stores the matched route in ctx.
func WithHTTPRoute(ctx context.Context, method, route string) context.Context {
	return context.WithValue(ctx, httpRouteKey{}, HTTPRoute{Method: method, Route: route})
}

// HTTPRouteFrom returns the route WithHTTPRoute stored, and whether there was
// one. A context that never went through the router has none.
func HTTPRouteFrom(ctx context.Context) (HTTPRoute, bool) {
	if ctx == nil {
		return HTTPRoute{}, false
	}
	r, ok := ctx.Value(httpRouteKey{}).(HTTPRoute)
	return r, ok
}
