// Package responses implements the InboundTranslator for the "responses"
// api_format — translating OpenAI Responses API (/v1/responses) wire format
// into the gateway's canonical OpenAI ChatCompletionRequest shape, and back,
// so non-native providers (Vertex AI / Gemini, Anthropic, Bedrock, etc.) can
// serve /v1/responses without 501 errors.
//
// File layout:
//
//	translator.go     — Translator struct, Name(), ErrorFromCanonical, init()
//	types.go          — local Responses API request/response/SSE struct types
//	to_canonical.go   — RequestToCanonical (Responses → ChatCompletionRequest)
//	from_canonical.go — ResponseFromCanonical (ChatCompletionResponse → Responses)
//	stream.go         — StreamEventsFromCanonical (Responses SSE state machine)
package responses

import (
	"encoding/json"
	"net/http"

	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/translation"
)

// Translator implements translation.InboundTranslator for the OpenAI Responses
// API format.
type Translator struct{}

// New returns a new *Translator.
func New() *Translator { return &Translator{} }

// Name returns the api_format identifier for this translator.
func (t *Translator) Name() string { return "responses" }

// Compile-time assertion that *Translator satisfies translation.InboundTranslator.
var _ translation.InboundTranslator = (*Translator)(nil)

// init registers this translator so translation.InboundFor("responses") works
// whenever this package is imported.
func init() { translation.Register(New()) }

// ErrorFromCanonical formats a gateway APIError into the standard OpenAI
// Responses JSON error envelope.
func (t *Translator) ErrorFromCanonical(apiErr *models.APIError) (int, []byte, string) {
	if apiErr == nil {
		apiErr = models.ErrInternal("unknown error")
	}
	status := apiErr.Status
	if status == 0 {
		status = http.StatusInternalServerError
	}
	errType := models.RedactForCaller(apiErr.Type)
	if errType == "" {
		errType = models.ErrTypeServer
	}
	body, _ := json.Marshal(models.ErrorResponse{
		Error: models.ErrorDetail{
			Message:  models.RedactForCaller(apiErr.Message),
			Type:     errType,
			Param:    apiErr.Param,
			Code:     models.RedactForCaller(apiErr.Code),
			Metadata: models.RedactErrorMetadata(apiErr.Metadata),
		},
	})
	return status, body, "application/json"
}
