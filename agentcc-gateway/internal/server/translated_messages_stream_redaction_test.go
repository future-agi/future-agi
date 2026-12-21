package server

import (
	"context"
	"net/http"
	"strings"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
	"github.com/futureagi/agentcc-gateway/internal/providers"
)

// A translated /v1/messages stream (a canonical provider behind the
// Anthropic translator) whose upstream fails with a keyed transport error,
// either before its first chunk or after some output, must never put the
// provider's key on the SSE wire.

// midStreamFailingProvider streams a few text chunks, then fails the way
// adapters do: the terminal error is published on the error channel before
// the chunk channel closes.
type midStreamFailingProvider struct {
	unreachableProvider
}

func (p midStreamFailingProvider) StreamChatCompletion(ctx context.Context, _ *models.ChatCompletionRequest) (<-chan models.StreamChunk, <-chan error) {
	chunks := make(chan models.StreamChunk)
	errs := make(chan error, 1)
	go func() {
		defer close(chunks)
		defer close(errs)
		for _, text := range []string{"partial ", "answer"} {
			text := text
			chunk := models.StreamChunk{
				ID:     "chatcmpl-redaction",
				Object: "chat.completion.chunk",
				Model:  redactionTranslatedModel,
				Choices: []models.StreamChoice{{
					Delta: models.Delta{Role: "assistant", Content: &text},
				}},
			}
			select {
			case chunks <- chunk:
			case <-ctx.Done():
				return
			}
		}
		errs <- p.err
	}()
	return chunks, errs
}

func newTranslatedStreamFailureServer(t *testing.T, provider providers.Provider) *Server {
	t.Helper()
	cfg := config.DefaultConfig()
	registry, regErr := providers.NewRegistry(cfg)
	if regErr != nil {
		t.Fatalf("creating registry: %v", regErr)
	}
	t.Cleanup(func() { _ = registry.Close() })
	registry.RegisterProvider(provider.ID(), provider, []string{redactionTranslatedModel})

	srv := New(cfg, "", registry, pipeline.NewEngine(), nil, nil, nil, nil, testModelDBPtr(), nil, nil)
	srv.ready.Store(true)
	t.Cleanup(func() {
		if srv.asyncWorker != nil {
			srv.asyncWorker.Stop()
		}
	})
	return srv
}

func TestTranslatedMessagesStreamRedactsTransportCredentials(t *testing.T) {
	failure := keyedTransportFailure()
	if !strings.Contains(failure.Error(), redactionTestKey) {
		t.Fatalf("fixture: %q does not carry the key", failure.Error())
	}
	const body = `{"model":"` + redactionTranslatedModel + `","max_tokens":16,"stream":true,"messages":[{"role":"user","content":"hi"}]}`
	headers := map[string]string{"anthropic-version": "2023-06-01"}

	// The stream fails before its first chunk: openRoutedChatStream returns
	// the error and the handler answers it before any SSE header.
	t.Run("fails at open", func(t *testing.T) {
		srv := newTranslatedStreamFailureServer(t, unreachableProvider{id: "canonical-fixture", err: failure})
		w := dxRequest(srv, http.MethodPost, "/v1/messages", body, headers)
		raw := w.Body.String()
		expectRedactedDiagnostic(t, raw)
		if w.Code < 400 {
			t.Errorf("status = %d, want an error status: %s", w.Code, raw)
		}
	})

	// The stream fails after output: the translator has sent message_start
	// and text deltas, and the provider's error ends the stream with an
	// Anthropic error event.
	t.Run("fails mid-stream", func(t *testing.T) {
		srv := newTranslatedStreamFailureServer(t, midStreamFailingProvider{unreachableProvider{id: "canonical-fixture", err: failure}})
		w := dxRequest(srv, http.MethodPost, "/v1/messages", body, headers)
		raw := w.Body.String()
		expectRedactedDiagnostic(t, raw)
		if w.Code != http.StatusOK {
			t.Errorf("status = %d, want 200 (an SSE stream): %s", w.Code, raw)
		}
		for _, want := range []string{"event: message_start\n", "partial ", "event: error\n"} {
			if !strings.Contains(raw, want) {
				t.Errorf("stream lacks %q (not the translated path?): %s", want, raw)
			}
		}
		if strings.Contains(raw, "event: message_stop\n") {
			t.Errorf("a failed stream ended with message_stop: %s", raw)
		}
	})
}
