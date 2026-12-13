package gemini

import (
	"encoding/json"
	"net/http"
	"strings"

	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/privacy"
	"github.com/futureagi/agentcc-gateway/internal/providers/common"
)

// parseStreamError reports the error object a failing Gemini upstream sends
// in place of a chunk mid-stream, after it had answered HTTP 200; nil when
// data is not one. Its message, status and type are mapped as an error
// answer's are (parseGeminiError), but it carries no ProviderStatus, which
// names an HTTP error answer, and there was none. ProviderRejected marks it
// as the provider's own error envelope, as the OpenAI adapter's stream error
// does. UpstreamStatus is the HTTP status the error object names (its code,
// else the HTTP mapping of its RPC status, else 502), as the OpenAI adapter's
// stream error carries one: with neither status set, the server would word
// the failure as a provider that "could not be reached", and this one
// answered. secrets (the provider's own key) are redacted from the message
// too.
func parseStreamError(data string, secrets ...string) *models.APIError {
	if !strings.Contains(data, `"error"`) {
		return nil
	}
	var envelope struct {
		Error json.RawMessage `json:"error"`
	}
	if json.Unmarshal([]byte(data), &envelope) != nil || len(envelope.Error) == 0 || string(envelope.Error) == "null" {
		return nil
	}
	var errResp geminiErrorResponse
	if json.Unmarshal([]byte(data), &errResp) == nil && errResp.Error.Message != "" {
		e := parseGeminiError(http.StatusBadGateway, []byte(data), secrets...)
		e.ProviderStatus = 0
		e.UpstreamStatus = streamErrorStatus(errResp.Error)
		e.ProviderRejected = true
		return e
	}
	// Redact before the cut: a cut inside a URL or token can leave part of a
	// credential that no longer reads as one.
	msg := privacy.RedactCredentials(models.RemoveNamedSecrets(data, secrets...), common.ProviderRedacted)
	if len(msg) > 500 {
		msg = msg[:500] + "..."
	}
	e := models.ErrUpstreamProvider(http.StatusBadGateway, "gemini: stream failed: "+msg)
	e.ProviderRejected = true
	return e
}

// streamErrorStatus is the HTTP status of a Gemini error object: its code
// when that is an HTTP error status, else the HTTP mapping of its RPC status
// (google.rpc.Code), else 502. It agrees with the status routing reads from
// such an error's code (provider_<RPC status>).
func streamErrorStatus(d geminiErrorDetail) int {
	if d.Code >= 400 && d.Code <= 599 {
		return d.Code
	}
	switch d.Status {
	case "INVALID_ARGUMENT", "FAILED_PRECONDITION", "OUT_OF_RANGE":
		return http.StatusBadRequest
	case "UNAUTHENTICATED":
		return http.StatusUnauthorized
	case "PERMISSION_DENIED":
		return http.StatusForbidden
	case "NOT_FOUND":
		return http.StatusNotFound
	case "ABORTED", "ALREADY_EXISTS":
		return http.StatusConflict
	case "RESOURCE_EXHAUSTED":
		return http.StatusTooManyRequests
	case "UNKNOWN", "INTERNAL", "DATA_LOSS":
		return http.StatusInternalServerError
	case "UNIMPLEMENTED":
		return http.StatusNotImplemented
	case "UNAVAILABLE":
		return http.StatusServiceUnavailable
	case "DEADLINE_EXCEEDED":
		return http.StatusGatewayTimeout
	}
	return http.StatusBadGateway
}
