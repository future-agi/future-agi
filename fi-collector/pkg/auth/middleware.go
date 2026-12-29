package auth

import (
	"encoding/base64"
	"errors"
	"net/http"
	"strings"
)

// HTTPMiddleware wraps an http.Handler with API key authentication.
// Accepts credentials via X-Api-Key/X-Secret-Key headers or
// Authorization: Basic base64(api_key:secret_key) (Langfuse SDK compat).
func (a *Authenticator) HTTPMiddleware(next http.Handler) http.Handler {
	if a == nil {
		return next
	}
	return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		apiKey, secretKey := extractCredentials(r)
		hasProject := ProjectNameHTTPValues(r.Header).Present()
		if apiKey == "" || secretKey == "" {
			// Recover a lone X-Api-Key for fingerprinting, not authentication.
			if apiKey == "" {
				apiKey = firstNonEmpty(r.Header.Values("X-Api-Key"))
			}
			a.refuseMissing(transportHTTP, apiKey, hasProject)
			http.Error(w, `{"error":"missing credentials: provide X-Api-Key/X-Secret-Key or Authorization: Basic"}`, http.StatusUnauthorized)
			return
		}

		result, err := a.Authenticate(r.Context(), apiKey, secretKey)
		if err != nil {
			if errors.Is(err, ErrKeyExpired) {
				a.refuseKey(transportHTTP, refusedExpiredKey, err, apiKey, hasProject)
				http.Error(w, `{"error":"`+ExpiredKeyMessage+`","code":"`+ExpiredKeyCode+`"}`, http.StatusUnauthorized)
				return
			}
			if errors.Is(err, ErrUnauthenticated) {
				a.refuseKey(transportHTTP, refusedInvalidKey, err, apiKey, hasProject)
				http.Error(w, `{"error":"authentication failed"}`, http.StatusUnauthorized)
				return
			}
			a.log.Error("http auth infrastructure error", "err", err)
			http.Error(w, `{"error":"service temporarily unavailable"}`, http.StatusServiceUnavailable)
			return
		}

		ctx := withRequestCredentials(r.Context(), apiKey, secretKey)
		ctx = WithResolvedContext(ctx, result, CacheKey(apiKey, secretKey))
		next.ServeHTTP(w, r.WithContext(ctx))
	})
}

// extractCredentials reads api_key + secret_key from either:
//   - X-Api-Key / X-Secret-Key headers (native)
//   - Authorization: Basic base64(api_key:secret_key) (Langfuse SDK compat)
func extractCredentials(r *http.Request) (apiKey, secretKey string) {
	apiKey = firstNonEmpty(r.Header.Values("X-Api-Key"))
	secretKey = firstNonEmpty(r.Header.Values("X-Secret-Key"))
	if apiKey != "" && secretKey != "" {
		return
	}

	// Fallback: Basic auth (RFC 7235 — scheme is case-insensitive)
	for _, authHeader := range r.Header.Values("Authorization") {
		if len(authHeader) < 6 || !strings.EqualFold(authHeader[:6], "basic ") {
			continue
		}
		decoded, err := base64.StdEncoding.DecodeString(authHeader[6:])
		if err != nil {
			continue
		}
		parts := strings.SplitN(string(decoded), ":", 2)
		if len(parts) != 2 {
			continue
		}
		return parts[0], parts[1]
	}
	return "", ""
}
