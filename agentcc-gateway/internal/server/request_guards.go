package server

import (
	"bytes"
	"encoding/json"
	"fmt"
	"io"
	"net/http"
	"strings"

	"github.com/futureagi/agentcc-gateway/internal/models"
)

// MaxCallerMetadataKeys caps the number of distinct caller-supplied metadata
// keys accepted per request across the x-agentcc-metadata header and JSON body
// metadata object.
const MaxCallerMetadataKeys = 64

// rejectDisabledCORSPreflight answers browser CORS preflight requests with 403
// before authentication runs when CORS is disabled, rather than returning 401
// missing_api_key.
func rejectDisabledCORSPreflight(next http.Handler) http.Handler {
	return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Method == http.MethodOptions &&
			r.Header.Get("Origin") != "" &&
			r.Header.Get("Access-Control-Request-Method") != "" {
			w.WriteHeader(http.StatusForbidden)
			return
		}
		next.ServeHTTP(w, r)
	})
}

// enforceCallerMetadataLimits rejects requests carrying more than
// MaxCallerMetadataKeys caller metadata entries in either the
// x-agentcc-metadata header or the JSON request body's metadata field.
func enforceCallerMetadataLimits(maxBodySize int64) func(http.Handler) http.Handler {
	return func(next http.Handler) http.Handler {
		return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
			keys := make(map[string]struct{})

			if headerMeta := r.Header.Get("x-agentcc-metadata"); headerMeta != "" {
				var parsed map[string]json.RawMessage
				if err := json.Unmarshal([]byte(headerMeta), &parsed); err == nil && parsed != nil {
					for k := range parsed {
						keys[k] = struct{}{}
					}
					if len(keys) > MaxCallerMetadataKeys {
						models.WriteError(w, models.ErrBadRequest(
							"invalid_metadata",
							fmt.Sprintf("metadata exceeds maximum of %d keys", MaxCallerMetadataKeys),
						))
						return
					}
				}
			}

			if r.Method == http.MethodPost && r.Body != nil && shouldInspectMetadataBody(r.URL.Path, r.Header.Get("Content-Type")) {
				limit := maxBodySize
				if limit <= 0 {
					limit = 10 << 20 // 10 MiB safety bound
				}
				raw, err := io.ReadAll(io.LimitReader(r.Body, limit+1))
				if err != nil {
					models.WriteError(w, models.ErrBadRequest("invalid_request", "failed to read request body"))
					return
				}
				r.Body.Close()
				r.Body = io.NopCloser(bytes.NewReader(raw))

				if int64(len(raw)) <= limit && len(raw) > 0 {
					var envelope struct {
						Metadata json.RawMessage `json:"metadata"`
					}
					if err := json.Unmarshal(raw, &envelope); err == nil && len(envelope.Metadata) > 0 {
						var parsed map[string]json.RawMessage
						if err := json.Unmarshal(envelope.Metadata, &parsed); err == nil && parsed != nil {
							for k := range parsed {
								keys[k] = struct{}{}
							}
							if len(keys) > MaxCallerMetadataKeys {
								models.WriteError(w, models.ErrBadRequest(
									"invalid_metadata",
									fmt.Sprintf("metadata exceeds maximum of %d keys", MaxCallerMetadataKeys),
								))
								return
							}
						}
					}
				}
			}

			next.ServeHTTP(w, r)
		})
	}
}

func shouldInspectMetadataBody(path, contentType string) bool {
	if !strings.HasPrefix(path, "/v1/") {
		return false
	}
	if contentType != "" && !strings.Contains(strings.ToLower(contentType), "application/json") {
		return false
	}
	switch path {
	case "/v1/chat/completions", "/v1/completions", "/v1/responses", "/v1/messages", "/v1/embeddings":
		return true
	default:
		return false
	}
}
