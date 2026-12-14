package main

import (
	"crypto/subtle"
	"net/http"
	"strings"
)

// adminTokenEnv optionally protects the collector admin server (/healthz and
// /metrics) with a static Bearer token. When unset or empty, local/probe access
// remains open for backwards compatibility.
const adminTokenEnv = "FI_COLLECTOR_ADMIN_TOKEN"

func withAdminAuth(next http.Handler, token string) http.Handler {
	expected := strings.TrimSpace(token)
	if expected == "" {
		return next
	}
	expectedBytes := []byte(expected)
	return http.HandlerFunc(func(rw http.ResponseWriter, r *http.Request) {
		auth := r.Header.Get("Authorization")
		if len(auth) < 7 || !strings.EqualFold(auth[:7], "Bearer ") {
			rw.Header().Set("WWW-Authenticate", "Bearer")
			rw.Header().Set("Content-Type", "application/json")
			rw.WriteHeader(http.StatusUnauthorized)
			_, _ = rw.Write([]byte("{\"error\":\"unauthorized\"}\n"))
			return
		}
		provided := strings.TrimSpace(auth[7:])
		if subtle.ConstantTimeCompare([]byte(provided), expectedBytes) != 1 {
			rw.Header().Set("WWW-Authenticate", "Bearer")
			rw.Header().Set("Content-Type", "application/json")
			rw.WriteHeader(http.StatusUnauthorized)
			_, _ = rw.Write([]byte("{\"error\":\"unauthorized\"}\n"))
			return
		}
		next.ServeHTTP(rw, r)
	})
}
