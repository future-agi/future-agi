package server

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"log"
	"log/slog"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/translation"
)

// errorLogCapture keeps the attributes of each record with a watched message.
type errorLogCapture struct {
	slog.Handler
	watched map[string]bool
	mu      *sync.Mutex
	logged  map[string][]string
}

func (h errorLogCapture) Handle(ctx context.Context, r slog.Record) error {
	if h.watched[r.Message] {
		var fields []string
		r.Attrs(func(a slog.Attr) bool {
			fields = append(fields, a.String())
			return true
		})
		h.mu.Lock()
		h.logged[r.Message] = append(h.logged[r.Message], strings.Join(fields, " "))
		h.mu.Unlock()
	}
	return h.Handler.Handle(ctx, r)
}

// captureErrorLogs routes slog through errorLogCapture for the rest of the
// test and returns a function listing the errors logged with a message.
func captureErrorLogs(t *testing.T, messages ...string) func(message string) []string {
	t.Helper()
	old := slog.Default()
	oldOutput, oldFlags, oldPrefix := log.Writer(), log.Flags(), log.Prefix()
	capture := errorLogCapture{
		// Not slog's default handler: SetDefault points the standard logger
		// at this handler, and delegating back to it would deadlock.
		Handler: slog.NewTextHandler(io.Discard, nil),
		watched: map[string]bool{},
		mu:      &sync.Mutex{},
		logged:  map[string][]string{},
	}
	for _, m := range messages {
		capture.watched[m] = true
	}
	slog.SetDefault(slog.New(capture))
	t.Cleanup(func() {
		slog.SetDefault(old)
		log.SetOutput(oldOutput)
		log.SetFlags(oldFlags)
		log.SetPrefix(oldPrefix)
	})
	return func(message string) []string {
		capture.mu.Lock()
		defer capture.mu.Unlock()
		return append([]string(nil), capture.logged[message]...)
	}
}

// failingStreamTranslator is a translator whose stream conversion reports err
// and optionally emits a caller-facing error event using the received rc.
type failingStreamTranslator struct {
	translation.InboundTranslator
	err        error
	emitEvent  func(ctx context.Context, rc *models.RequestContext, err error) []byte
	gotRC      **models.RequestContext
	gotMapping *bool
}

func (f failingStreamTranslator) StreamEventsFromCanonical(ctx context.Context, rc *models.RequestContext, chunks <-chan models.StreamChunk) (<-chan []byte, <-chan error) {
	if f.gotRC != nil {
		*f.gotRC = rc
	}
	events := make(chan []byte, 1)
	errs := make(chan error, 1)
	go func() {
		for range chunks { // keep the usage tee moving
		}
	}()
	if f.emitEvent != nil {
		events <- f.emitEvent(ctx, rc, f.err)
	}
	if f.err != nil {
		errs <- f.err
	}
	close(events)
	close(errs)
	return events, errs
}

func (f failingStreamTranslator) StreamEventsFromCanonicalWithMapping(ctx context.Context, rc *models.RequestContext, chunks <-chan models.StreamChunk, _ map[string]string) (<-chan []byte, <-chan error) {
	if f.gotMapping != nil {
		*f.gotMapping = true
	}
	return f.StreamEventsFromCanonical(ctx, rc, chunks)
}

func firstTestChunk() models.StreamChunk {
	text := "partial"
	return models.StreamChunk{ID: "c1", Model: "m", Choices: []models.StreamChoice{{Delta: models.Delta{Role: "assistant", Content: &text}}}}
}

// Translator warnings identify the error type, not the upstream diagnostic.
func assertTranslatorErrorLog(t *testing.T, entries []string, err error, providerKey string) {
	t.Helper()
	if len(entries) != 1 {
		t.Fatalf("logged %d translator stream errors, want 1", len(entries))
	}
	if !strings.Contains(entries[0], fmt.Sprintf("error_type=%T", err)) {
		t.Error("translator warning did not identify the error type")
	}
	if strings.Contains(entries[0], "converting the upstream text") || strings.Contains(entries[0], providerKey) {
		t.Error("translator warning included upstream error text")
	}
}

