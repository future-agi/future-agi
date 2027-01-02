package gemini

import (
	"context"
	"encoding/json"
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
	event := buildErrorEvent(models.CallerRedactor(context.Background(), nil), errors.New(message))

	for name, out := range map[string][]byte{"error body": body, "stream error event": event} {
		if strings.Contains(string(out), configKey) {
			t.Errorf("%s kept the configured credential", name)
		}
		if !strings.Contains(string(out), "upstream rejected credential") {
			t.Errorf("%s lost the message: %s", name, strings.ReplaceAll(string(out), configKey, "<config>"))
		}
	}
}

// A provider credential belonging to the request's organization is replaced in
// Gemini stream error events (verbatim and JSON-escaped), even after the
// RequestContext is released, along with key-shaped values, while diagnostic
// text is preserved.
func TestStreamErrorEventOmitsRequestOrgCredential(t *testing.T) {
	orgKey := "gemini-org-stream-credential-" + strings.Repeat("5", 16)
	quotedOrgKey := `gemini"org\stream-credential-` + strings.Repeat("6", 16)
	callerKey := "sk-proj-" + strings.Repeat("Cd8", 10)

	escapedJSON, err := json.Marshal(quotedOrgKey)
	if err != nil {
		t.Fatal(err)
	}
	escapedForm := string(escapedJSON[1 : len(escapedJSON)-1])
	message := "upstream rejected key " + orgKey + "; escaped " + escapedForm + "; caller " + callerKey

	rc := models.AcquireRequestContext()
	rc.AddLogSecrets(orgKey, quotedOrgKey)
	directRedactor := models.CallerRedactor(context.Background(), rc)
	ctxRedactor := models.CallerRedactor(models.WithRequestContext(context.Background(), rc), nil)
	rc.Release()

	for name, redactor := range map[string]func(string) string{
		"direct rc":   directRedactor,
		"ctx-carried": ctxRedactor,
	} {
		t.Run(name, func(t *testing.T) {
			event := string(buildErrorEvent(redactor, errors.New(message)))

			if strings.Contains(event, orgKey) || strings.Contains(event, quotedOrgKey) || strings.Contains(event, escapedForm) {
				t.Errorf("%s: stream error event kept the organization credential", name)
			}
			if !strings.Contains(event, "upstream rejected key REDACTED") || !strings.Contains(event, "; caller REDACTED") {
				t.Errorf("%s: stream error event lost diagnostic detail: %s", name, event)
			}
			if strings.Contains(event, callerKey) {
				t.Errorf("%s: stream error event kept key-shaped value: %s", name, event)
			}
		})
	}
}
