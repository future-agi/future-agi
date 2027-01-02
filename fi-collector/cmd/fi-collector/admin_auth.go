package main

import (
	"crypto/subtle"
	"net/http"
	"strings"
)

// adminTokenEnv sets the Bearer token required by /metrics and detailed
// /healthz responses. When unset or empty, /metrics fails closed with 401
// and /healthz returns only minimal status.
const adminTokenEnv = "FI_COLLECTOR_ADMIN_TOKEN"

func isAdminAuthorized(r *http.Request, token string) bool {
	expected := strings.TrimSpace(token)
	if expected == "" {
		return false
	}
	auth := r.Header.Get("Authorization")
	if len(auth) < 7 || !strings.EqualFold(auth[:7], "Bearer ") {
		return false
	}
	provided := strings.TrimSpace(auth[7:])
	return subtle.ConstantTimeCompare([]byte(provided), []byte(expected)) == 1
}

func withAdminAuth(next http.Handler, token string) http.Handler {
	return http.HandlerFunc(func(rw http.ResponseWriter, r *http.Request) {
		if !isAdminAuthorized(r, token) {
			rw.Header().Set("WWW-Authenticate", "Bearer")
			rw.Header().Set("Content-Type", "application/json")
			rw.WriteHeader(http.StatusUnauthorized)
			_, _ = rw.Write([]byte("{\"error\":\"unauthorized\"}\n"))
			return
		}
		next.ServeHTTP(rw, r)
	})
}