func TestAnthropicTranslatedStreamErrorLogsOmitRequestCredentials(t *testing.T) {
	providerKey := "org-stream-credential-" + strings.Repeat("7", 16)
	anthropic, ok := translation.InboundFor("anthropic")
	if !ok {
		t.Fatal("anthropic translator not registered")
	}

	t.Run("provider error mid-stream", func(t *testing.T) {
		logged := captureErrorLogs(t, "provider stream error")
		h, p := reconciliationHandler(t)
		p.stream = func(ctx context.Context) (<-chan models.StreamChunk, <-chan error) {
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
				// Unbuffered and sent while chunks is still open, so the relay
				// loop itself takes the error rather than the end-of-stream check.
				select {
				case errs <- &models.APIError{Status: http.StatusUnauthorized, Type: models.ErrTypeAuthentication, Code: "provider_authentication_error", Message: "invalid x-api-key " + providerKey}:
				case <-ctx.Done():
				}
			}()
			return chunks, errs
		}
		rc := reconciliationRC(t)
		rc.IsStream = true
		rc.AddLogSecrets(providerKey)
		w := httptest.NewRecorder()
		h.handleAnthropicStreamViaCanonical(context.Background(), w, rc, p, anthropic, &models.ChatCompletionRequest{Model: "m", Stream: true})

		entries := logged("provider stream error")
		if len(entries) != 1 {
			t.Fatalf("logged %d provider stream errors, want 1", len(entries))
		}
		if strings.Contains(entries[0], providerKey) {
			t.Error("the logged provider stream error kept the request's provider credential")
		}
		if !strings.Contains(entries[0], "invalid x-api-key") {
			t.Errorf("the logged provider stream error lost its detail: %q", strings.ReplaceAll(entries[0], providerKey, "<key>"))
		}
	})

	t.Run("translator error", func(t *testing.T) {
		logged := captureErrorLogs(t, "translator stream error")
		h, p := reconciliationHandler(t)
		p.stream = func(context.Context) (<-chan models.StreamChunk, <-chan error) {
			chunks := make(chan models.StreamChunk, 1)
			errs := make(chan error)
			chunks <- firstTestChunk()
			close(chunks)
			close(errs)
			return chunks, errs
		}
		translator := failingStreamTranslator{InboundTranslator: anthropic, err: errors.New("converting the upstream text: invalid x-api-key " + providerKey)}
		rc := reconciliationRC(t)
		rc.IsStream = true
		rc.AddLogSecrets(providerKey)
		w := httptest.NewRecorder()
		h.handleAnthropicStreamViaCanonical(context.Background(), w, rc, p, translator, &models.ChatCompletionRequest{Model: "m", Stream: true})

		assertTranslatorErrorLog(t, logged("translator stream error"), translator.err, providerKey)
	})
}

func TestGenAITranslatedStreamErrorLogsOmitRequestCredentials(t *testing.T) {
	providerKey := "org-genai-stream-credential-" + strings.Repeat("6", 16)
	gemini, ok := translation.InboundFor("google")
	if !ok {
		t.Fatal("google translator not registered")
	}

	t.Run("provider error mid-stream", func(t *testing.T) {
		logged := captureErrorLogs(t, "provider stream error")
		h, p := reconciliationHandler(t)
		p.stream = func(ctx context.Context) (<-chan models.StreamChunk, <-chan error) {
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
				case errs <- &models.APIError{Status: http.StatusUnauthorized, Type: models.ErrTypeAuthentication, Code: "provider_authentication_error", Message: "API key not valid " + providerKey}:
				case <-ctx.Done():
				}
			}()
			return chunks, errs
		}
		rc := reconciliationRC(t)
		rc.IsStream = true
		rc.AddLogSecrets(providerKey)
		w := httptest.NewRecorder()
		h.handleGenAIStreamViaCanonical(context.Background(), w, rc, p, gemini, &models.ChatCompletionRequest{Model: "m", Stream: true})

		entries := logged("provider stream error")
		if len(entries) != 1 {
			t.Fatalf("logged %d provider stream errors, want 1", len(entries))
		}
		if strings.Contains(entries[0], providerKey) {
			t.Error("the logged provider stream error kept the request's provider credential")
		}
		if !strings.Contains(entries[0], "API key not valid") {
			t.Errorf("the logged provider stream error lost its detail: %q", strings.ReplaceAll(entries[0], providerKey, "<key>"))
		}
	})

	t.Run("translator error", func(t *testing.T) {
		logged := captureErrorLogs(t, "translator stream error")
		h, p := reconciliationHandler(t)
		p.stream = func(context.Context) (<-chan models.StreamChunk, <-chan error) {
			chunks := make(chan models.StreamChunk, 1)
			errs := make(chan error)
			chunks <- firstTestChunk()
			close(chunks)
			close(errs)
			return chunks, errs
		}
		translator := failingStreamTranslator{InboundTranslator: gemini, err: errors.New("converting the upstream text: API key not valid " + providerKey)}
		rc := reconciliationRC(t)
		rc.IsStream = true
		rc.AddLogSecrets(providerKey)
		w := httptest.NewRecorder()
		h.handleGenAIStreamViaCanonical(context.Background(), w, rc, p, translator, &models.ChatCompletionRequest{Model: "m", Stream: true})

		assertTranslatorErrorLog(t, logged("translator stream error"), translator.err, providerKey)
	})
}

