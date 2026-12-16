package middleware

import (
	"net/http"
	"strconv"
	"strings"

	"github.com/futureagi/agentcc-gateway/internal/config"
)

var securityHeaders = [...][2]string{
	{"X-Content-Type-Options", "nosniff"},
	{"X-Frame-Options", "DENY"},
	{"Referrer-Policy", "no-referrer"},
	{"Content-Security-Policy", "default-src 'none'; frame-ancestors 'none'"},
}

// SecurityHeaders sets baseline response security headers. When called with
// no config argument, defaults (enabled, HSTS max-age 1y over HTTPS) apply.
func SecurityHeaders(cfgs ...config.SecurityHeadersConfig) func(http.Handler) http.Handler {
	cfg := config.SecurityHeadersConfig{HSTSMaxAge: config.DefaultHSTSMaxAge}
	if len(cfgs) > 0 {
		cfg = cfgs[0]
	}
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

func requestIsHTTPS(r *http.Request) bool {
	if r.TLS != nil {
		return true
	}
	proto, _, _ := strings.Cut(r.Header.Get("X-Forwarded-Proto"), ",")
	return strings.EqualFold(strings.TrimSpace(proto), "https")
}
