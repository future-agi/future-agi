package openai

import (
	"encoding/json"
	"net/http"

	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/providers/common"
)

// completionEvent is common.ChatEvent for a text completion, whose chunk keeps no
// extra fields.
func completionEvent(data []byte, secrets ...string) (chunk models.CompletionStreamChunk, failure *models.APIError, err error) {
	err = json.Unmarshal(data, &chunk)
	if err != nil || models.FieldValue(data, "error") != nil {
		failure, _ = streamErrorEnvelope(data, secrets...)
	}
	return chunk, failure, err
}

// An SSE error after HTTP 200 is not an empty successful completion. Both
// OpenRouter's error object and event:error providers carry this envelope.
// Retain a real accompanying usage report, but never synthesize one here.
func streamErrorEnvelope(data []byte, secrets ...string) (*models.APIError, models.StreamChunk) {
	var envelope struct {
		Error *struct {
			Message  string          `json:"message"`
			Type     json.RawMessage `json:"type"`
			Code     json.RawMessage `json:"code"`
			Metadata json.RawMessage `json:"metadata"`
		} `json:"error"`
		Usage    *models.Usage `json:"usage"`
		Provider string        `json:"provider"`
		Model    string        `json:"model"`
		ID       string        `json:"id"`
	}
	if json.Unmarshal(data, &envelope) != nil || envelope.Error == nil {
		return nil, models.StreamChunk{}
	}
	status := http.StatusBadGateway
	var code int
	if json.Unmarshal(envelope.Error.Code, &code) == nil && code >= 400 && code <= 599 {
		status = code
	}
	message := withoutFailedGeneration(common.RedactProviderText(envelope.Error.Message, secrets...))
	if message == "" {
		message = "upstream stream failed"
	}
	chunk := models.StreamChunk{ID: envelope.ID, Model: envelope.Model, Usage: envelope.Usage, UpstreamProvider: envelope.Provider}
	err := common.StreamBadRequest(message, envelope.Error.Type, envelope.Error.Code, secrets...)
	if err == nil {
		err = models.ErrUpstreamProvider(status, message)
	}
	err.ProviderRejected = true
	err.ContentModerated = isModerationMetadata(envelope.Error.Metadata)
	err.BillingEvidence = &models.ProviderBillingEvidence{Generation: models.GenerationFromResponse(&chunk), Usage: envelope.Usage}
	return err, chunk
}

// isModerationMetadata reports whether an error's metadata is OpenRouter's for
// input that its moderation flagged. Its code is a plain 403, as for a
// refused key. Metadata of another shape is not one, and never an error.
func isModerationMetadata(metadata json.RawMessage) bool {
	var flagged struct {
		Reasons      []string `json:"reasons"`
		FlaggedInput string   `json:"flagged_input"`
	}
	_ = json.Unmarshal(metadata, &flagged)
	return len(flagged.Reasons) > 0 || flagged.FlaggedInput != ""
}