// Video setup registers the resolved video provider keys and the S3 secret
// key, so every error text the gateway records leaves them out.
func TestConfigureVideoRegistersVideoCredentials(t *testing.T) {
	providerKey := "video-provider-credential-" + strings.Repeat("8", 16)
	s3Secret := "video-artifact-credential-" + strings.Repeat("9", 16)
	message := "upstream said invalid key " + providerKey + "; storage said bad signature " + s3Secret
	if got := models.RedactSecrets(message); !strings.Contains(got, providerKey) || !strings.Contains(got, s3Secret) {
		t.Fatal("the test credentials were removed before video setup registered them")
	}

	cfg := config.DefaultConfig()
	cfg.Video.Store = "memory"
	cfg.Video.AllowNonDurableStore = true
	cfg.Video.Providers = map[string]config.VideoProviderConfig{"byteplus": {APIKey: providerKey}}
	cfg.Video.Artifacts.S3.SecretKey = s3Secret
	// No artifact backend: setup stops right after the credentials resolve.
	cfg.Video.Artifacts.Backend = "unconfigured"
	s := &Server{cfg: cfg, handlers: &Handlers{}}
	if err := s.configureVideo(nil); err == nil {
		t.Fatal("video setup without an artifact backend succeeded")
	}

	got := models.RedactSecrets(message)
	if strings.Contains(got, providerKey) {
		t.Error("the video provider key survived redaction")
	}
	if strings.Contains(got, s3Secret) {
		t.Error("the S3 secret key survived redaction")
	}
	if !strings.Contains(got, "upstream said invalid key") || !strings.Contains(got, "storage said bad signature") {
		t.Errorf("the diagnosis was lost: %q", strings.NewReplacer(providerKey, "<key>", s3Secret, "<secret>").Replace(got))
	}
}

