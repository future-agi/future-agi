package anthropicfmt

import (
	"encoding/json"
	"net/http"
	"regexp"

	contract "github.com/futureagi/agentcc-gateway/internal/contracts/generated"
	"github.com/futureagi/agentcc-gateway/internal/models"
)

// CodeToolResultMediaUnsupported identifies nested media that canonical Messages
// translation cannot preserve. Clients can use it to choose a supported route.
const CodeToolResultMediaUnsupported = "messages_tool_result_media_unsupported"

// CodeRunBudgetUnenforceable refuses, before dispatch, a Messages request in a
// run that has a budget: Messages spend is not counted against a run, so the
// request is refused rather than served uncounted. Clients can use it to send
// the call to /v1/chat/completions, which counts it.
const CodeRunBudgetUnenforceable = "run_budget_unenforceable"

// timeoutErrorType is Anthropic's error type for a request that timed out,
// the type its SDKs give a 504.
const timeoutErrorType = "timeout_error"

// WriteError writes an error response in Anthropic format.
// Redacted like the other dialect writers: an upstream message can carry a
// credential in a URL, or a value registered with models.AddConfigSecrets
// (models.RedactForCaller), and this is a boundary a response leaves through.
// The error type is redacted the same way: a caller can pass on an upstream's
// own type.
func WriteError(w http.ResponseWriter, statusCode int, errorType string, message string) {
	code := ""
	if gate, ok := w.(interface {
		GuardrailError(*models.APIError) *models.APIError
	}); ok {
		original := &models.APIError{Status: statusCode, Type: errorType, Message: message}
		if safe := gate.GuardrailError(original); safe != original {
			statusCode, errorType, message, code = safe.Status, ErrorType(safe), safe.Message, safe.Code
		}
	}
	message = models.RedactForCaller(message)
	resp := struct {
		Type  string `json:"type"`
		Error struct {
			Type    string `json:"type"`
			Message string `json:"message"`
			Code    string `json:"code,omitempty"`
		} `json:"error"`
	}{
		Type: "error",
	}
	resp.Error.Type = models.RedactForCaller(errorType)
	resp.Error.Message = message
	resp.Error.Code = code

	w.Header().Set("Content-Type", "application/json")
	w.WriteHeader(statusCode)
	json.NewEncoder(w).Encode(resp)
}

// ErrorDetails is error.details of an Anthropic error.
type ErrorDetails struct {
	ErrorCode string `json:"error_code"`
}

// DetailCode is error.details.error_code in an error body of Anthropic's, "" when it
// has none. Only a plain name counts, as all of theirs are: nothing else of the
// details is passed on.
func DetailCode(body []byte) string {
	var envelope struct {
		Error struct {
			Details ErrorDetails `json:"details"`
		} `json:"error"`
	}
	if json.Unmarshal(body, &envelope) != nil || !plainName.MatchString(envelope.Error.Details.ErrorCode) {
		return ""
	}
	return envelope.Error.Details.ErrorCode
}

var plainName = regexp.MustCompile(`^[a-z][a-z0-9_]{0,63}$`)

func detailsOf(apiErr *models.APIError) *ErrorDetails {
	if apiErr.DetailCode == "" {
		return nil
	}
	return &ErrorDetails{ErrorCode: apiErr.DetailCode}
}

// ErrorType is the Anthropic error type for a gateway error. The gateway's
// own timeout, a 504 of type gateway_timeout, is timeout_error, and its budget
// block, a 429 of type insufficient_quota, keeps that type; anything else is
// typed by its status. So a 504 an upstream passed on stays api_error, and
// so does an upstream's own gateway_timeout, which reaches here as a 502.
func ErrorType(apiErr *models.APIError) string {
	if apiErr.Type == models.ErrTypeGatewayTimeout && apiErr.Status == http.StatusGatewayTimeout {
		return timeoutErrorType
	}
	// A budget block is a 429 that says it is spent, not rate limited.
	if apiErr.Type == models.ErrTypeInsufficientQuota && apiErr.Status == http.StatusTooManyRequests {
		return models.ErrTypeInsufficientQuota
	}
	return MapStatusToErrorType(apiErr.Status)
}

// MapStatusToErrorType maps HTTP status codes to Anthropic error type strings.
func MapStatusToErrorType(statusCode int) string {
	switch statusCode {
	case 400, 413, 446:
		return "invalid_request_error"
	case 401:
		return "authentication_error"
	case 402:
		// Anthropic's documented type for a 402 (billing or payment).
		return "billing_error"
	case 403:
		return "permission_error"
	case 404, 410:
		return "not_found_error"
	case 429:
		return "rate_limit_error"
	case 503, 529:
		return "overloaded_error"
	default:
		return "api_error"
	}
}

