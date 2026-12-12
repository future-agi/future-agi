package middleware

import (
	"context"
	"errors"
	"net/http"
	"strings"

	"github.com/futureagi/agentcc-gateway/internal/auth"
	"github.com/futureagi/agentcc-gateway/internal/models"
)

// KeyAuth returns middleware that validates API keys from the Authorization
// header before any handler runs. Only explicitly public health/discovery
// routes and the separately authenticated admin namespace bypass API-key auth.
//
// If keyStore is nil, auth is considered disabled and all requests pass through.
func KeyAuth(keyStore *auth.KeyStore, enabled ...bool) func(http.Handler) http.Handler {
	authEnabled := keyStore != nil
	if len(enabled) > 0 {
		authEnabled = enabled[0]
	}

	return func(next http.Handler) http.Handler {
		return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
			if isPublicOrSeparatelyAuthenticatedPath(r.URL.Path) {
				next.ServeHTTP(w, r)
				return
			}

			if IsLicenseAuthorized(r.Context()) {
				next.ServeHTTP(w, r)
				return
			}

			// If auth is disabled, pass through.
			if !authEnabled || keyStore == nil {
				next.ServeHTTP(w, r)
				return
			}

			ok, err := anyKeyAuthenticates(r.Context(), keyStore, extractRequestAPIKeys(r))
			if err != nil {
				if errors.Is(err, auth.ErrAuthStoreUnavailable) {
					models.WriteError(w, &models.APIError{
						Status:     http.StatusServiceUnavailable,
						Type:       models.ErrTypeServer,
						Code:       "auth_store_unavailable",
						Message:    "Unable to verify API key state right now; please retry",
						RetryAfter: "1",
					})
					return
				}
				models.WriteError(w, &models.APIError{
					Status:     http.StatusServiceUnavailable,
					Type:       models.ErrTypeServer,
					Code:       "auth_unavailable",
					Message:    "Authentication service temporarily unavailable; please retry",
					RetryAfter: "1",
				})
				return
			}
			if !ok {
				models.WriteError(w, models.ErrUnauthorized("Invalid or missing API key"))
				return
			}

			next.ServeHTTP(w, r)
		})
	}
}

func isPublicOrSeparatelyAuthenticatedPath(path string) bool {
	switch path {
	case "/healthz", "/readyz", "/livez", "/.well-known/agent.json":
		return true
	default:
		return strings.HasPrefix(path, "/-/")
	}
}

// anyKeyAuthenticates reports whether at least one candidate key is valid.
// Transient revocation/auth store errors are returned so KeyAuth responds with
// 503 + Retry-After instead of 401 invalid_api_key.
func anyKeyAuthenticates(ctx context.Context, keyStore *auth.KeyStore, candidates []string) (bool, error) {
	var storeErr error
	for _, key := range candidates {
		apiKey, err := keyStore.AuthenticateContext(ctx, key)
		if err != nil {
			storeErr = err
			continue
		}
		if apiKey != nil {
			return true, nil
		}
	}
	return false, storeErr
}

// AuthenticateRequestAPIKey returns the first valid candidate in KeyAuth order.
// Use this only for routes whose sole authentication gate is KeyAuth; handlers
// with their own credential precedence must retain that narrower contract.
func AuthenticateRequestAPIKey(keyStore *auth.KeyStore, r *http.Request) (*auth.APIKey, string) {
	for _, raw := range extractRequestAPIKeys(r) {
		if key := keyStore.Authenticate(raw); key != nil {
			return key, raw
		}
	}
	return nil, ""
}

// AuthorizationAPIKey parses the schemes accepted by KeyAuth. The boolean
// reports a recognized scheme, even with an empty key, so callers preserving
// credential precedence cannot silently fall through to a different identity.
func AuthorizationAPIKey(header string) (string, bool) {
	for _, scheme := range []string{"Bearer ", "Token "} {
		if len(header) >= len(scheme) && strings.EqualFold(header[:len(scheme)], scheme) {
			return strings.TrimSpace(header[len(scheme):]), true
		}
	}
	return "", false
}

// extractRequestAPIKeys returns every gateway key the request carries, in
// each form a supported client sends it: an Authorization Bearer or Token
// scheme (matched case-insensitively, like the MCP handler), x-api-key,
// Gemini's x-goog-api-key and ?key=, and the Cartesia SDK's ?api_key=.
// KeyAuth lets a request through when any of them authenticates, because
// handlers prefer different forms (GenAIHandler reads ?key= and
// x-goog-api-key before Authorization). Each handler still authenticates
// with its own extraction, so passing here never grants access by itself.
func extractRequestAPIKeys(r *http.Request) []string {
	var keys []string
	add := func(key string) {
		if key != "" {
			keys = append(keys, key)
		}
	}
	if key, ok := AuthorizationAPIKey(r.Header.Get("Authorization")); ok {
		add(key)
	}
	add(r.Header.Get("x-api-key"))
	add(r.Header.Get("x-goog-api-key"))
	query := r.URL.Query()
	add(query.Get("key"))
	add(query.Get("api_key"))
	return keys
}
