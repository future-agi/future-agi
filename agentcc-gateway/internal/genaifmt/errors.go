package genaifmt

import (
	"encoding/json"
	"fmt"
	"net/http"

	"github.com/futureagi/agentcc-gateway/internal/models"
)

// WriteError writes an error response in Google GenAI format.
//
// Redacted like the OpenAI-shaped writer: a dialect response is the same
// boundary, and an upstream message can carry a credential in a URL or a
// value registered with models.AddConfigSecrets (models.RedactForCaller). The
// status is redacted the same way: a caller can pass on an upstream's own.
func WriteError(w http.ResponseWriter, code int, status string, message string) {
	if gate, ok := w.(interface {
		GuardrailError(*models.APIError) *models.APIError
	}); ok {
		original := &models.APIError{Status: code, Message: message}
		if safe := gate.GuardrailError(original); safe != original {
			code, status, message = safe.Status, MapStatusToGoogleStatus(safe.Status), safe.Message
		}
	}
	message = models.RedactForCaller(message)
	resp := struct {
		Error struct {
			Code    int    `json:"code"`
			Message string `json:"message"`
			Status  string `json:"status"`
		} `json:"error"`
	}{}
	resp.Error.Code = code
	resp.Error.Message = message
	resp.Error.Status = models.RedactForCaller(status)

	w.Header().Set("Content-Type", "application/json")
	w.WriteHeader(code)
	json.NewEncoder(w).Encode(resp)
}

// MapStatusToGoogleStatus maps HTTP status codes to Google error status strings.
func MapStatusToGoogleStatus(statusCode int) string {
	switch statusCode {
	case 400, 413, 446:
		return "INVALID_ARGUMENT"
	case 401:
		return "UNAUTHENTICATED"
	case 403:
		return "PERMISSION_DENIED"
	case 404, 410:
		return "NOT_FOUND"
	case 408, 504:
		return "DEADLINE_EXCEEDED"
	case 429:
		return "RESOURCE_EXHAUSTED"
	case 503:
		return "UNAVAILABLE"
	default:
		return "INTERNAL"
	}
}

// WriteAPIError converts a gateway APIError to Google error format. Its
// Retry-After is sent as models.WriteError sends it.
func WriteAPIError(w http.ResponseWriter, apiErr *models.APIError) {
	if gate, ok := w.(interface {
		GuardrailError(*models.APIError) *models.APIError
	}); ok {
		apiErr = gate.GuardrailError(apiErr)
	}
	models.SetRetryAfter(w, apiErr)
	status := MapStatusToGoogleStatus(apiErr.Status)
	type googleAPIErrorResp struct {
		Error struct {
			Code    int              `json:"code"`
			Message string           `json:"message"`
			Status  string           `json:"status"`
			Details []map[string]any `json:"details,omitempty"`
		} `json:"error"`
	}
	meta, _ := apiErr.Metadata.(map[string]any)
	if _, attributed := meta["provider"]; attributed {
		// Preserve native RPC semantics (e.g. FAILED_PRECONDITION versus
		// INVALID_ARGUMENT). A provider credential failure still describes a
		// gateway-side failure, not unauthenticated access to this gateway.
		if upstream, ok := meta["provider_type"].(string); ok && validRPCErrorStatus(upstream) && apiErr.Code != "provider_auth_failed" {
			status = upstream
		}
		// Google reserves error.code for the numeric HTTP status. Its
		// standard ErrorInfo detail carries the stable gateway reason.
		metadata := make(map[string]string, len(meta))
		for k, v := range meta {
			metadata[k] = models.RedactForCaller(fmt.Sprint(v))
		}
		var resp googleAPIErrorResp
		resp.Error.Code = apiErr.Status
		resp.Error.Message = models.RedactForCaller(apiErr.Message)
		resp.Error.Status = status
		resp.Error.Details = []map[string]any{{
			"@type": "type.googleapis.com/google.rpc.ErrorInfo", "reason": models.RedactForCaller(apiErr.Code),
			"domain": "agentcc-gateway", "metadata": metadata,
		}}
		w.Header().Set("Content-Type", "application/json")
		w.WriteHeader(apiErr.Status)
		json.NewEncoder(w).Encode(resp)
		return
	}
	if apiErr.Code == "" {
		WriteError(w, apiErr.Status, status, apiErr.Message)
		return
	}
	// Google reserves error.code for the numeric HTTP status; the stable
	// gateway code travels as the reason of a standard ErrorInfo detail, as on
	// a provider-attributed error above.
	var resp googleAPIErrorResp
	resp.Error.Code = apiErr.Status
	resp.Error.Message = models.RedactForCaller(apiErr.Message)
	resp.Error.Status = status
	info := ErrorInfo(apiErr.Code)
	if meta, ok := apiErr.Metadata.(map[string]string); ok && meta["reason"] != "" {
		info["metadata"] = map[string]string{"reason": models.RedactForCaller(meta["reason"])}
	}
	resp.Error.Details = []map[string]any{info}
	w.Header().Set("Content-Type", "application/json")
	w.WriteHeader(apiErr.Status)
	json.NewEncoder(w).Encode(resp)
}

// ErrorInfo is the google.rpc.ErrorInfo detail that carries a gateway error
// code in Google's error format. The code can be a provider's, so its URL
// credentials and every registered value are removed (models.RedactForCaller);
// a gateway code has none.
func ErrorInfo(reason string) map[string]any {
	return map[string]any{
		"@type": "type.googleapis.com/google.rpc.ErrorInfo", "reason": models.RedactForCaller(reason), "domain": "agentcc-gateway",
	}
}

// validRPCErrorStatus accepts google.rpc error codes, not arbitrary provider
// strings (nor OK, which cannot describe an error response).
func validRPCErrorStatus(status string) bool {
	switch status {
	case "CANCELLED", "UNKNOWN", "INVALID_ARGUMENT", "DEADLINE_EXCEEDED",
		"NOT_FOUND", "ALREADY_EXISTS", "PERMISSION_DENIED", "RESOURCE_EXHAUSTED",
		"FAILED_PRECONDITION", "ABORTED", "OUT_OF_RANGE", "UNIMPLEMENTED",
		"INTERNAL", "UNAVAILABLE", "DATA_LOSS", "UNAUTHENTICATED":
		return true
	default:
		return false
	}
}

// StreamErrorEvent is apiErr as a GenAI stream (alt=sse) event: the error
// body a request would get, as one data frame, its message redacted and its
// gateway code, when it has one, in an ErrorInfo detail.
func StreamErrorEvent(apiErr *models.APIError) []byte {
	resp := struct {
		Error struct {
			Code    int              `json:"code"`
			Message string           `json:"message"`
			Status  string           `json:"status"`
			Details []map[string]any `json:"details,omitempty"`
		} `json:"error"`
	}{}
	resp.Error.Code = apiErr.Status
	resp.Error.Message = models.RedactForCaller(apiErr.Message)
	resp.Error.Status = MapStatusToGoogleStatus(apiErr.Status)
	if apiErr.Code != "" {
		resp.Error.Details = []map[string]any{ErrorInfo(apiErr.Code)}
	}
	data, _ := json.Marshal(resp)
	return []byte("data: " + string(data) + "\n\n")
}