// WriteAPIError converts a gateway APIError to Anthropic error format. Its
// Retry-After is sent as models.WriteError sends it.
func WriteAPIError(w http.ResponseWriter, apiErr *models.APIError) {
	if gate, ok := w.(interface {
		GuardrailError(*models.APIError) *models.APIError
	}); ok {
		apiErr = gate.GuardrailError(apiErr)
	}
	models.SetRetryAfter(w, apiErr)
	errType := ErrorType(apiErr)
	meta, _ := apiErr.Metadata.(map[string]any)
	if _, attributed := meta["provider"]; attributed {
		// Keep Anthropic's envelope and type while exposing the gateway's
		// stable provider code and the original upstream evidence.
		resp := struct {
			Type  string `json:"type"`
			Error struct {
				Type     string `json:"type"`
				Message  string `json:"message"`
				Code     string `json:"code"`
				Metadata any    `json:"metadata"`

				Details *ErrorDetails `json:"details,omitempty"`
			} `json:"error"`
		}{Type: "error"}
		resp.Error.Details = detailsOf(apiErr)
		resp.Error.Type, resp.Error.Message = errType, models.RedactForCaller(apiErr.Message)
		// The provider's code and type are its own text, as its message is.
		resp.Error.Code = models.RedactForCaller(apiErr.Code)
		resp.Error.Metadata = models.RedactErrorMetadata(apiErr.Metadata)
		w.Header().Set("Content-Type", "application/json")
		w.WriteHeader(apiErr.Status)
		json.NewEncoder(w).Encode(resp)
		return
	}
	w.Header().Set("Content-Type", "application/json")
	w.WriteHeader(apiErr.Status)
	json.NewEncoder(w).Encode(apiErrorResponse(apiErr))
}

// WriteThreadUnsupported refuses a request with a message thread as Anthropic
// refuses one that it cannot thread. A client's helper knows it by the error_code
// and can go on with the full conversation in every request.
func WriteThreadUnsupported(w http.ResponseWriter, message string) {
	var resp struct {
		Type  string `json:"type"`
		Error struct {
			Type    string `json:"type"`
			Message string `json:"message"`
			Details struct {
				ErrorCode string `json:"error_code"`
			} `json:"details"`
		} `json:"error"`
	}
	resp.Type, resp.Error.Type, resp.Error.Message = "error", "invalid_request_error", models.RedactForCaller(message)
	resp.Error.Details.ErrorCode = "thread_unsupported_request"
	w.Header().Set("Content-Type", "application/json")
	w.WriteHeader(http.StatusBadRequest)
	json.NewEncoder(w).Encode(resp)
}

type errorResponse struct {
	Type  string `json:"type"`
	Error struct {
		Type     string `json:"type"`
		Message  string `json:"message"`
		Code     string `json:"code,omitempty"`
		Metadata any    `json:"metadata,omitempty"`

		Details *ErrorDetails `json:"details,omitempty"`
	} `json:"error"`
}

func apiErrorResponse(apiErr *models.APIError) errorResponse {
	resp := errorResponse{Type: "error"}
	resp.Error.Type = ErrorType(apiErr)
	resp.Error.Message = models.RedactForCaller(apiErr.Message)
	resp.Error.Details = detailsOf(apiErr)
	// Every error except a guardrail's carries its code, left out when it
	// has none; only admission-cap refusals add metadata. A guardrail's
	// refusal (content_blocked, guardrail_unavailable) carries its code too;
	// any other guardrail error keeps its rule: a code only for the
	// nested-media, run-budget and timeout codes. The code can be the
	// upstream's own text (provider_ + its error type or status), so it is
	// redacted as the attributed branch of WriteAPIError redacts it; a code
	// with no credential in it, the gateway's own included, is unchanged.
	code := models.RedactForCaller(apiErr.Code)
	if metadata, ok := apiErr.Metadata.(contract.AdmissionCapRefusalMetadata); ok {
		resp.Error.Code, resp.Error.Metadata = code, metadata
	} else if !isGuardrailError(apiErr) || isGuardrailRefusal(apiErr) || apiErr.Code == CodeToolResultMediaUnsupported || apiErr.Code == CodeRunBudgetUnenforceable || resp.Error.Type == timeoutErrorType {
		resp.Error.Code = code
	}
	return resp
}

// isGuardrailRefusal reports whether apiErr is a guardrail's refusal: a block
// (a 403 guardrail_error, code content_blocked) or a check that could not run
// (a 503, code guardrail_unavailable). Its code is what tells a client which.
func isGuardrailRefusal(apiErr *models.APIError) bool {
	return apiErr.Type == models.ErrTypeGuardrail || apiErr.Code == "guardrail_unavailable"
}

// isGuardrailError reports an error a guardrail raised: a block such as
// content_blocked (guardrail_error) or guardrail_unavailable ("guardrail").
func isGuardrailError(apiErr *models.APIError) bool {
	return apiErr.Type == models.ErrTypeGuardrail || apiErr.Type == "guardrail"
}

// StreamErrorEvent is apiErr as an Anthropic stream's error event, the frame
// Anthropic sends when a stream fails:
//
//	event: error
//	data: {"type":"error","error":{"type":...,"message":...}}
//
// metadata, when given, is what the gateway says beside it.
func StreamErrorEvent(apiErr *models.APIError, metadata ...map[string]any) []byte {
	resp := apiErrorResponse(apiErr)
	if len(metadata) > 0 && resp.Error.Metadata == nil {
		resp.Error.Metadata = metadata[0]
	}
	data, _ := json.Marshal(resp)
	return []byte("event: error\ndata: " + string(data) + "\n\n")
}
