package server

import (
	"net/http"
	"strings"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/models"
)

// A credential from the gateway's own config never reaches the caller through
// an Assistants or Responses stream error event; the rest of the message is
// kept.
func TestStreamErrorEventsOmitConfiguredCredential(t *testing.T) {
	configKey := "stream-event-config-credential-" + strings.Repeat("1", 16)
	models.AddConfigSecrets(configKey)
	apiErr := &models.APIError{
		Status:  http.StatusUnauthorized,
		Type:    models.ErrTypeAuthentication,
		Code:    "provider_401",
		Message: "upstream rejected credential " + configKey,
	}

	for name, frame := range map[string][]byte{
		"assistants": assistantsStreamErrorEvent(apiErr),
		"responses":  responsesStreamErrorEvent(apiErr),
	} {
		out := string(frame)
		if strings.Contains(out, configKey) {
			t.Errorf("%s stream error event kept the configured credential", name)
		}
		if !strings.Contains(out, "upstream rejected credential") {
			t.Errorf("%s stream error event lost the message: %s", name, strings.ReplaceAll(out, configKey, "<config>"))
		}
	}
}
