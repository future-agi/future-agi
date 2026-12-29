package server

import (
	"bufio"
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"io"
	"log/slog"
	"net/http"
	"net/url"
	"strings"
	"sync"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
	"github.com/futureagi/agentcc-gateway/internal/providers"
)

// A provider error that ends a stream mid-way is written to the operator's
// log as well as to the client. The client's copy is redacted; the log's
// must be too. These tests drive /v1/messages (stream=true) and the GenAI
// streamGenerateContent route through the real handler, with a provider
// whose stream fails after its first output, and read the log records the
// stream paths write for that failure.

// operatorLogSecret is the distinctive part of the synthetic key the
// failures carry: it must not reach any asserted log record.
const operatorLogSecret = "sk-test-OperatorLogStreamSecret0123456789"

// operatorLogCredentialURL is a URL whose userinfo holds the synthetic key,
// the way a misconfigured base URL or a transport error spells it out.
const operatorLogCredentialURL = "https://user:" + operatorLogSecret + "@example.invalid/v1/chat/completions"

// operatorLogBuffer is a writer that is safe to share with the goroutines a
// stream handler starts.
type operatorLogBuffer struct {
	mu  sync.Mutex
	buf bytes.Buffer
}

func (b *operatorLogBuffer) Write(p []byte) (int, error) {
	b.mu.Lock()
	defer b.mu.Unlock()
	return b.buf.Write(p)
}

// records returns the JSON log records whose message is msg, each as the
// raw line the handler wrote.
func (b *operatorLogBuffer) records(msg string) []string {
	b.mu.Lock()
	defer b.mu.Unlock()
	var out []string
	scanner := bufio.NewScanner(bytes.NewReader(b.buf.Bytes()))
	scanner.Buffer(make([]byte, 0, 64*1024), 4*1024*1024)
	for scanner.Scan() {
		line := scanner.Text()
		var rec struct {
			Msg string `json:"msg"`
		}
		if json.Unmarshal([]byte(line), &rec) == nil && rec.Msg == msg {
			out = append(out, line)
		}
	}
	return out
}

// captureOperatorLog sends the default logger to a buffer until the test
// ends. The tests that use it do not run in parallel: the default logger is
// process-wide.
func captureOperatorLog(t *testing.T) *operatorLogBuffer {
	t.Helper()
	logs := &operatorLogBuffer{}
	previous := slog.Default()
	slog.SetDefault(slog.New(slog.NewJSONHandler(logs, &slog.HandlerOptions{Level: slog.LevelDebug})))
	t.Cleanup(func() { slog.SetDefault(previous) })
	return logs
}

// holdsOperatorLogSecret reports whether text carries the synthetic key in
// raw, JSON-escaped or percent-encoded form.
func holdsOperatorLogSecret(text string) bool {
	escaped, _ := json.Marshal(operatorLogSecret)
	forms := []string{
		operatorLogSecret,
		strings.Trim(string(escaped), `"`),
		url.QueryEscape(operatorLogSecret),
		url.PathEscape(operatorLogSecret),
	}
	for _, form := range forms {
		if strings.Contains(text, form) {
			return true
		}
	}
	return false
}

// operatorLogFailure is a provider failure a stream ends with.
type operatorLogFailure struct {
	id  string
	err func() error
}

// operatorLogFailures are the failures each stream path is driven with: an
// APIError built directly (no redacting constructor) with the key in its
// message; one whose message already holds the redaction placeholder and
// whose code carries the key; and a plain error whose text carries it.
func operatorLogFailures() []operatorLogFailure {
	return []operatorLogFailure{
		{"api error with a credential url in its message", func() error {
			return &models.APIError{
				Status:  http.StatusBadGateway,
				Type:    models.ErrTypeServer,
				Code:    "provider_error",
				Message: "upstream call to " + operatorLogCredentialURL + " failed",
			}
		}},
		{"api error with a redacted message and a credential in its code", func() error {
			return &models.APIError{
				Status:  http.StatusBadGateway,
				Type:    models.ErrTypeServer,
				Code:    operatorLogCredentialURL,
				Message: "upstream call to https://user:REDACTED@example.invalid failed: REDACTED",
			}
		}},
		{"plain error with a credential url in its text", func() error {
			return errors.New("stream read from " + operatorLogCredentialURL + " reset by peer")
		}},
	}
}

// midStreamFailingAnthropicNative speaks Anthropic natively; its stream
// sends message_start, then fails to read with err.
type midStreamFailingAnthropicNative struct{ unreachableAnthropicProvider }

func (p midStreamFailingAnthropicNative) StreamAnthropicMessage(context.Context, []byte, map[string]string) (io.ReadCloser, int, error) {
	return &failingGenAIStream{
		first: []byte("event: message_start\ndata: {\"type\":\"message_start\",\"message\":{\"id\":\"msg_log\",\"type\":\"message\",\"role\":\"assistant\",\"model\":\"" + redactionNativeModel + "\",\"content\":[],\"usage\":{\"input_tokens\":1,\"output_tokens\":0}}}\n\n"),
		err:   p.err,
	}, http.StatusOK, nil
}