// Organization provider credentials recorded on rc are replaced in every
// caller-facing SSE error event on translated Anthropic and Gemini streams
// (mid-stream provider errors and translator error events alike), along with
// key-shaped values, while diagnostic text remains intact.
func TestTranslatedStreamErrorEventsOmitRequestCredentials(t *testing.T) {
	orgKey := "org-translated-stream-key-" + strings.Repeat("4", 16)
	callerKey := "sk-proj-" + strings.Repeat("Mn8", 10)
	anthropic, ok := translation.InboundFor("anthropic")
	if !ok {
		t.Fatal("anthropic translator not registered")
	}
	gemini, ok := translation.InboundFor("google")
	if !ok {
		t.Fatal("google translator not registered")
	}

	t.Run("anthropic mid-stream provider error", func(t *testing.T) {
		h, p := reconciliationHandler(t)
		p.stream = func(ctx context.Context) (<-chan models.StreamChunk, <-chan error) {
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
				case errs <- &models.APIError{
					Status:  http.StatusUnauthorized,
					Type:    models.ErrTypeAuthentication,
					Code:    "provider_authentication_error",
					Message: "invalid x-api-key " + orgKey + "; caller " + callerKey,
				}:
				case <-ctx.Done():
				}
			}()
			return chunks, errs
		}
		rc := reconciliationRC(t)
		rc.IsStream = true
		rc.AddLogSecrets(orgKey)
		w := httptest.NewRecorder()
		h.handleAnthropicStreamViaCanonical(context.Background(), w, rc, p, anthropic, &models.ChatCompletionRequest{Model: "m", Stream: true})

		body := w.Body.String()
		if strings.Contains(body, orgKey) {
			t.Errorf("anthropic stream error event kept the organization credential")
		}
		if !strings.Contains(body, "event: error") || !strings.Contains(body, "invalid x-api-key REDACTED; caller REDACTED") {
			t.Errorf("anthropic stream error event missing redacted message: %s", body)
		}
		if strings.Contains(body, callerKey) {
			t.Errorf("anthropic stream error event kept key-shaped value: %s", body)
		}
	})

	t.Run("anthropic translator receives rc with mapping", func(t *testing.T) {
		h, p := reconciliationHandler(t)
		p.stream = func(context.Context) (<-chan models.StreamChunk, <-chan error) {
			chunks := make(chan models.StreamChunk, 1)
			errs := make(chan error)
			chunks <- firstTestChunk()
			close(chunks)
			close(errs)
			return chunks, errs
		}
		var receivedRC *models.RequestContext
		var usedMapping bool
		tr := failingStreamTranslator{
			InboundTranslator: anthropic,
			err:               errors.New("converting stream: invalid x-api-key " + orgKey),
			gotRC:             &receivedRC,
			gotMapping:        &usedMapping,
			emitEvent: func(ctx context.Context, rc *models.RequestContext, err error) []byte {
				redact := models.CallerRedactor(ctx, rc)
				data, _ := json.Marshal(map[string]any{
					"type":  "error",
					"error": map[string]string{"type": "api_error", "message": redact(err.Error())},
				})
				return fmt.Appendf(nil, "event: error\ndata: %s\n\n", data)
			},
		}
		rc := reconciliationRC(t)
		rc.IsStream = true
		rc.AddLogSecrets(orgKey)
		req := &models.ChatCompletionRequest{
			Model:  "m",
			Stream: true,
			Extra:  map[string]json.RawMessage{"tool_name_mapping": json.RawMessage(`{"short":"original_long_tool_name"}`)},
		}
		w := httptest.NewRecorder()
		h.handleAnthropicStreamViaCanonical(context.Background(), w, rc, p, tr, req)

		if !usedMapping {
			t.Error("expected StreamEventsFromCanonicalWithMapping to be called")
		}
		if receivedRC != rc {
			t.Error("translator did not receive the request context")
		}
		body := w.Body.String()
		if strings.Contains(body, orgKey) {
			t.Error("anthropic translator stream error event kept the organization credential")
		}
		if !strings.Contains(body, "invalid x-api-key REDACTED") {
			t.Errorf("anthropic translator stream error event missing redacted message: %s", body)
		}
	})

	t.Run("genai mid-stream provider error", func(t *testing.T) {
		h, p := reconciliationHandler(t)
		p.stream = func(ctx context.Context) (<-chan models.StreamChunk, <-chan error) {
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
				case errs <- &models.APIError{
					Status:  http.StatusUnauthorized,
					Type:    models.ErrTypeAuthentication,
					Code:    "provider_authentication_error",
					Message: "API key not valid " + orgKey + "; caller " + callerKey,
				}:
				case <-ctx.Done():
				}
			}()
			return chunks, errs
		}
		rc := reconciliationRC(t)
		rc.IsStream = true
		rc.AddLogSecrets(orgKey)
		w := httptest.NewRecorder()
		h.handleGenAIStreamViaCanonical(context.Background(), w, rc, p, gemini, &models.ChatCompletionRequest{Model: "m", Stream: true})

		body := w.Body.String()
		if strings.Contains(body, orgKey) {
			t.Error("genai stream error event kept the organization credential")
		}
		if !strings.Contains(body, "API key not valid REDACTED; caller REDACTED") {
			t.Errorf("genai stream error event missing redacted message: %s", body)
		}
		if strings.Contains(body, callerKey) {
			t.Errorf("genai stream error event kept key-shaped value: %s", body)
		}
	})

	t.Run("genai translator error and received rc", func(t *testing.T) {
		h, p := reconciliationHandler(t)
		p.stream = func(context.Context) (<-chan models.StreamChunk, <-chan error) {
			chunks := make(chan models.StreamChunk, 1)
			errs := make(chan error)
			chunks <- firstTestChunk()
			close(chunks)
			close(errs)
			return chunks, errs
		}
		var receivedRC *models.RequestContext
		tr := failingStreamTranslator{
			InboundTranslator: gemini,
			err:               errors.New("API key not valid " + orgKey),
			gotRC:             &receivedRC,
		}
		rc := reconciliationRC(t)
		rc.IsStream = true
		rc.AddLogSecrets(orgKey)
		w := httptest.NewRecorder()
		h.handleGenAIStreamViaCanonical(context.Background(), w, rc, p, tr, &models.ChatCompletionRequest{Model: "m", Stream: true})

		if receivedRC != rc {
			t.Error("gemini translator did not receive the request context")
		}
		body := w.Body.String()
		if strings.Contains(body, orgKey) {
			t.Error("genai translator stream error event kept the organization credential")
		}
		if !strings.Contains(body, "API key not valid REDACTED") {
			t.Errorf("genai translator stream error event missing redacted message: %s", body)
		}
	})
}
