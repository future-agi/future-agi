package server

import (
	"context"
	"io"
	"net/http"
	"strings"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
	"github.com/futureagi/agentcc-gateway/internal/providers"
	"github.com/futureagi/agentcc-gateway/internal/providers/common"
)

// A streamed GenAI answer (streamGenerateContent, alt=sse) whose provider
// fails with a plain transport error naming a keyed URL never carries the
// key, whether the failure comes before the stream opens (a JSON error body)
// or after it has (an error chunk in the stream), and whether the answer is
// translated from a canonical provider or passed through from a native Gemini
// one. Each keeps the diagnosis (the host) but the error chunk of a native
// stream that fails to read after it opened: that chunk names the kind of
// failure only (relayStreamReadError), and the operator log records the read
// error with its credentials removed. The fixtures are those of
// translated_error_redaction_test.go.

// Model the native Gemini fixture serves.
const redactionGenAINativeModel = "gemini-3-flash-preview"

// midStreamFailingGenAICanonical is a canonical provider whose stream sends one
// chunk of model output, so the stream opens, then fails with err.
type midStreamFailingGenAICanonical struct{ unreachableProvider }

func (p midStreamFailingGenAICanonical) StreamChatCompletion(ctx context.Context, _ *models.ChatCompletionRequest) (<-chan models.StreamChunk, <-chan error) {
	chunks := make(chan models.StreamChunk)
	errs := make(chan error, 1)
	go func() {
		// As the adapters do: the error is queued before chunks closes.
		defer close(chunks)
		defer close(errs)
		text := "partial answer"
		select {
		case chunks <- models.StreamChunk{
			ID: "chatcmpl-redaction", Object: "chat.completion.chunk", Model: redactionTranslatedModel,
			Choices: []models.StreamChoice{{Delta: models.Delta{Role: "assistant", Content: &text}}},
		}:
		case <-ctx.Done():
			return
		}
		errs <- p.err
	}()
	return chunks, errs
}

// failingGenAIStream is a native GenAI stream that sends one chunk and then
// fails to read with err.
type failingGenAIStream struct {
	first []byte
	err   error
}

func (s *failingGenAIStream) Read(p []byte) (int, error) {
	if len(s.first) > 0 {
		n := copy(p, s.first)
		s.first = s.first[n:]
		return n, nil
	}
	return 0, s.err
}
func (s *failingGenAIStream) Close() error { return nil }

// keyedGenAINativeProvider speaks GenAI natively, so streamGenerateContent
// is passed through to it. With midStream false its stream fails to open;
// otherwise it opens and fails after one chunk.
type keyedGenAINativeProvider struct {
	unreachableProvider
	midStream bool
}

func (p keyedGenAINativeProvider) GenerateContent(context.Context, string, []byte, map[string]string) ([]byte, int, error) {
	return nil, 0, p.err
}
func (p keyedGenAINativeProvider) StreamGenerateContent(context.Context, string, []byte, map[string]string) (io.ReadCloser, int, error) {
	if !p.midStream {
		return nil, 0, p.err
	}
	return &failingGenAIStream{
		first: []byte(`data: {"candidates":[{"content":{"role":"model","parts":[{"text":"partial answer"}]},"index":0}],"modelVersion":"` + redactionGenAINativeModel + `"}` + "\n\n"),
		err:   p.err,
	}, http.StatusOK, nil
}
func (p keyedGenAINativeProvider) GenAICountTokens(context.Context, string, []byte, map[string]string) ([]byte, int, error) {
	return nil, 0, p.err
}
func (p keyedGenAINativeProvider) EmbedContent(context.Context, string, []byte, map[string]string) ([]byte, int, error) {
	return nil, 0, p.err
}

