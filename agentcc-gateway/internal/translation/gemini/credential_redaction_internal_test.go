package gemini

import (
	"errors"
	"net/http"
	"strings"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/models"
)

// A credential from the gateway's own config never reaches the caller through
// a Gemini-shaped error body or stream error event; the rest of the message is
// kept.
func TestCallerErrorsOmitConfiguredCredential(t *testing.T) {
	configKey := "gemini-translation-credential-" + strings.Repeat("4", 16)
	models.AddConfigSecrets(configKey)
	message := "upstream rejected credential " + configKey

	_, body, _ := (&Translator{}).ErrorFromCanonical(&models.APIError{
		Status:  http.StatusUnauthorized,
		Type:    models.ErrTypeAuthentication,
		Message: message,
	})
	event := buildErrorEvent(errors.New(message))

	for name, out := range map[string][]byte{"error body": body, "stream error event": event} {
		if strings.Contains(string(out), configKey) {
			t.Errorf("%s kept the configured credential", name)
		}
		if !strings.Contains(string(out), "upstream rejected credential") {
			t.Errorf("%s lost the message: %s", name, strings.ReplaceAll(string(out), configKey, "<config>"))
		}
	}
}
