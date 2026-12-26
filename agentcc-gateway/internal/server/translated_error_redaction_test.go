package server

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net/http"
	"net/url"
	"strings"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
	"github.com/futureagi/agentcc-gateway/internal/providers"
)

// A provider that could not be reached fails with a plain transport error,
// not an APIError, and Go's *url.Error spells out the URL it was posting to.
// Google's API takes its key in the query string, so that URL carries the
// gateway's credential. Whichever dialect the client speaks, the error body
// the gateway answers with must keep the diagnosis (the host it failed to
// reach) and never the key.

// redactionTestKey has the shape of a real Google API key; it is the form
// models.RedactCredentials' own tests use.
const redactionTestKey = "AIzaSyD-ThisIsTheShapeOfARealGoogleKey_123456"

// redactionUpstreamHost is the host the failed call was made to: the
// diagnostic the client still needs.
const redactionUpstreamHost = "generativelanguage.googleapis.com"

// keyedTransportFailure is the error net/http returns when the dial to a
// keyed Google URL is refused, wrapped as an adapter wraps it.
func keyedTransportFailure() error {
	return fmt.Errorf("sending request: %w", &url.Error{
		Op:  "Post",
		URL: "https://" + redactionUpstreamHost + "/v1beta/models/gemini-3-flash-preview:generateContent?key=" + redactionTestKey,
		Err: errors.New("connection refused"),
	})
}

// unreachableProvider is a canonical (OpenAI-shaped) provider whose every
// call fails with err before any answer, so /v1/messages and the GenAI
// route both reach it through translation.
type unreachableProvider struct {
	id  string
	err error
}

func (p unreachableProvider) ID() string { return p.id }
func (p unreachableProvider) ChatCompletion(context.Context, *models.ChatCompletionRequest) (*models.ChatCompletionResponse, error) {
	return nil, p.err
}
func (p unreachableProvider) StreamChatCompletion(context.Context, *models.ChatCompletionRequest) (<-chan models.StreamChunk, <-chan error) {
	chunks := make(chan models.StreamChunk)
	close(chunks)
	errs := make(chan error, 1)
	errs <- p.err
	close(errs)
	return chunks, errs
}
func (unreachableProvider) ListModels(context.Context) ([]models.ModelObject, error) { return nil, nil }
func (unreachableProvider) Close() error                                             { return nil }

// unreachableAnthropicProvider speaks Anthropic natively, so /v1/messages
// passes the body through to it and answers its failure with the
// anthropicfmt writer instead of the translator.
type unreachableAnthropicProvider struct{ unreachableProvider }

func (p unreachableAnthropicProvider) CreateAnthropicMessage(context.Context, []byte, map[string]string) ([]byte, int, http.Header, error) {
	return nil, 0, nil, p.err
}
func (p unreachableAnthropicProvider) CountAnthropicTokens(context.Context, []byte, map[string]string) ([]byte, int, http.Header, error) {
	return nil, 0, nil, p.err
}
func (p unreachableAnthropicProvider) StreamAnthropicMessage(context.Context, []byte, map[string]string) (io.ReadCloser, int, error) {
	return nil, 0, p.err
}

// Models each fixture provider serves.
const (
	redactionTranslatedModel = "gpt-5.5"
	redactionNativeModel     = "claude-haiku-4-5"
)

// newUnreachableProviderServer is a gateway with no auth whose translated
// model is served by a canonical provider and whose native model by an
// Anthropic-native one, both failing with err.
func newUnreachableProviderServer(t *testing.T, err error) *Server {
	t.Helper()
	cfg := config.DefaultConfig()
	registry, regErr := providers.NewRegistry(cfg)
	if regErr != nil {
		t.Fatalf("creating registry: %v", regErr)
	}
	t.Cleanup(func() { _ = registry.Close() })
	registry.RegisterProvider("canonical-fixture", unreachableProvider{id: "canonical-fixture", err: err}, []string{redactionTranslatedModel})
	registry.RegisterProvider("anthropic-fixture", unreachableAnthropicProvider{unreachableProvider{id: "anthropic-fixture", err: err}}, []string{redactionNativeModel})

	srv := New(cfg, "", registry, pipeline.NewEngine(), nil, nil, nil, nil, testModelDBPtr(), nil, nil)
	srv.ready.Store(true)
	t.Cleanup(func() {
		if srv.asyncWorker != nil {
			srv.asyncWorker.Stop()
		}
	})
	return srv
}

