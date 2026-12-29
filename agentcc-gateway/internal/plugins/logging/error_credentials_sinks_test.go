package logging

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"log/slog"
	"net/url"
	"strings"
	"sync"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/models"
)

// lockedBuffer is a log destination the emitter's worker and the test can
// share.
type lockedBuffer struct {
	mu  sync.Mutex
	buf bytes.Buffer
}

func (b *lockedBuffer) Write(p []byte) (int, error) {
	b.mu.Lock()
	defer b.mu.Unlock()
	return b.buf.Write(p)
}

func (b *lockedBuffer) lines() []string {
	b.mu.Lock()
	defer b.mu.Unlock()
	return strings.Split(strings.TrimSpace(b.buf.String()), "\n")
}

// errorSinks is what each sink of the logging plugin recorded for one
// request: the request-log entry posted to the log webhook, the trace record
// handed to the emitter, and the emitter's request.trace log line, each as
// JSON.
type errorSinks struct {
	requestLog map[string]any
	requestRaw []byte
	trace      TraceRecord
	traceRaw   []byte
	slogLine   map[string]any
	slogRaw    []byte
}

// sinksFor runs rc through the plugin's ProcessResponse, the hook the
// pipeline calls after a request, and collects what each sink recorded.
func sinksFor(t *testing.T, id string, rc *models.RequestContext) (errorSinks, bool) {
	t.Helper()
	var s errorSinks

	logs := &lockedBuffer{}
	prev := slog.Default()
	slog.SetDefault(slog.New(slog.NewJSONHandler(logs, nil)))
	defer slog.SetDefault(prev)

	cfg := config.RequestLoggingConfig{Enabled: true, BufferSize: 4, Workers: 1}
	p := New(cfg, nil)
	// The plugin's own emitter is swapped for one with no worker yet, so
	// the trace record it is handed can be read before the worker writes it.
	p.emitter.Close()
	emitter := &TraceEmitter{ch: make(chan TraceRecord, 1), cfg: cfg}
	p.emitter = emitter

	wh := newBatchRecorder(t)
	f := NewLogFlusher(wh.URL, "", time.Hour, 100)
	p.SetFlusher(f)

	p.ProcessResponse(context.Background(), rc)

	select {
	case s.trace = <-emitter.ch:
	default:
		t.Errorf("%s: no trace record emitted", id)
		return s, false
	}
	s.traceRaw, _ = json.Marshal(s.trace)

	// The emitter's own worker writes the request.trace line.
	emitter.ch <- s.trace
	emitter.wg.Add(1)
	go emitter.worker()
	emitter.Close()

	f.flush()
	batches := wh.all()
	if len(batches) != 1 || len(batches[0]) != 1 {
		t.Errorf("%s: request log batches not one entry", id)
		return s, false
	}
	s.requestLog = batches[0][0]
	s.requestRaw, _ = json.Marshal(s.requestLog)

	for _, line := range logs.lines() {
		var m map[string]any
		if json.Unmarshal([]byte(line), &m) == nil && m["msg"] == "request.trace" {
			s.slogLine, s.slogRaw = m, []byte(line)
		}
	}
	if s.slogLine == nil {
		t.Errorf("%s: no request.trace line", id)
		return s, false
	}
	return s, true
}

// holdsSecret reports whether out holds body as written, JSON-escaped or
// percent-encoded.
func holdsSecret(out []byte, body string) bool {
	escaped, _ := json.Marshal(body)
	forms := []string{body, strings.Trim(string(escaped), `"`), url.QueryEscape(body), url.PathEscape(body)}
	for _, f := range forms {
		if bytes.Contains(out, []byte(f)) {
			return true
		}
	}
	return false
}

func erroredRequest(id string, err error) *models.RequestContext {
	rc := models.AcquireRequestContext()
	rc.RequestID = "req_" + id
	rc.StartTime = time.Now()
	rc.Model = "claude-sonnet"
	rc.Provider = "anthropic"
	rc.Privacy.ContentMode = models.ContentModeFull
	rc.AddError(err)
	return rc
}

