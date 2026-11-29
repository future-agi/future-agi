package middleware

import (
	"net/http"
	"strconv"
	"strings"

	"github.com/futureagi/agentcc-gateway/internal/config"
)

// securityHeaders are sent on every response. The gateway serves JSON, event
// streams and media, never a page, so none of them changes what a client
// receives: content types are not sniffed, responses are not shown in a
// frame, no referrer is sent from them and a response opened as a document
// may load nothing.
var securityHeaders = [...][2]string{
	{"X-Content-Type-Options", "nosniff"},
	{"X-Frame-Options", "DENY"},
	{"Referrer-Policy", "no-referrer"},
	{"Content-Security-Policy", "default-src 'none'; frame-ancestors 'none'"},
}

// SecurityHeaders sets the baseline response headers before the request
// reaches the rest of the chain, so error responses written by later
// middleware (key checks, unknown routes, timeouts, recovered panics) carry
// them too. A handler that sets one of them keeps its own value.
//
// Strict-Transport-Security is sent only on a request that reached the
// gateway over HTTPS: on its own TLS listener, or through a proxy that says
// so in X-Forwarded-Proto.
func SecurityHeaders(cfg config.SecurityHeadersConfig) func(http.Handler) http.Handler {
	if !cfg.On() {
		return func(next http.Handler) http.Handler { return next }
	}
	hsts := hstsValue(cfg)
	return func(next http.Handler) http.Handler {
		return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
			h := w.Header()
			for _, kv := range securityHeaders {
				h.Set(kv[0], kv[1])
			}
			if hsts != "" && requestIsHTTPS(r) {
				h.Set("Strict-Transport-Security", hsts)
			}
			next.ServeHTTP(w, r)
		})
	}
}

// hstsValue renders Strict-Transport-Security, or "" when it is off. A
// max-age under a second is off rather than max-age=0, which would tell a
// browser to forget the policy.
func hstsValue(cfg config.SecurityHeadersConfig) string {
	seconds := int64(cfg.HSTSMaxAge.Seconds())
	if seconds <= 0 {
		return ""
	}
	v := "max-age=" + strconv.FormatInt(seconds, 10)
	if cfg.HSTSIncludeSubdomains {
		v += "; includeSubDomains"
	}
	if cfg.HSTSPreload {
		v += "; preload"
	}
	return v
}

// requestIsHTTPS reports whether the request arrived over TLS, directly or
// at the proxy in front: the first X-Forwarded-Proto value is the scheme the
// client used.
func requestIsHTTPS(r *http.Request) bool {
	if r.TLS != nil {
		return true
	}
	proto, _, _ := strings.Cut(r.Header.Get("X-Forwarded-Proto"), ",")
	return strings.EqualFold(strings.TrimSpace(proto), "https")
}
