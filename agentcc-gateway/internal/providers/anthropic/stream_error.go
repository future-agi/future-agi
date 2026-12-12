package anthropic

import (
	"encoding/json"
	"net/http"

	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/privacy"
	"github.com/futureagi/agentcc-gateway/internal/providers/common"
)

// parseStreamError is the error an Anthropic stream's "error" event carries:
// the upstream failed mid-stream, after it had answered HTTP 200. Its message,
// type and code are mapped as an error answer's are (parseAnthropicError), but
// it carries no ProviderStatus, which names an HTTP error answer, and there
// was none. ProviderRejected marks it as the provider's own error envelope,
// as the OpenAI adapter's stream error does. UpstreamStatus is the status
// Anthropic documents for the error's type (502 for a type it does not
// name), as the OpenAI adapter's stream error carries one: with neither
// status set, the server would word the failure as a provider that "could
// not be reached", and this one answered. secrets (the provider's own key)
// are redacted from the message too.
func parseStreamError(data []byte, secrets ...string) *models.APIError {
	var errResp anthropicErrorResponse
	if json.Unmarshal(data, &errResp) == nil && errResp.Error.Message != "" {
		e := parseAnthropicError(http.StatusBadGateway, data, secrets...)
		e.ProviderStatus = 0
		e.UpstreamStatus = streamErrorStatus(errResp.Error.Type)
		e.ProviderRejected = true
		return e
	}
	// Redact before the cut: a cut inside a URL or token can leave part of a
	// credential that no longer reads as one.
	msg := privacy.RedactCredentials(models.RemoveNamedSecrets(string(data), secrets...), common.ProviderRedacted)
	if len(msg) > 500 {
		msg = msg[:500] + "..."
	}
	e := models.ErrUpstreamProvider(http.StatusBadGateway, "anthropic: stream failed: "+msg)
	e.ProviderRejected = true
	return e
}

// streamErrorStatus is the HTTP status Anthropic's errors reference gives an
// error of errType, 502 for a type it does not name. Where routing reads a
// status from such an error's code (provider_<type>) it is this one, so the
// retry, failover and circuit breaker status lists match it as before.
func streamErrorStatus(errType string) int {
	switch errType {
	case "invalid_request_error":
		return http.StatusBadRequest
	case "authentication_error":
		return http.StatusUnauthorized
	case "permission_error":
		return http.StatusForbidden
	case "not_found_error":
		return http.StatusNotFound
	case "request_too_large":
		return http.StatusRequestEntityTooLarge
	case "rate_limit_error":
		return http.StatusTooManyRequests
	case "api_error":
		return http.StatusInternalServerError
	case "overloaded_error":
		return 529
	}
	return http.StatusBadGateway
}