// expectRedactedDiagnostic fails if body carries the key, or lost the host
// that says where the call failed.
func expectRedactedDiagnostic(t *testing.T, body string) {
	t.Helper()
	if strings.Contains(body, redactionTestKey) {
		t.Errorf("error body leaks the provider's API key: %s", body)
	}
	if !strings.Contains(body, redactionUpstreamHost) {
		t.Errorf("error body lost the upstream host %q: %s", redactionUpstreamHost, body)
	}
}

func TestTranslatedErrorBodiesRedactTransportCredentials(t *testing.T) {
	failure := keyedTransportFailure()
	// What every dialect's body should say: the transport error, its key
	// replaced.
	wantMessage := models.RedactCredentials(failure.Error())
	if strings.Contains(wantMessage, redactionTestKey) || !strings.Contains(wantMessage, redactionUpstreamHost) {
		t.Fatalf("fixture: RedactCredentials(%q) = %q", failure.Error(), wantMessage)
	}

	// The canonical provider's plain error survives the attempt executor and
	// providerFailure unchanged (it is no APIError, so nothing attributes
	// it), so handleAnthropicNonStreamViaCanonical answers it through
	// translator.ErrorFromCanonical as a 502 server_error carrying
	// err.Error(): api_error in Anthropic's dialect, without a code.
	t.Run("anthropic translated", func(t *testing.T) {
		srv := newUnreachableProviderServer(t, failure)
		w := dxRequest(srv, http.MethodPost, "/v1/messages",
			`{"model":"`+redactionTranslatedModel+`","max_tokens":16,"messages":[{"role":"user","content":"hi"}]}`,
			map[string]string{"anthropic-version": "2023-06-01"})
		raw := w.Body.String()
		expectRedactedDiagnostic(t, raw)
		if w.Code != http.StatusBadGateway {
			t.Errorf("status = %d, want 502: %s", w.Code, raw)
		}
		// decodeAnthropicError (handlers_anthropic_timeout_test.go) checks
		// the envelope's type.
		body := decodeAnthropicError(t, raw)
		if body.Error.Type != "api_error" || body.Error.Code != nil || body.Error.Message != wantMessage {
			t.Errorf("body = %s, want a 502 api_error without a code, with message %q", raw, wantMessage)
		}
	})

	// The GenAI route runs the provider through the pipeline itself, so the
	// same plain error reaches handleGenAINonStreamViaCanonical's non-APIError
	// branch: Google's envelope, a 502 typed INTERNAL.
	t.Run("genai translated", func(t *testing.T) {
		srv := newUnreachableProviderServer(t, failure)
		w := dxRequest(srv, http.MethodPost, "/v1beta/models/"+redactionTranslatedModel+":generateContent",
			`{"contents":[{"role":"user","parts":[{"text":"hi"}]}]}`, nil)
		raw := w.Body.String()
		expectRedactedDiagnostic(t, raw)
		if w.Code != http.StatusBadGateway {
			t.Errorf("status = %d, want 502: %s", w.Code, raw)
		}
		var body struct {
			Error struct {
				Code    int    `json:"code"`
				Message string `json:"message"`
				Status  string `json:"status"`
			} `json:"error"`
		}
		if err := json.Unmarshal([]byte(raw), &body); err != nil {
			t.Fatalf("decoding GenAI error %s: %v", raw, err)
		}
		if body.Error.Code != http.StatusBadGateway || body.Error.Status != "INTERNAL" || body.Error.Message != wantMessage {
			t.Errorf("body = %s, want a 502 INTERNAL with message %q", raw, wantMessage)
		}
	})

	// A native Anthropic provider's call fails the same way, but its answer
	// is written by writeAnthropicErrorFromError: a plain error goes to
	// anthropicfmt.WriteError as a 500 api_error.
	t.Run("anthropic native", func(t *testing.T) {
		srv := newUnreachableProviderServer(t, failure)
		w := dxRequest(srv, http.MethodPost, "/v1/messages",
			`{"model":"`+redactionNativeModel+`","max_tokens":16,"messages":[{"role":"user","content":"hi"}]}`,
			map[string]string{"anthropic-version": "2023-06-01"})
		raw := w.Body.String()
		expectRedactedDiagnostic(t, raw)
		if w.Code != http.StatusInternalServerError {
			t.Errorf("status = %d, want 500: %s", w.Code, raw)
		}
		body := decodeAnthropicError(t, raw)
		if body.Error.Type != "api_error" || body.Error.Message != wantMessage {
			t.Errorf("body = %s, want a 500 api_error with message %q", raw, wantMessage)
		}
	})
}
