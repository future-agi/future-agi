package common

import (
	"encoding/json"
	"net/http"
	"strconv"
	"strings"

	"github.com/futureagi/agentcc-gateway/internal/models"
)

// StreamBadRequest is the error for an OpenAI-format error object, sent in
// place of a stream chunk, that says the request itself is invalid; nil for any
// other. It is a 400, as the same refusal is before a stream starts, so the
// caller, the retries and the circuit breaker do not take it for a provider
// outage. Before the first chunk, failover moves the request on (FailoverAs502).
// A refused key can have the same type or status, with or without its own code,
// so an error about the API key is left to the caller. message must already be
// redacted.
func StreamBadRequest(message string, rawType, code json.RawMessage, secrets ...string) *models.APIError {
	var status int
	var name, errType string
	_ = json.Unmarshal(rawType, &errType)
	if json.Unmarshal(code, &status) != nil && json.Unmarshal(code, &name) == nil {
		if n, err := strconv.Atoi(name); err == nil {
			status, name = n, ""
		}
	}
	named := status == 0 && errType == models.ErrTypeInvalidRequest
	if status != http.StatusBadRequest && !named {
		return nil
	}
	if name == "invalid_api_key" || strings.Contains(strings.ToLower(message), "api key") {
		return nil
	}
	e := models.ErrBadRequest("provider_400", message)
	if errType != "" {
		e.Type = RedactProviderText(errType, secrets...)
	}
	if name != "" {
		e.Code = RedactProviderText(name, secrets...)
	}
	e.UpstreamStatus, e.FailoverAs502 = http.StatusBadRequest, true
	models.ReserveGatewayCode(e)
	return e
}
