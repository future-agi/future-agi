package server

// An Assistants run stream that fails ends with an error event in the
// Assistants stream format (event: error, an error object as its data), the
// one the OpenAI SDKs raise on, and the error is recorded so the request is
// logged as the failure it was. The relay reads the stream event by event,
// bounded at streaming.MaxEventBytes, and never forwards an event the failure
// cut off (ported from cd292323).

import (
	"context"
	"encoding/json"
	"errors"
	"io"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/auth"
	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
	authplugin "github.com/futureagi/agentcc-gateway/internal/plugins/auth"
	"github.com/futureagi/agentcc-gateway/internal/providers"
	"github.com/futureagi/agentcc-gateway/internal/streaming"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

const (
	b3AsstOrg         = "org-b3-asst-stream"
	b3AsstKey         = "sk-b3-asst-stream"
	b3AsstRunQueued   = `{"id":"run_b3","object":"thread.run","status":"queued","model":"gpt-4o","usage":null}`
	b3AsstRunDone     = `{"id":"run_b3","object":"thread.run","status":"completed","model":"gpt-4o","usage":{"prompt_tokens":10,"completion_tokens":5,"total_tokens":15}}`
	b3AsstRunCreated  = "event: thread.run.created\ndata: " + b3AsstRunQueued + "\n\n"
	b3AsstRunFinished = "event: thread.run.completed\ndata: " + b3AsstRunDone + "\n\nevent: done\ndata: [DONE]\n\n"
)

// b3AsstStreamOutcome is what the response plugins saw of one request.
type b3AsstStreamOutcome struct {
	errors []error
	tokens int
	runID  string
}

// b3AsstOutcomeRecorder records, for every request, the errors and the charge the
// response plugins see.
type b3AsstOutcomeRecorder struct {
	mu       sync.Mutex
	outcomes []b3AsstStreamOutcome
}

func (*b3AsstOutcomeRecorder) Name() string  { return "b3_asst_outcome" }
func (*b3AsstOutcomeRecorder) Priority() int { return 1000 }
func (*b3AsstOutcomeRecorder) ProcessRequest(context.Context, *models.RequestContext) pipeline.PluginResult {
	return pipeline.ResultContinue()
}
func (p *b3AsstOutcomeRecorder) ProcessResponse(_ context.Context, rc *models.RequestContext) pipeline.PluginResult {
	out := b3AsstStreamOutcome{errors: append([]error(nil), rc.Errors...), runID: rc.Metadata["run_id"]}
	if rc.Response != nil && rc.Response.Usage != nil {
		out.tokens = rc.Response.Usage.TotalTokens
	}
	p.mu.Lock()
	p.outcomes = append(p.outcomes, out)
	p.mu.Unlock()
	return pipeline.ResultContinue()
}

func (p *b3AsstOutcomeRecorder) only(t *testing.T) b3AsstStreamOutcome {
	t.Helper()
	p.mu.Lock()
	defer p.mu.Unlock()
	if len(p.outcomes) != 1 {
		t.Fatalf("response plugins ran %d times, want once", len(p.outcomes))
	}
	return p.outcomes[0]
}

// b3AsstStreamGateway serves one key of an org with its own OpenAI key, whose
// run streams stream writes. The pipeline is auth and the recorder.
func b3AsstStreamGateway(t *testing.T, stream func(w http.ResponseWriter, r *http.Request)) (*Server, *b3AsstOutcomeRecorder) {
	t.Helper()
	up := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		io.Copy(io.Discard, r.Body)
		w.Header().Set("Content-Type", "text/event-stream")
		w.WriteHeader(http.StatusOK)
		stream(w, r)
	}))
	t.Cleanup(up.Close)
	cfg := config.DefaultConfig()
	cfg.Auth.Enabled = true
	cfg.Auth.Keys = []config.AuthKeyConfig{{
		Name: "b3-asst", Key: b3AsstKey, Owner: "t", KeyType: "byok",
		Metadata: map[string]string{"org_id": b3AsstOrg},
	}}
	off := false
	cfg.Providers["openai"] = config.ProviderConfig{
		BaseURL: up.URL, APIKey: "config-file-key", APIFormat: "openai",
		Models: []string{"gpt-4o"}, AutoDiscover: &off,
	}
	registry, err := providers.NewRegistry(cfg)
	if err != nil {
		t.Fatalf("registry: %v", err)
	}
	tenants := tenant.NewStore()
	tenants.Set(b3AsstOrg, &tenant.OrgConfig{Providers: map[string]*tenant.ProviderConfig{
		"openai": {APIKey: "org-key", Enabled: true, Models: []string{"gpt-4o"}},
	}})
	ks := auth.NewKeyStore(cfg.Auth)
	recorder := &b3AsstOutcomeRecorder{}
	engine := pipeline.NewEngine(authplugin.New(ks, true), recorder)
	srv := New(cfg, "", registry, engine, ks, nil, nil, nil, testModelDBPtr(), tenants, nil)
	releaseTestServer(t, srv)
	srv.ready.Store(true)
	return srv, recorder
}

