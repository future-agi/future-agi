package gemini

import (
	"encoding/json"
	"net/http"
	"strings"

	"github.com/futureagi/agentcc-gateway/internal/genaifmt"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/translation"
)

// ResponseFromCanonical converts an OpenAI ChatCompletionResponse back to
// the Gemini GenerateContentResponse wire format.
func (t *Translator) ResponseFromCanonical(resp *models.ChatCompletionResponse) ([]byte, error) {
	gr := geminiResponse{}

	// modelVersion: use the model string; strip leading "publishers/google/models/"
	// prefix if present, since Gemini clients expect the bare model ID.
	gr.ModelVersion = strings.TrimPrefix(resp.Model, "publishers/google/models/")

	if len(resp.Choices) > 0 {
		choice := resp.Choices[0]
		msg := choice.Message

		var parts []geminiPart

		// Text content → single text part at the front.
		if len(msg.Content) > 0 {
			var textStr string
			if err := json.Unmarshal(msg.Content, &textStr); err == nil && textStr != "" {
				parts = append(parts, geminiPart{Text: textStr})
			}
		}

		// tool_calls → functionCall parts (after any text).
		finish := mapFinishReasonToGemini(choice.FinishReason)
		for _, tc := range msg.ToolCalls {
			parts = append(parts, functionCallPart(tc.ID, tc.Function.Name, tc.Function.Arguments))
			finish = finishBesideCall(finish, tc.Function.Arguments)
		}

		candidate := geminiCandidate{
			Content: geminiContent{
				Role:  "model",
				Parts: parts,
			},
			FinishReason: finish,
		}
		gr.Candidates = []geminiCandidate{candidate}
	}

	if resp.Usage != nil {
		gr.UsageMetadata = usageMetadata(resp.Usage)
	}

	return json.Marshal(gr)
}

// functionCallPart is a call in Gemini's form. The client gets the call's id, so that it
// can answer several calls in any order.
func functionCallPart(id, name, arguments string) geminiPart {
	args := json.RawMessage(arguments)
	if !json.Valid(args) {
		args = json.RawMessage(`{}`)
	}
	return geminiPart{FunctionCall: &geminiFunctionCall{ID: givenID(id), Name: name, Args: args}}
}

// finishBesideCall is the finishReason of an answer with a call that has these arguments. A
// call that was cut off is not ready to run, also when the provider ends the answer as if it
// were.
func finishBesideCall(finish, arguments string) string {
	var read translation.CallArguments
	if read.Write(arguments); finish == "STOP" && read.CutOff() {
		return "MAX_TOKENS"
	}
	return finish
}

// mapFinishReasonToGemini reverses the OpenAI→Gemini mapping for finish_reason.
//
//	stop          → STOP
//	length        → MAX_TOKENS
//	tool_calls    → STOP  (Gemini has no TOOL_USE; clients check for functionCall parts)
//	content_filter → SAFETY
func mapFinishReasonToGemini(reason string) string {
	switch reason {
	case "stop":
		return "STOP"
	case "length":
		return "MAX_TOKENS"
	case "tool_calls":
		return "STOP"
	case "content_filter":
		return "SAFETY"
	default:
		return "STOP"
	}
}

// ErrorFromCanonical converts a gateway APIError into the Gemini error body.
//
// Gemini error shape: {"error":{"code":<http>,"message":"...","status":"..."}}
func (t *Translator) ErrorFromCanonical(err *models.APIError) (statusCode int, body []byte, contentType string) {
	statusCode = err.Status
	if statusCode == 0 {
		statusCode = http.StatusInternalServerError
	}

	resp := geminiErrorResponse{
		Error: geminiErrorDetail{
			Code:    statusCode,
			Message: models.RedactForCaller(err.Message),
			Status:  mapErrorTypeToGeminiStatus(err.Type),
		},
	}
	if err.Code != "" {
		resp.Error.Details = []map[string]any{genaifmt.ErrorInfo(err.Code)}
	}
	if statusCode == http.StatusServiceUnavailable {
		resp.Error.Status = "UNAVAILABLE"
	}
	body, _ = json.Marshal(resp)
	contentType = "application/json"
	return statusCode, body, contentType
}

// mapErrorTypeToGeminiStatus converts gateway error type strings to Gemini
// status strings (mirroring the reverse of providers/gemini/translate.go's
// mapGeminiErrorType).
func mapErrorTypeToGeminiStatus(errType string) string {
	switch errType {
	case models.ErrTypeInvalidRequest:
		return "INVALID_ARGUMENT"
	case models.ErrTypeAuthentication:
		return "UNAUTHENTICATED"
	case models.ErrTypePermission, models.ErrTypeGuardrail:
		return "PERMISSION_DENIED"
	case models.ErrTypeNotFound:
		return "NOT_FOUND"
	case models.ErrTypeRateLimit, models.ErrTypeInsufficientQuota:
		return "RESOURCE_EXHAUSTED"
	case models.ErrTypeServer:
		return "INTERNAL"
	case models.ErrTypeUpstream:
		return "INTERNAL"
	default:
		return "UNAVAILABLE"
	}
}
