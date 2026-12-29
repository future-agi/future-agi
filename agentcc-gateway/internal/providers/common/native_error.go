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

// RedactProviderText is s, a provider's error text, with secrets (the
// adapter's own keys) removed exactly first, then the shared credential
// patterns. A key of a shape the patterns do not know is only caught by the
// exact match, and it must run before a pattern can rewrite part of the key
// and leave the rest.
func RedactProviderText(s string, secrets ...string) string {
	return privacy.RedactCredentials(models.RemoveNamedSecrets(s, secrets...), ProviderRedacted)
}

// NativeHTTPError records an actual HTTP refusal at a native stream handshake.
// Unlike ErrUpstreamProvider, it cannot represent a synthetic gateway failure.
// Keep the upstream's type/code separate from the final writer's status-based
// fallback: invented values must not be presented as provider evidence.
// secrets are the provider's own keys, removed exactly from the message, type
// and code before any pattern redaction.
func NativeHTTPError(status int, body []byte, secrets ...string) *models.APIError {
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
		e.RecordRemovedSecrets(string(body), secrets...)
		// Redact before the cut: a cut inside a URL or token can leave part of a
		// credential that no longer reads as one.
		e.Message = RedactProviderText(string(body), secrets...)
		if len(e.Message) > 500 {
			e.Message = e.Message[:500] + "..."
		}
	} else {
		e.RecordRemovedSecrets(e.Message, secrets...)
		e.Message = RedactProviderText(e.Message, secrets...)
	}
	e.RecordRemovedSecrets(e.Type, secrets...)
	e.RecordRemovedSecrets(e.Code, secrets...)
	e.Type = RedactProviderText(e.Type, secrets...)
	e.Code = RedactProviderText(e.Code, secrets...)
	e.MarkUpstreamRejection()
	return e
}
