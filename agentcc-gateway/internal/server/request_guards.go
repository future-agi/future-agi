package server

import (
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net"
	"net/http"
	"strings"

	"github.com/futureagi/agentcc-gateway/internal/middleware"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/providers/common"
)

// MaxCallerMetadataKeys caps the number of distinct caller-supplied metadata
// keys accepted per request across the x-agentcc-metadata header and JSON body
// metadata object. The length of a key or a value is no reason to refuse a call.
const MaxCallerMetadataKeys = 64

// countCallerMetadata adds the keys of one caller metadata object to keys, and
// returns a 400 invalid_metadata error for more than MaxCallerMetadataKeys in all.
func countCallerMetadata(parsed map[string]json.RawMessage, keys map[string]struct{}) *models.APIError {
	for k := range parsed {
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

// hideBodyReadAddresses gives every reader of a request body a fixed message
// for a failed network read. Go's own text names both socket addresses, and
// handlers put a body's read error into their answer.
func hideBodyReadAddresses(next http.Handler) http.Handler {
	return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Body != nil && r.Body != http.NoBody {
			r.Body = addressFreeBody{r.Body}
		}
		next.ServeHTTP(w, r)
	})
}

type addressFreeBody struct{ io.ReadCloser }

func (b addressFreeBody) Read(p []byte) (int, error) {
	n, err := b.ReadCloser.Read(p)
	var opErr *net.OpError
	if errors.As(err, &opErr) {
		err = &bodyReadError{cause: err}
	}
	return n, err
}

// bodyReadError keeps its cause for errors.Is and errors.As, so a timeout is
// still recognized as one, and never prints it.
type bodyReadError struct{ cause error }

func (e *bodyReadError) Error() string {
	if common.ReadTimedOut(e.cause) {
		return "the request body did not arrive in time; send the request again"
	}
	return "the connection failed before the whole request body arrived; send the request again"
}

func (e *bodyReadError) Unwrap() error { return e.cause }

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

// bodyReadRefusal answers a request whose body could not be read: a 503 when
// the in-flight request body byte budget was exceeded, a 408 when it did not
// arrive within the server's read limit, a 500 when its handler had already taken
// it, else a 400 with code and message.
func bodyReadRefusal(err error, code, message string) *models.APIError {
	if errors.Is(err, middleware.ErrInFlightBodyBudgetExceeded) {
		return &models.APIError{
			Status:     http.StatusServiceUnavailable,
			Type:       models.ErrTypeServer,
			Code:       "server_overloaded",
			Message:    "Gateway in-flight request body limit exceeded; please retry after backoff",
			RetryAfter: "1",
		}
	}
	if errors.Is(err, errBodyTaken) {
		return models.ErrInternal("The gateway could not read the request body")
	}
	if common.ReadTimedOut(err) {
		return models.ErrRequestTimeout("The request body did not arrive in time. Check your connection and send the request again.")
	}
	return models.ErrBadRequest(code, message)
}

// enforceCallerMetadataLimits rejects requests whose caller metadata, in the
// x-agentcc-metadata header or the JSON request body's metadata field, has
// more than MaxCallerMetadataKeys keys in all.
func enforceCallerMetadataLimits(maxBodySize int64) func(http.Handler) http.Handler {
	return func(next http.Handler) http.Handler {
		return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
			keys := make(map[string]struct{})

			if apiErr := headerMetadataError(r, keys); apiErr != nil {
				models.WriteError(w, apiErr)
				return
			}

			if r.Method == http.MethodPost && r.Body != nil && shouldInspectMetadataBody(r.URL.Path, r.Header.Get("Content-Type")) {
				limit := bodyReadLimit(maxBodySize)
				raw, err := peekBody(r, limit)
				if err != nil {
					models.WriteError(w, bodyReadRefusal(err, "invalid_request", "failed to read request body"))
					return
				}
				r.Body.Close()

				if int64(len(raw)) <= limit && len(raw) > 0 {
					var parsed map[string]json.RawMessage
					if json.Valid(raw) && json.Unmarshal(models.FieldValue(raw, "metadata"), &parsed) == nil && parsed != nil {
						if apiErr := countCallerMetadata(parsed, keys); apiErr != nil {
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

// headerMetadataError is the refusal of the x-agentcc-metadata header of r, if any.
// It adds the header's keys to keys.
func headerMetadataError(r *http.Request, keys map[string]struct{}) *models.APIError {
	headerMeta := r.Header.Get("x-agentcc-metadata")
	if headerMeta == "" {
		return nil
	}
	var parsed map[string]json.RawMessage
	if err := json.Unmarshal([]byte(headerMeta), &parsed); err != nil || parsed == nil {
		return nil
	}
	return countCallerMetadata(parsed, keys)
}

// bodyReadLimit is the most of a body that is read in front of its handler.
func bodyReadLimit(maxBodySize int64) int64 {
	if maxBodySize <= 0 {
		return 10 << 20
	}
	return maxBodySize
}

func shouldInspectMetadataBody(path, contentType string) bool {
	if contentType != "" && !strings.Contains(strings.ToLower(contentType), "application/json") {
		return false
	}
	return isModelCallPath(path)
}

// isModelCallPath: the calls whose JSON body can be a long prompt.
func isModelCallPath(path string) bool {
	switch path {
	case "/v1/chat/completions", "/v1/completions", "/v1/responses", "/v1/messages", "/v1/embeddings":
		return true
	default:
		return false
	}
}