// b3AsstRunStream starts a streamed run and returns the gateway's answer.
func b3AsstRunStream(t *testing.T, srv *Server, headers map[string]string) *httptest.ResponseRecorder {
	t.Helper()
	req := httptest.NewRequest(http.MethodPost, "/v1/threads/thread_b3/runs", strings.NewReader(`{"assistant_id":"asst_b3","stream":true}`))
	req.Header.Set("Content-Type", "application/json")
	req.Header.Set("Authorization", "Bearer "+b3AsstKey)
	for k, v := range headers {
		req.Header.Set(k, v)
	}
	w := httptest.NewRecorder()
	srv.httpServer.Handler.ServeHTTP(w, req)
	return w
}

// b3AsstSSEFrame is one event as a client's SSE parser sees it.
type b3AsstSSEFrame struct {
	event, data string
}

// b3AsstSSEFrames parses a stream the way a client does: an event ends at a blank
// line, and one the stream ends inside is dropped.
func b3AsstSSEFrames(body string) []b3AsstSSEFrame {
	var frames []b3AsstSSEFrame
	var cur b3AsstSSEFrame
	var lines []string
	for _, line := range strings.SplitAfter(body, "\n") {
		if !strings.HasSuffix(line, "\n") {
			break // unterminated: the stream ended inside it
		}
		line = strings.TrimRight(line, "\r\n")
		if line == "" {
			if len(lines) > 0 {
				frames = append(frames, cur)
			}
			cur, lines = b3AsstSSEFrame{}, nil
			continue
		}
		lines = append(lines, line)
		if v, ok := strings.CutPrefix(line, "event:"); ok {
			cur.event = strings.TrimPrefix(v, " ")
		}
		if v, ok := strings.CutPrefix(line, "data:"); ok {
			if cur.data != "" {
				cur.data += "\n"
			}
			cur.data += strings.TrimPrefix(v, " ")
		}
	}
	return frames
}

// b3AsstStreamError is the error a run stream ended with: its last event must be
// an "event: error" whose data is an error object, whole and parseable, and
// the stream must end right after it.
func b3AsstStreamError(t *testing.T, body string) (code, message string) {
	t.Helper()
	if !strings.HasSuffix(body, "\n\n") {
		t.Fatalf("stream did not end on a whole event:\n%.2000s", body)
	}
	frames := b3AsstSSEFrames(body)
	if len(frames) == 0 {
		t.Fatalf("no events in the stream:\n%.2000s", body)
	}
	last := frames[len(frames)-1]
	if last.event != "error" {
		t.Fatalf("stream did not end with an error event; last event %q:\n%.2000s", last.event, body)
	}
	var payload struct {
		Error struct {
			Type    string `json:"type"`
			Code    string `json:"code"`
			Message string `json:"message"`
		} `json:"error"`
	}
	if err := json.Unmarshal([]byte(last.data), &payload); err != nil || payload.Error.Message == "" {
		t.Fatalf("error event's data is not an error object: %q (%v)", last.data, err)
	}
	return payload.Error.Code, payload.Error.Message
}

// b3AsstRecordedError is the error the request is logged with, which must be
// status's.
func b3AsstRecordedError(t *testing.T, out b3AsstStreamOutcome, status int) *models.APIError {
	t.Helper()
	if len(out.errors) == 0 {
		t.Fatalf("no error recorded: the request would be logged as a success")
	}
	var apiErr *models.APIError
	if !errors.As(out.errors[len(out.errors)-1], &apiErr) {
		t.Fatalf("recorded error %v is not an API error", out.errors[len(out.errors)-1])
	}
	if apiErr.Status != status {
		t.Errorf("recorded error status = %d, want %d (%v)", apiErr.Status, status, apiErr)
	}
	return apiErr
}

