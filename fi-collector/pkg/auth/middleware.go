package auth

import (
	"context"
	"encoding/base64"
	"errors"
	"net/http"
	"strings"
	"sync"
	"time"
)

// httpMaxUnverified matches the gRPC cold-auth admission limit.
const httpMaxUnverified = 16

// A semaphore is kept per authenticator so every HTTP middleware wrapper shares
// one cold-auth budget. The map is keyed by the authenticator pointer, whose
// lifetime is the collector process.
var httpColdAuthSemaphores sync.Map

var errHTTPColdAuthBusy = errors.New("http cold authentication capacity exhausted")

func httpColdAuthSemaphore(a *Authenticator) chan struct{} {
	if sem, ok := httpColdAuthSemaphores.Load(a); ok {
		return sem.(chan struct{})
	}
	sem, _ := httpColdAuthSemaphores.LoadOrStore(a, make(chan struct{}, httpMaxUnverified))
	return sem.(chan struct{})
}

func httpCredentialsKnown(a *Authenticator, apiKey, secretKey string) bool {
	entry, status := a.cache.peek(CacheKey(apiKey, secretKey))
	return status != "miss" && entry != nil && entry.result != nil && !entry.result.Expired(time.Now())
}

// authenticateHTTP holds a cold-auth slot only while credentials are validated.
func (a *Authenticator) authenticateHTTP(ctx context.Context, apiKey, secretKey string) (*ResolveResult, error) {
	if !httpCredentialsKnown(a, apiKey, secretKey) {
		sem := httpColdAuthSemaphore(a)
		select {
		case sem <- struct{}{}:
			defer func() { <-sem }()
		default:
			// A concurrent validator may have populated this key.
			if !httpCredentialsKnown(a, apiKey, secretKey) {
				return nil, errHTTPColdAuthBusy
			}
		}
	}
	return a.Authenticate(ctx, apiKey, secretKey)
}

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

		result, err := a.authenticateHTTP(r.Context(), apiKey, secretKey)
		if errors.Is(err, errHTTPColdAuthBusy) {
			w.Header().Set("Retry-After", "1")
			http.Error(w, `{"error":"authentication capacity temporarily unavailable"}`, http.StatusServiceUnavailable)
			return
		}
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
