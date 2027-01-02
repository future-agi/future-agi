package server

import (
	"context"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/models"
)

// Request-scoped provider credentials recorded on rc — including values
// containing quotes, backticks, angle brackets, or backslashes that arrive
// partly percent-encoded — and key-shaped values must be redacted in
// caller-facing SSE error events across chat, completions, responses, and
// assistants stream relays while keeping diagnostic text intact.
func TestStreamErrorEventsApplyCallerScopedRedaction(t *testing.T) {
	orgKey := `org"key` + "`" + `<val>\tail-` + strings.Repeat("7", 12)
	partlyEncoded := `org%22key` + "`" + `<val>%5Ctail-` + strings.Repeat("7", 12)
	callerKey := "sk-proj-" + strings.Repeat("Qr4", 10)

	makeProviderErr := func() *models.APIError {
		return &models.APIError{
			Status:  http.StatusUnauthorized,
			Type:    models.ErrTypeAuthentication,
			Code:    "provider_authentication_error",
			Message: "upstream rejected " + orgKey + " and " + partlyEncoded + "; caller " + callerKey,
		}
	}

	assertRedacted := func(t *testing.T, label, body string) {
		t.Helper()
		if strings.Contains(body, orgKey) || strings.Contains(body, partlyEncoded) || strings.Contains(body, strings.Repeat("7", 12)) {
			t.Errorf("%s kept request-scoped provider credential in error event: %s", label, body)
		}
		if !strings.Contains(body, "upstream rejected REDACTED and REDACTED; caller REDACTED") {
			t.Errorf("%s missing redacted diagnostic text: %s", label, body)
		}
		if strings.Contains(body, callerKey) {
			t.Errorf("%s kept key-shaped value in error event: %s", label, body)
		}
	}

	streamMidError := func(apiErr *models.APIError) func(context.Context) (<-chan models.StreamChunk, <-chan error) {
		return func(ctx context.Context) (<-chan models.StreamChunk, <-chan error) {
			chunks := make(chan models.StreamChunk)
			errs := make(chan error)
			go func() {
				defer close(chunks)
				defer close(errs)
				select {
				case chunks <- firstTestChunk():
				case <-ctx.Done():
					return
				}
				select {
				case errs <- apiErr:
				case <-ctx.Done():
				}
			}()
			return chunks, errs
		}
	}

	t.Run("chat stream mid-stream provider error", func(t *testing.T) {
		h, p := reconciliationHandler(t)
		p.stream = streamMidError(makeProviderErr())
		rc := reconciliationRC(t)
		rc.IsStream = true
		rc.Request.Stream = true
		rc.AddLogSecrets(orgKey)

		w := httptest.NewRecorder()
		h.handleStream(context.Background(), w, rc, p, nil)

		assertRedacted(t, "chat stream", w.Body.String())
	})

	t.Run("completions stream mid-stream provider error", func(t *testing.T) {
		h, p := reconciliationHandler(t)
		p.stream = streamMidError(makeProviderErr())
		rc := reconciliationRC(t)
		rc.IsStream = true
		rc.Request.Stream = true
		rc.AddLogSecrets(orgKey)

		w := httptest.NewRecorder()
		h.handleCompletionStream(context.Background(), w, rc, p)

		assertRedacted(t, "completions stream", w.Body.String())
	})

	t.Run("responses stream error event", func(t *testing.T) {
		rc := reconciliationRC(t)
		rc.IsStream = true
		rc.AddLogSecrets(orgKey)

		w := httptest.NewRecorder()
		endFailedResponsesStream(w, w, nil, rc, makeProviderErr())

		assertRedacted(t, "responses stream", w.Body.String())
	})

	t.Run("assistants stream error event", func(t *testing.T) {
		rc := reconciliationRC(t)
		rc.IsStream = true
		rc.AddLogSecrets(orgKey)

		w := httptest.NewRecorder()
		failAssistantsStream(w, w, context.Background(), rc, makeProviderErr())

		assertRedacted(t, "assistants stream", w.Body.String())
	})
}