// A run stream that reaches its deadline ends with an error event, as every
// other stream does (public TestAssistantsRunStreamAtDeadlineEndsWithAnError).
func TestB3AssistantsRunStreamAtDeadlineEndsWithAnError(t *testing.T) {
	srv, recorder := b3AsstStreamGateway(t, func(w http.ResponseWriter, r *http.Request) {
		io.WriteString(w, b3AsstRunCreated)
		w.(http.Flusher).Flush()
		<-r.Context().Done()
	})

	w := b3AsstRunStream(t, srv, map[string]string{"x-agentcc-timeout": "300ms"})
	body := w.Body.String()

	if w.Code != http.StatusOK {
		t.Fatalf("status = %d, want the stream's 200: %s", w.Code, body)
	}
	frames := b3AsstSSEFrames(body)
	if len(frames) == 0 || frames[len(frames)-1].event != "error" {
		t.Fatalf("stream did not end with an error event:\n%s", body)
	}
	if frames[0].event != "thread.run.created" {
		t.Errorf("first event = %q, want the relayed thread.run.created", frames[0].event)
	}
	code, message := b3AsstStreamError(t, body)
	if !strings.Contains(message, "timed out") {
		t.Errorf("error = %q, want a timeout", message)
	}
	if code != models.ErrTypeGatewayTimeout {
		t.Errorf("error code = %q, want %q (streamCutError)", code, models.ErrTypeGatewayTimeout)
	}
	b3AsstRecordedError(t, recorder.only(t), http.StatusGatewayTimeout)
}

// An upstream that fails mid-event ends the run stream with an error event;
// the event it cut off is not forwarded, so it cannot run into the error
// event, and the request is logged as failed.
func TestB3AssistantsRunStreamCutMidEventEndsWithAnError(t *testing.T) {
	const partial = `{"id":"msg_b3","object":"thread.message.delta","delta":{"content":[{"type":"text","text":{"value":"PARTIAL-B3`
	srv, recorder := b3AsstStreamGateway(t, func(w http.ResponseWriter, r *http.Request) {
		io.WriteString(w, b3AsstRunCreated)
		io.WriteString(w, "event: thread.message.delta\ndata: "+partial)
		w.(http.Flusher).Flush()
		// The connection drops without ending the response.
		panic(http.ErrAbortHandler)
	})

	w := b3AsstRunStream(t, srv, nil)
	body := w.Body.String()

	if w.Code != http.StatusOK {
		t.Fatalf("status = %d, want the stream's 200: %s", w.Code, body)
	}
	if strings.Contains(body, "PARTIAL-B3") || strings.Contains(body, "thread.message.delta") {
		t.Errorf("the event the cut ended inside was forwarded:\n%s", body)
	}
	frames := b3AsstSSEFrames(body)
	if len(frames) != 2 || frames[0].event != "thread.run.created" || frames[0].data != b3AsstRunQueued {
		t.Errorf("events = %+v, want the whole thread.run.created, then the error", frames)
	}
	if _, message := b3AsstStreamError(t, body); message == "" {
		t.Error("error event has no message")
	}
	apiErr := b3AsstRecordedError(t, recorder.only(t), http.StatusBadGateway)
	if apiErr.Type != models.ErrTypeUpstream {
		t.Errorf("recorded error type = %q, want %q", apiErr.Type, models.ErrTypeUpstream)
	}
}

// An event over the old 1 MiB line bound, well under MaxEventBytes, is
// relayed whole, and the stream goes on to its end: the run that finishes
// after it is still charged on the stream.
func TestB3AssistantsRunStreamRelaysAnEventOverOneMiBWhole(t *testing.T) {
	bigValue := strings.Repeat("x", 3<<19) // 1.5 MiB on one data line
	big := "event: thread.message.delta\ndata: {\"id\":\"msg_b3\",\"object\":\"thread.message.delta\",\"delta\":{\"content\":[{\"type\":\"text\",\"text\":{\"value\":\"" + bigValue + "\"}}]}}\n\n"
	srv, recorder := b3AsstStreamGateway(t, func(w http.ResponseWriter, r *http.Request) {
		io.WriteString(w, b3AsstRunCreated)
		io.WriteString(w, big)
		io.WriteString(w, b3AsstRunFinished)
	})

	w := b3AsstRunStream(t, srv, nil)
	body := w.Body.String()

	if w.Code != http.StatusOK {
		t.Fatalf("status = %d, want 200", w.Code)
	}
	if want := b3AsstRunCreated + big + b3AsstRunFinished; body != want {
		t.Fatalf("relayed stream (%d bytes) is not the upstream's (%d bytes), byte for byte", len(body), len(want))
	}
	for _, frame := range b3AsstSSEFrames(body) {
		if frame.event == "error" {
			t.Errorf("stream carries an error event: %q", frame.data)
		}
	}
	out := recorder.only(t)
	if len(out.errors) != 0 {
		t.Errorf("errors recorded on a stream that finished: %v", out.errors)
	}
	if out.tokens != 15 || out.runID != "run_b3" {
		t.Errorf("charge = %d tokens on run %q, want the run's 15 on run_b3", out.tokens, out.runID)
	}
}