// A provider error's code and message, and a plain error's text, reach the
// request log, the trace record and the request.trace line with every
// credential in a URL replaced, whatever else the error already says.
func TestErrorCredentialsNeverReachTheLogSinks(t *testing.T) {
	secretBody := "Zq7Planted" + "CredBody91"
	secret := "sk-test-" + secretBody
	credURL := "https://svc:" + secret + "@example.invalid/v1/messages?api_key=" + secret

	cases := []struct {
		id  string
		err error
	}{
		{"code_holds_credential_url", &models.APIError{
			Status: 400, Type: models.ErrTypeUpstream, ProviderStatus: 400,
			Code: credURL, Message: "the provider refused the request",
		}},
		{"redacted_message_and_credential_code", &models.APIError{
			Status: 401, Type: models.ErrTypeUpstream, ProviderStatus: 401,
			Code:    "provider_401 " + credURL,
			Message: "upstream refused https://example.invalid/v1?key=REDACTED",
		}},
		{"message_holds_credential_url", &models.APIError{
			Status: 502, Type: models.ErrTypeUpstream, ProviderStatus: 502,
			Code: "provider_502", Message: "Post " + credURL + ": bad gateway",
		}},
		{"plain_error_holds_credential_url", fmt.Errorf("dial failed: %w",
			&url.Error{Op: "Post", URL: credURL, Err: errors.New("connection refused")})},
	}
	for _, tc := range cases {
		t.Run(tc.id, func(t *testing.T) {
			rc := erroredRequest(tc.id, tc.err)
			defer rc.Release()
			s, ok := sinksFor(t, tc.id, rc)
			if !ok {
				return
			}
			for sink, out := range map[string][]byte{
				"request_log": s.requestRaw, "trace_record": s.traceRaw, "request_trace_line": s.slogRaw,
			} {
				if holdsSecret(out, secretBody) {
					t.Errorf("%s/%s: LEAK", tc.id, sink)
				} else {
					t.Logf("%s/%s: OK", tc.id, sink)
				}
			}
		})
	}
}

// A message that already holds the placeholder keeps it, and the error
// still reaches every sink.
func TestRedactedPlaceholderMessageKeptInTheLogSinks(t *testing.T) {
	const id = "redacted_message_kept"
	msg := "upstream refused https://example.invalid/v1?key=REDACTED"
	rc := erroredRequest(id, &models.APIError{
		Status: 401, Type: models.ErrTypeUpstream, ProviderStatus: 401,
		Code: "provider_401", Message: msg,
	})
	defer rc.Release()
	s, ok := sinksFor(t, id, rc)
	if !ok {
		return
	}
	if s.trace.ErrorMessage != msg || s.requestLog["error_message"] != msg || s.slogLine["error_message"] != msg {
		t.Errorf("%s: message changed", id)
	}
}

// A plain provider code and message reach every sink as they are.
func TestPlainErrorCodeUnchangedInTheLogSinks(t *testing.T) {
	const id = "plain_code_unchanged"
	msg := "rate limited, retry later"
	rc := erroredRequest(id, &models.APIError{
		Status: 429, Type: models.ErrTypeRateLimit, ProviderStatus: 429,
		Code: "provider_429", Message: msg,
	})
	defer rc.Release()
	s, ok := sinksFor(t, id, rc)
	if !ok {
		return
	}
	if s.trace.ErrorCode != "provider_429" || s.requestLog["error_code"] != "provider_429" || s.slogLine["error_code"] != "provider_429" {
		t.Errorf("%s: code changed", id)
	}
	if s.trace.ErrorMessage != msg || s.requestLog["error_message"] != msg || s.slogLine["error_message"] != msg {
		t.Errorf("%s: message changed", id)
	}
}

// The late cost of a request has a request.trace line of its own, the only one
// with the tokens. It is marked, and it has no latency: the request's line has.
func TestLateCostIsMarkedInTheTraceLine(t *testing.T) {
	for name, settles := range map[string]bool{"the request": false, "its late cost": true} {
		rc := models.AcquireRequestContext()
		rc.RequestID, rc.Model, rc.EndpointType = "req-late", "gpt-4o", "responses"
		rc.StartTime = time.Now().Add(-time.Hour)
		rc.Response = &models.ChatCompletionResponse{Model: "gpt-4o", Usage: &models.Usage{PromptTokens: 1000, CompletionTokens: 500, TotalTokens: 1500}}
		rc.Flags.SettlesRequest = settles
		sinks, ok := sinksFor(t, name, rc)
		rc.Release()
		if !ok {
			continue
		}
		for sink, got := range map[string]map[string]any{"request.trace": sinks.slogLine, "request log": sinks.requestLog} {
			if marked := got["settles_request"] == true; marked != settles || got["total_tokens"] != 1500.0 {
				t.Errorf("%s in the %s: settles_request = %v, total_tokens = %v", name, sink, got["settles_request"], got["total_tokens"])
			}
			if latency, _ := got["latency_ms"].(float64); (latency == 0) != settles {
				t.Errorf("%s in the %s: latency_ms = %v", name, sink, got["latency_ms"])
			}
		}
	}
}