// newGenAIStreamFailureServer is a gateway with no auth whose translated
// model is served by a canonical provider and whose Gemini model by a native
// GenAI one, both failing with err: at the stream's open, or with midStream
// after its first chunk.
func newGenAIStreamFailureServer(t *testing.T, err error, midStream bool) *Server {
	t.Helper()
	cfg := config.DefaultConfig()
	registry, regErr := providers.NewRegistry(cfg)
	if regErr != nil {
		t.Fatalf("creating registry: %v", regErr)
	}
	t.Cleanup(func() { _ = registry.Close() })
	canonical := unreachableProvider{id: "canonical-fixture", err: err}
	var translated providers.Provider = canonical
	if midStream {
		translated = midStreamFailingGenAICanonical{canonical}
	}
	registry.RegisterProvider("canonical-fixture", translated, []string{redactionTranslatedModel})
	registry.RegisterProvider("gemini-fixture",
		keyedGenAINativeProvider{unreachableProvider{id: "gemini-fixture", err: err}, midStream},
		[]string{redactionGenAINativeModel})

	srv := New(cfg, "", registry, pipeline.NewEngine(), nil, nil, nil, nil, testModelDBPtr(), nil, nil)
	srv.ready.Store(true)
	t.Cleanup(func() {
		if srv.asyncWorker != nil {
			srv.asyncWorker.Stop()
		}
	})
	return srv
}

func TestGenAIStreamErrorsRedactTransportCredentials(t *testing.T) {
	failure := keyedTransportFailure()
	// The error chunk a native stream's failed read ends with: the kind of
	// failure common.RelayReadError gives the fixture's error, which is no
	// timeout and none of the kinds told apart, and none of its text.
	kindOnly := "genai stream could not be read: " + common.RelayResponseIncomplete
	// readFailure marks the case whose error chunk names the kind of failure
	// only.
	for _, tc := range []struct {
		name        string
		model       string
		midStream   bool
		readFailure bool
	}{
		{"translated/open", redactionTranslatedModel, false, false},
		{"translated/mid-stream", redactionTranslatedModel, true, false},
		{"native/open", redactionGenAINativeModel, false, false},
		{"native/mid-stream", redactionGenAINativeModel, true, true},
	} {
		t.Run(tc.name, func(t *testing.T) {
			srv := newGenAIStreamFailureServer(t, failure, tc.midStream)
			w := dxRequest(srv, http.MethodPost, "/v1beta/models/"+tc.model+":streamGenerateContent?alt=sse",
				`{"contents":[{"role":"user","parts":[{"text":"hi"}]}]}`, nil)
			raw := w.Body.String()
			t.Logf("status=%d content-type=%q body=%s", w.Code, w.Header().Get("Content-Type"), raw)
			if tc.readFailure {
				if strings.Contains(raw, redactionTestKey) {
					t.Errorf("error chunk holds the provider's API key: %s", raw)
				}
				if !strings.Contains(raw, `"message":"`+kindOnly+`"`) {
					t.Errorf("stream = %s, want an error chunk with the message %q", raw, kindOnly)
				}
				if strings.Contains(raw, redactionUpstreamHost) {
					t.Errorf("error chunk names the upstream host %q, want the kind of failure only: %s", redactionUpstreamHost, raw)
				}
			} else if tc.midStream {
				// A translated stream's failed read is answered by the kind of
				// failure (common.ReadError), never the URL it was sent to.
				if strings.Contains(raw, redactionTestKey) {
					t.Errorf("error chunk holds the provider's API key: %s", raw)
				}
				if strings.Contains(raw, redactionUpstreamHost) {
					t.Errorf("error chunk names the upstream host %q: %s", redactionUpstreamHost, raw)
				}
			} else {
				expectRedactedDiagnostic(t, raw)
			}
			for name, values := range w.Header() {
				for _, v := range values {
					if strings.Contains(v, redactionTestKey) {
						t.Errorf("header %s leaks the provider's API key: %s", name, v)
					}
				}
			}
			if !tc.midStream {
				if w.Code < http.StatusBadRequest {
					t.Errorf("status = %d, want an error status for a stream that never opened: %s", w.Code, raw)
				}
				return
			}
			// The stream had opened: the failure is an error chunk after the
			// answer so far.
			if w.Code != http.StatusOK || !strings.HasPrefix(w.Header().Get("Content-Type"), "text/event-stream") {
				t.Errorf("status = %d, content-type = %q, want a 200 event stream", w.Code, w.Header().Get("Content-Type"))
			}
			if !strings.Contains(raw, `data: {"error":`) {
				t.Errorf("stream carries no error chunk: %s", raw)
			}
		})
	}
}
