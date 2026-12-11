package genaifmt

import (
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/models"
)

// A credential from the gateway's own config never reaches the caller through
// a GenAI error body or stream error chunk; the rest of the message is kept.
func TestErrorMessagesOmitConfiguredCredential(t *testing.T) {
	configKey := "genaifmt-config-credential-" + strings.Repeat("6", 16)
	models.AddConfigSecrets(configKey)
	message := "upstream rejected credential " + configKey
	apiErr := &models.APIError{Status: http.StatusUnauthorized, Type: models.ErrTypeAuthentication, Message: message}

	written := httptest.NewRecorder()
	WriteError(written, http.StatusUnauthorized, "UNAUTHENTICATED", message)
	fromAPIError := httptest.NewRecorder()
	WriteAPIError(fromAPIError, apiErr)

	for name, out := range map[string]string{
		"WriteError":       written.Body.String(),
		"WriteAPIError":    fromAPIError.Body.String(),
		"StreamErrorEvent": string(StreamErrorEvent(apiErr)),
	} {
		if strings.Contains(out, configKey) {
			t.Errorf("%s kept the configured credential", name)
		}
		if !strings.Contains(out, "upstream rejected credential") {
			t.Errorf("%s lost the message: %s", name, strings.ReplaceAll(out, configKey, "<config>"))
		}
	}
}
