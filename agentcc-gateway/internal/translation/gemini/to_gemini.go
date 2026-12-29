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
		for i, tc := range msg.ToolCalls {
			parts, finish = addCall(parts, finish, i == len(msg.ToolCalls)-1, tc.ID, tc.Function.Name, tc.Function.Arguments)
		}
		if len(parts) == 0 && len(msg.ToolCalls) > 0 {
			parts = nothingLeft(finish)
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

// addCall adds a call to parts in Gemini's form, with its id, so that the client can answer
// several calls in any order. A call without arguments has empty ones. One whose arguments
// are no JSON is left out: Google's own SDK runs every call that it gets, whatever the
// finishReason says, and empty arguments would be ones that the model did not write. The
// finishReason says then that the answer was cut, or that the call cannot be read. The last
// call of an answer that ended at its limit is left out too when nothing of its arguments
// came: they can be what is missing.
func addCall(parts []geminiPart, finish string, last bool, id, name, arguments string) ([]geminiPart, string) {
	args := json.RawMessage(strings.TrimSpace(arguments))
	if len(args) == 0 && last && finish == finishMaxTokens {
		return parts, finish
	}
	if len(args) == 0 {
		args = json.RawMessage(`{}`)
	}
	if json.Valid(args) {
		return append(parts, geminiPart{FunctionCall: &geminiFunctionCall{ID: givenID(id), Name: name, Args: args}}), finish
	}
	var read translation.CallArguments
	switch read.Write(arguments); {
	case finish != finishStop:
	case read.CutOff():
		finish = finishMaxTokens
	default:
		finish = finishMalformedCall
	}
	return parts, finish
}

// nothingLeft is the parts of an answer that has none: an empty text, as Google sends it.
// Without a part the chats of Google's SDKs drop the whole turn from their history, the
// user's question with it. A blocked answer has none, there too.
func nothingLeft(finish string) []geminiPart {
	switch finish {
	case finishStop, finishMaxTokens, finishMalformedCall:
		return []geminiPart{{}}
	}
	return nil
}

// The finishReasons of an answer that ended by itself, at its limit, or with a call that
// nobody can read.
const (
	finishStop          = "STOP"
	finishMaxTokens     = "MAX_TOKENS"
	finishMalformedCall = "MALFORMED_FUNCTION_CALL"
)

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
