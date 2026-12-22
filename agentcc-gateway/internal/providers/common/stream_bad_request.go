package common

import (
	"encoding/json"
	"net/http"

	"github.com/futureagi/agentcc-gateway/internal/models"
)

// StreamBadRequest is the error for an OpenAI-format error object, sent in
// place of a stream chunk, that says the request itself is invalid; nil for any
// other. It is a 400, as the same refusal is before a stream starts, so the
// caller and the routing do not take it for a provider outage. OpenAI gives a
// refused key the same type, so that one is left to the caller. message must
// already be redacted.
func StreamBadRequest(message, errType string, code json.RawMessage, secrets ...string) *models.APIError {
	var status int
	var name string
	if json.Unmarshal(code, &status) != nil {
		_ = json.Unmarshal(code, &name)
	}
	named := status == 0 && errType == models.ErrTypeInvalidRequest && name != "invalid_api_key"
	if status != http.StatusBadRequest && !named {
		return nil
	}
	e := models.ErrBadRequest("provider_400", message)
	if errType != "" {
		e.Type = RedactProviderText(errType, secrets...)
	}
	if name != "" {
		e.Code = RedactProviderText(name, secrets...)
	}
	e.UpstreamStatus, e.ProviderStatus = http.StatusBadRequest, http.StatusBadRequest
	models.ReserveGatewayCode(e)
	return e
}
