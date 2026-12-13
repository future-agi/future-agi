package azure

import (
	"encoding/json"
	"net/http"

	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/privacy"
	"github.com/futureagi/agentcc-gateway/internal/providers/common"
)

// streamErrorEnvelope reports the error object an OpenAI-format upstream
// sends in place of a chunk when it fails mid-stream, after it had answered
// HTTP 200; nil when data is not one. It mirrors the OpenAI adapter's
// streamErrorEnvelope: relayed as a chunk, the error reached the client but
// the stream ended as a success. A real accompanying usage report is kept,
// on the returned evidence chunk and on the error; none is synthesized. An
// "error" that is not an object (a bare string, say) still ends the stream
// (streamErrorValue). secrets (the provider's own key) are redacted from the
// message too.
func streamErrorEnvelope(data []byte, secrets ...string) (*models.APIError, models.StreamChunk) {
	var envelope struct {
		Error *struct {
			Message string          `json:"message"`
			Code    json.RawMessage `json:"code"`
		} `json:"error"`
		Usage *models.Usage `json:"usage"`
		Model string        `json:"model"`
		ID    string        `json:"id"`
	}
	if json.Unmarshal(data, &envelope) != nil {
		return streamErrorValue(data, secrets...), models.StreamChunk{}
	}
	if envelope.Error == nil {
		return nil, models.StreamChunk{}
	}
	status := http.StatusBadGateway
	var code int
	if json.Unmarshal(envelope.Error.Code, &code) == nil && code >= 400 && code <= 599 {
		status = code
	}
	message := privacy.RedactCredentials(models.RemoveNamedSecrets(envelope.Error.Message, secrets...), common.ProviderRedacted)
	if message == "" {
		message = "upstream stream failed"
	}
	chunk := models.StreamChunk{ID: envelope.ID, Model: envelope.Model, Usage: envelope.Usage}
	err := models.ErrUpstreamProvider(status, message)
	err.ProviderRejected = true
	err.BillingEvidence = &models.ProviderBillingEvidence{Generation: models.GenerationFromResponse(&chunk), Usage: envelope.Usage}
	return err, chunk
}

// streamErrorValue is the stream error for data whose top-level "error" is
// set but is not an error object (a bare string, say), so it did not decode
// as one; nil when data has no such "error". A string is kept as the message.
func streamErrorValue(data []byte, secrets ...string) *models.APIError {
	var envelope struct {
		Error json.RawMessage `json:"error"`
	}
	if json.Unmarshal(data, &envelope) != nil || len(envelope.Error) == 0 || string(envelope.Error) == "null" {
		return nil
	}
	var message string
	if json.Unmarshal(envelope.Error, &message) != nil || message == "" {
		message = "upstream stream failed"
	} else {
		message = privacy.RedactCredentials(models.RemoveNamedSecrets(message, secrets...), common.ProviderRedacted)
	}
	err := models.ErrUpstreamProvider(http.StatusBadGateway, message)
	err.ProviderRejected = true
	return err
}
