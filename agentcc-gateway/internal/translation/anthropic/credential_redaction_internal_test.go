package anthropic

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
	emitStreamError(context.Background(), models.CallerRedactor(context.Background(), nil), events, errors.New(message))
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

// A provider credential belonging to the request's organization is replaced in
// Anthropic stream error events (verbatim and JSON-escaped), even after the
// RequestContext is released, along with key-shaped values, while diagnostic
// text is preserved.
func TestStreamErrorEventOmitsRequestOrgCredential(t *testing.T) {
	orgKey := "anthropic-org-stream-credential-" + strings.Repeat("5", 16)
	quotedOrgKey := `anthropic"org\stream-credential-` + strings.Repeat("6", 16)
	callerKey := "sk-proj-" + strings.Repeat("Ab9", 10)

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
			events := make(chan []byte, 1)
			emitStreamError(context.Background(), redactor, events, errors.New(message))
			frame := string(<-events)

			if strings.Contains(frame, orgKey) || strings.Contains(frame, quotedOrgKey) || strings.Contains(frame, escapedForm) {
				t.Errorf("%s: stream error event kept the organization credential", name)
			}
			if !strings.Contains(frame, "upstream rejected key REDACTED") || !strings.Contains(frame, "; caller REDACTED") {
				t.Errorf("%s: stream error event lost diagnostic detail: %s", name, frame)
			}
			if strings.Contains(frame, callerKey) {
				t.Errorf("%s: stream error event kept key-shaped value: %s", name, frame)
			}
		})
	}
}
