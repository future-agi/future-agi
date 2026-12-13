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

const (
	// MaxCallerMetadataKeys caps distinct caller-supplied metadata keys across
	// the x-agentcc-metadata header and JSON body metadata object.
	MaxCallerMetadataKeys = 64

	// MaxCallerMetadataKeyLength caps the length (in characters/bytes) of each
	// caller-supplied metadata key.
	MaxCallerMetadataKeyLength = 64

	// MaxCallerMetadataValueBytes caps the size (in bytes) of each
	// caller-supplied metadata value.
	MaxCallerMetadataValueBytes = 4096
)

func validateCallerMetadataMap(parsed map[string]json.RawMessage, keys map[string]struct{}) *models.APIError {
	for k, rawVal := range parsed {
		if len(k) > MaxCallerMetadataKeyLength {
			return models.ErrBadRequest(
				"invalid_metadata",
				fmt.Sprintf("metadata key exceeds maximum length of %d characters", MaxCallerMetadataKeyLength),
			)
		}
		valLen := len(bytes.TrimSpace(rawVal))
		var strVal string
		if err := json.Unmarshal(rawVal, &strVal); err == nil {
			valLen = len(strVal)
		}
		if valLen > MaxCallerMetadataValueBytes {
			return models.ErrBadRequest(
				"invalid_metadata",
				fmt.Sprintf("metadata value exceeds maximum size of %d bytes", MaxCallerMetadataValueBytes),
			)
		}
		keys[k] = struct{}{}
	}
	if len(keys) > MaxCallerMetadataKeys {
		return models.ErrBadRequest(
			"invalid_metadata",
			fmt.Sprintf("metadata exceeds maximum of %d keys", MaxCallerMetadataKeys),
		)
	}
	return nil
}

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

func shouldInspectMetadataBody(path, contentType string) bool {
	if !strings.HasPrefix(path, "/v1/") {
		return false
	}
	ct := strings.ToLower(contentType)
	return ct == "" || strings.Contains(ct, "application/json")
}

// enforceCallerMetadataLimits rejects requests carrying too many caller
// metadata entries, overly long keys, or oversized values in either the
// x-agentcc-metadata header or the JSON request body's metadata object.
func enforceCallerMetadataLimits(maxBodySize int64) func(http.Handler) http.Handler {
	return func(next http.Handler) http.Handler {
		return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
			keys := make(map[string]struct{})

			if headerMeta := r.Header.Get("x-agentcc-metadata"); headerMeta != "" {
				var parsed map[string]json.RawMessage
				if err := json.Unmarshal([]byte(headerMeta), &parsed); err == nil && parsed != nil {
					if apiErr := validateCallerMetadataMap(parsed, keys); apiErr != nil {
						models.WriteError(w, apiErr)
						return
					}
				}
			}

			if r.Method == http.MethodPost && r.Body != nil && shouldInspectMetadataBody(r.URL.Path, r.Header.Get("Content-Type")) {
				limit := maxBodySize
				if limit <= 0 {
					limit = 10 << 20
				}
				raw, err := io.ReadAll(io.LimitReader(r.Body, limit+1))
				if err != nil {
					models.WriteError(w, models.ErrBadRequest("invalid_request", "failed to read request body"))
					return
				}
				r.Body = io.NopCloser(bytes.NewReader(raw))
				if int64(len(raw)) <= limit {
					var envelope struct {
						Metadata map[string]json.RawMessage `json:"metadata"`
					}
					if err := json.Unmarshal(raw, &envelope); err == nil && envelope.Metadata != nil {
						if apiErr := validateCallerMetadataMap(envelope.Metadata, keys); apiErr != nil {
							models.WriteError(w, apiErr)
							return
						}
					}
				}
			}

			next.ServeHTTP(w, r)
		})
	}
}
