package common

import (
	"encoding/json"
	"net/http"

	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/privacy"
)

// ProviderRedacted replaces a credential echoed in a provider error response.
// Matching models.RedactCredentials' placeholder keeps downstream URL writers
// idempotent without repeating placeholders.
func ProviderRedacted(string) string { return "REDACTED" }

// NativeHTTPError records an actual HTTP refusal at a native stream handshake.
// Unlike ErrUpstreamProvider, it cannot represent a synthetic gateway failure.
// Keep the upstream's type/code separate from the final writer's status-based
// fallback: invented values must not be presented as provider evidence.
func NativeHTTPError(status int, body []byte) *models.APIError {
	var envelope struct {
		Error struct {
			Message string          `json:"message"`
			Type    string          `json:"type"`
			Status  string          `json:"status"`
			Code    json.RawMessage `json:"code"`
		} `json:"error"`
	}
	e := &models.APIError{Status: status, UpstreamStatus: status, ProviderStatus: status}
	if status >= http.StatusInternalServerError {
		e.Status = http.StatusBadGateway
	}
	if json.Unmarshal(body, &envelope) == nil {
		e.Message, e.Type = envelope.Error.Message, envelope.Error.Type
		if e.Type == "" {
			e.Type = envelope.Error.Status // Google's RPC status is its error type.
		}
		// Google's numeric code is already represented by ProviderStatus.
		_ = json.Unmarshal(envelope.Error.Code, &e.Code)
	}
	if e.Message == "" {
		// Redact before the cut: a cut inside a URL or token can leave part of a
		// credential that no longer reads as one.
		e.Message = privacy.RedactCredentials(string(body), ProviderRedacted)
		if len(e.Message) > 500 {
			e.Message = e.Message[:500] + "..."
		}
	} else {
		e.Message = privacy.RedactCredentials(e.Message, ProviderRedacted)
	}
	e.Type = privacy.RedactCredentials(e.Type, ProviderRedacted)
	e.Code = privacy.RedactCredentials(e.Code, ProviderRedacted)
	e.MarkUpstreamRejection()
	return e
}