// An event that outgrows MaxEventBytes ends the run stream with an error
// event, rather than growing the relay's buffer without bound; none of the
// oversized event is forwarded.
func TestB3AssistantsRunStreamEndsAnEventOverMaxEventBytesWithAnError(t *testing.T) {
	srv, recorder := b3AsstStreamGateway(t, func(w http.ResponseWriter, r *http.Request) {
		io.WriteString(w, b3AsstRunCreated)
		io.WriteString(w, "event: thread.message.delta\ndata: \"OVERSIZED-B3")
		chunk := strings.Repeat("y", 1<<20)
		for written := 0; written <= streaming.MaxEventBytes; written += len(chunk) {
			if _, err := io.WriteString(w, chunk); err != nil {
				return // the gateway stopped reading
			}
		}
		io.WriteString(w, "\"\n\n"+b3AsstRunFinished)
	})

	w := b3AsstRunStream(t, srv, nil)
	body := w.Body.String()

	if strings.Contains(body, "OVERSIZED-B3") || strings.Contains(body, "thread.run.completed") {
		t.Errorf("relayed the oversized event or what followed it (%d bytes)", len(body))
	}
	frames := b3AsstSSEFrames(body)
	if len(frames) != 2 || frames[0].event != "thread.run.created" {
		t.Errorf("events = %d, want the thread.run.created, then the error", len(frames))
	}
	if _, message := b3AsstStreamError(t, body); !strings.Contains(message, streaming.ErrEventTooLarge.Error()) {
		t.Errorf("error = %q, want it to say the event was too large", message)
	}
	b3AsstRecordedError(t, recorder.only(t), http.StatusBadGateway)
}

// A run stream that ends cleanly ends as the upstream ended it: no error
// event, nothing recorded, and the run charged on it.
func TestB3AssistantsRunStreamThatFinishesHasNoErrorEvent(t *testing.T) {
	srv, recorder := b3AsstStreamGateway(t, func(w http.ResponseWriter, r *http.Request) {
		io.WriteString(w, b3AsstRunCreated)
		w.(http.Flusher).Flush()
		io.WriteString(w, b3AsstRunFinished)
	})

	w := b3AsstRunStream(t, srv, nil)
	if body := w.Body.String(); body != b3AsstRunCreated+b3AsstRunFinished {
		t.Fatalf("relayed stream = %q, want the upstream's unchanged", body)
	}
	out := recorder.only(t)
	if len(out.errors) != 0 {
		t.Errorf("errors recorded: %v", out.errors)
	}
	if out.tokens != 15 || out.runID != "run_b3" {
		t.Errorf("charge = %d tokens on run %q, want the run's 15 on run_b3", out.tokens, out.runID)
	}
}

// An error event the upstream itself sends is relayed as it came, and the
// request is recorded as failed with the upstream's message, not logged as a
// success (public relayRunStream: case ev.Name == "error").
func TestB3AssistantsUpstreamErrorEventIsRecorded(t *testing.T) {
	const upstreamErr = "event: error\ndata: {\"error\":{\"message\":\"b3 upstream run failure\",\"type\":\"server_error\"}}\n\n"
	srv, recorder := b3AsstStreamGateway(t, func(w http.ResponseWriter, r *http.Request) {
		io.WriteString(w, b3AsstRunCreated)
		w.(http.Flusher).Flush()
		io.WriteString(w, upstreamErr)
	})

	w := b3AsstRunStream(t, srv, nil)
	if body := w.Body.String(); body != b3AsstRunCreated+upstreamErr {
		t.Fatalf("relayed stream = %q, want the upstream's unchanged", body)
	}
	apiErr := b3AsstRecordedError(t, recorder.only(t), http.StatusBadGateway)
	if !strings.Contains(apiErr.Message, "b3 upstream run failure") {
		t.Errorf("recorded error = %q, want the upstream's message", apiErr.Message)
	}
}