// newOperatorLogStreamServer is a gateway with no auth whose translated
// model is served by a canonical provider that fails mid-stream with err,
// on either dialect, and whose native Anthropic and Gemini models by native
// providers whose streams fail to read with err after their first event.
func newOperatorLogStreamServer(t *testing.T, err error) *Server {
	t.Helper()
	cfg := config.DefaultConfig()
	registry, regErr := providers.NewRegistry(cfg)
	if regErr != nil {
		t.Fatalf("creating registry: %v", regErr)
	}
	t.Cleanup(func() { _ = registry.Close() })
	registry.RegisterProvider("canonical-fixture",
		midStreamFailingProvider{unreachableProvider{id: "canonical-fixture", err: err}},
		[]string{redactionTranslatedModel})
	registry.RegisterProvider("anthropic-fixture",
		midStreamFailingAnthropicNative{unreachableAnthropicProvider{unreachableProvider{id: "anthropic-fixture", err: err}}},
		[]string{redactionNativeModel})
	registry.RegisterProvider("gemini-fixture",
		keyedGenAINativeProvider{unreachableProvider{id: "gemini-fixture", err: err}, true},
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

// operatorLogRoute is a streaming request and the log record its stream
// path writes for the provider's failure.
type operatorLogRoute struct {
	name    string
	path    string
	body    string
	headers map[string]string
	record  string
}

var operatorLogRoutes = []operatorLogRoute{
	{
		name:    "messages translated",
		path:    "/v1/messages",
		body:    `{"model":"` + redactionTranslatedModel + `","max_tokens":16,"stream":true,"messages":[{"role":"user","content":"hi"}]}`,
		headers: map[string]string{"anthropic-version": "2023-06-01"},
		record:  "provider stream error",
	},
	{
		name:   "genai translated",
		path:   "/v1beta/models/" + redactionTranslatedModel + ":streamGenerateContent?alt=sse",
		body:   `{"contents":[{"role":"user","parts":[{"text":"hi"}]}]}`,
		record: "provider stream error",
	},
	{
		name:    "messages native",
		path:    "/v1/messages",
		body:    `{"model":"` + redactionNativeModel + `","max_tokens":16,"stream":true,"messages":[{"role":"user","content":"hi"}]}`,
		headers: map[string]string{"anthropic-version": "2023-06-01"},
		record:  "error reading anthropic stream",
	},
	{
		name:   "genai native",
		path:   "/v1beta/models/" + redactionGenAINativeModel + ":streamGenerateContent?alt=sse",
		body:   `{"contents":[{"role":"user","parts":[{"text":"hi"}]}]}`,
		record: "error reading genai stream",
	},
}

func TestStreamProviderErrorOperatorLogCarriesNoCredential(t *testing.T) {
	// Fixture check: the shared redactor removes the key from each failure's
	// text, so a log that went through it cannot carry it.
	for _, failure := range operatorLogFailures() {
		if !holdsOperatorLogSecret(failure.err().Error()) {
			t.Fatalf("%s: fixture carries no key", failure.id)
		}
		if holdsOperatorLogSecret(models.RedactCredentials(failure.err().Error())) {
			t.Fatalf("%s: fixture not redactable", failure.id)
		}
	}

	for _, route := range operatorLogRoutes {
		for _, failure := range operatorLogFailures() {
			id := route.name + ": " + failure.id
			t.Run(id, func(t *testing.T) {
				logs := captureOperatorLog(t)
				srv := newOperatorLogStreamServer(t, failure.err())
				w := dxRequest(srv, http.MethodPost, route.path, route.body, route.headers)
				if w.Code != http.StatusOK {
					t.Fatalf("%s: stream did not open (status %d)", id, w.Code)
				}
				records := logs.records(route.record)
				if len(records) == 0 {
					t.Fatalf("%s: no %q log record", id, route.record)
				}
				for _, rec := range records {
					if holdsOperatorLogSecret(rec) {
						t.Errorf("%s: LEAK", id)
						return
					}
				}
				t.Logf("%s: OK", id)
			})
		}
	}
}

// A provider failure with no credential in it is logged as it was: the
// redaction does not cost the operator the diagnosis.
func TestStreamProviderErrorOperatorLogKeepsAPlainError(t *testing.T) {
	const diagnosis = "upstream reset the stream after 3 chunks"
	for _, route := range operatorLogRoutes {
		id := route.name + ": plain error"
		t.Run(id, func(t *testing.T) {
			logs := captureOperatorLog(t)
			srv := newOperatorLogStreamServer(t, errors.New(diagnosis))
			w := dxRequest(srv, http.MethodPost, route.path, route.body, route.headers)
			if w.Code != http.StatusOK {
				t.Fatalf("%s: stream did not open (status %d)", id, w.Code)
			}
			records := logs.records(route.record)
			if len(records) == 0 {
				t.Fatalf("%s: no %q log record", id, route.record)
			}
			for _, rec := range records {
				if !strings.Contains(rec, diagnosis) {
					t.Errorf("%s: log record lost the error text", id)
				}
			}
		})
	}
}
