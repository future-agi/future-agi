package anthropic

import (
	"context"
	"errors"
	"net/http"
	"strings"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/models"
)

// A credential from the gateway's own config never reaches the caller through
// an Anthropic-shaped error body or stream error event; the rest of the
// message is kept.
func TestCallerErrorsOmitConfiguredCredential(t *testing.T) {
	configKey := "anthropic-translation-credential-" + strings.Repeat("3", 16)
	models.AddConfigSecrets(configKey)
	message := "upstream rejected credential " + configKey

	_, body, _ := (&Translator{}).ErrorFromCanonical(&models.APIError{
		Status:  http.StatusUnauthorized,
		Type:    models.ErrTypeAuthentication,
		Message: message,
	})

	events := make(chan []byte, 1)
	emitStreamError(context.Background(), events, errors.New(message))
	frame := <-events

	for name, out := range map[string][]byte{"error body": body, "stream error event": frame} {
		if strings.Contains(string(out), configKey) {
			t.Errorf("%s kept the configured credential", name)
		}
		if !strings.Contains(string(out), "upstream rejected credential") {
			t.Errorf("%s lost the message: %s", name, strings.ReplaceAll(string(out), configKey, "<config>"))
		}
	}
}
