package server

// The Responses-route tests of public cd292323's stream_end_test.go, on this
// line's stream harness (stream_route_helpers_test.go): a native
// /v1/responses stream that fails ends with an error event the OpenAI SDK
// raises on, and the request is recorded as the failure it was; the relay goes
// event by event, never forwards a cut-off event, and reads the upstream to
// its end; x-agentcc-include-metadata puts the cost on response.completed,
// and without it the stream is the upstream's, byte for byte.

import (
	"bufio"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
	"github.com/futureagi/agentcc-gateway/internal/streaming"
)

var b3ResponsesRoute = streamRoute{"responses", "/v1/responses", `{"model":"gpt-4o","stream":true,"input":"hi"}`}

// b3ResponsesUpstream is the fake upstream's Responses stream.
func b3ResponsesUpstream() streamEndUpstream { return streamEndUpstreams["/responses"] }

// b3SSEFrame is one event as a client's SSE parser sees it.
type b3SSEFrame struct {
	event, data string
}

// b3SSEFrames parses a stream the way a client does: an event ends at a
// blank line, and one the stream ends inside is dropped.
func b3SSEFrames(body string) []b3SSEFrame {
	var frames []b3SSEFrame
	var cur b3SSEFrame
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
			cur, lines = b3SSEFrame{}, nil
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

// b3ResponsesStreamError is the error a Responses stream ended with: its last
// event must be an error event, whole and parseable, with the error object the
// OpenAI SDKs raise on.
func b3ResponsesStreamError(t *testing.T, body string) (code, message string) {
	t.Helper()
	frames := b3SSEFrames(body)
	if len(frames) == 0 {
		t.Fatalf("no events in the stream:\n%s", body)
	}
	last := frames[len(frames)-1]
	var payload struct {
		Type  string `json:"type"`
		Error struct {
			Type    string `json:"type"`
			Code    any    `json:"code"`
			Message string `json:"message"`
		} `json:"error"`
	}
	if err := json.Unmarshal([]byte(last.data), &payload); err != nil || payload.Error.Message == "" {
		t.Fatalf("stream did not end with a readable error event; last event %q %q:\n%s", last.event, last.data, body)
	}
	if last.event != "error" || payload.Type != "error" {
		t.Fatalf("last event is %q type %q, want an error event:\n%s", last.event, payload.Type, body)
	}
	if code, ok := payload.Error.Code.(string); ok && code != "" {
		return code, payload.Error.Message
	}
	return payload.Error.Type, payload.Error.Message
}

// b3AssertResponsesNotFinished fails when a stream that failed tells the
// client it finished, or forwards the event it was cut inside.
func b3AssertResponsesNotFinished(t *testing.T, body string) {
	t.Helper()
	assertNotFinished(t, body)
	for _, frame := range b3SSEFrames(body) {
		if frame.data != "" && !json.Valid([]byte(frame.data)) {
			t.Errorf("a cut-off event was forwarded %q %q:\n%s", frame.event, frame.data, body)
		}
	}
	if strings.Contains(body, `"type":"response.outp"`) || strings.Contains(body, `"status":"comp"`) {
		t.Errorf("the event the cut split reached the client:\n%s", body)
	}
}

// A stream that reaches its deadline has already answered 200, so the error
// has to be inside it. Without one the client reads a cut stream as finished.
func TestB3ResponsesStreamAtDeadlineEndsWithAnErrorEvent(t *testing.T) {
	capture := &capturePlugin{}
	upstream, _ := streamingUpstream(t, upstreamStalls)
	gateway := streamingGateway(t, upstream.URL, capture)

	resp, body := postStream(t, gateway, b3ResponsesRoute, map[string]string{"x-agentcc-timeout": "300ms"})

	if resp.StatusCode != http.StatusOK {
		t.Fatalf("status = %d, want the 200 the stream started with", resp.StatusCode)
	}
	if code, message := b3ResponsesStreamError(t, body); !strings.Contains(message, "timed out") || code != models.ErrTypeGatewayTimeout {
		t.Errorf("error = %s %q, want a gateway timeout", code, message)
	}
	b3AssertResponsesNotFinished(t, body)
	if !strings.HasPrefix(body, b3ResponsesUpstream().head) {
		t.Errorf("what arrived before the deadline was not relayed first:\n%s", body)
	}
	if got := capture.status.Load(); got != http.StatusGatewayTimeout {
		t.Errorf("request recorded as %d, want 504", got)
	}
}

// An upstream that drops the connection is an upstream failure, wherever in
// the stream it happens, and must not be dressed up as a finished stream.
func TestB3ResponsesStreamCutByTheUpstreamEndsWithAnErrorEvent(t *testing.T) {
	cuts := map[string]upstreamEnd{
		"between events":         upstreamDrops,
		"inside an event":        upstreamDropsMidEvent,
		"inside the final event": upstreamDropsInTerminal,
	}
	for cutName, cut := range cuts {
		t.Run(cutName, func(t *testing.T) {
			capture := &capturePlugin{}
			upstream, _ := streamingUpstream(t, cut)
			gateway := streamingGateway(t, upstream.URL, capture)

			_, body := postStream(t, gateway, b3ResponsesRoute, nil)

			b3ResponsesStreamError(t, body)
			b3AssertResponsesNotFinished(t, body)
			if got := capture.status.Load(); got < http.StatusBadGateway {
				t.Errorf("request recorded as %d, want an upstream failure", got)
			}
		})
	}
}

// An error the upstream reports in its own stream reaches the client as the
// upstream sent it, and the request is recorded as the failure it was.
func TestB3ResponsesUpstreamErrorEventIsRecorded(t *testing.T) {
	capture := &capturePlugin{}
	upstream, _ := streamingUpstream(t, upstreamSendsError)
	gateway := streamingGateway(t, upstream.URL, capture)

	_, body := postStream(t, gateway, b3ResponsesRoute, nil)

	if !strings.HasSuffix(body, b3ResponsesUpstream().errorEvent) {
		t.Errorf("upstream error event not relayed as sent:\n%s", body)
	}
	if got := capture.status.Load(); got != http.StatusBadGateway {
		t.Errorf("request recorded as %d, want 502", got)
	}
}

// x-agentcc-include-metadata puts the cost on response.completed, where the
// SDKs keep it as an extra field.
func TestB3ResponsesStreamMetadataOnTheTerminalEvent(t *testing.T) {
	upstream, _ := streamingUpstream(t, upstreamFinishes)
	gateway := streamingGateway(t, upstream.URL, &metadataPostPlugin{})

	_, body := postStream(t, gateway, b3ResponsesRoute, map[string]string{"x-agentcc-include-metadata": "true"})

	var data string
	for _, frame := range b3SSEFrames(body) {
		if frame.event == "response.completed" {
			data = frame.data
		}
	}
	var payload struct {
		Type     string                        `json:"type"`
		Response json.RawMessage               `json:"response"`
		Metadata *models.AgentccStreamMetadata `json:"agentcc_metadata"`
	}
	if err := json.Unmarshal([]byte(data), &payload); err != nil {
		t.Fatalf("terminal event is not JSON: %v\n%s", err, body)
	}
	if payload.Metadata == nil || payload.Metadata.Cost != 0.0045 {
		t.Fatalf("terminal event carries %+v, want agentcc_metadata with cost 0.0045:\n%s", payload.Metadata, body)
	}
	if payload.Type != "response.completed" || !strings.Contains(string(payload.Response), `"usage":{"input_tokens":11`) {
		t.Errorf("terminal event lost its payload:\n%s", body)
	}
	if !strings.HasPrefix(body, b3ResponsesUpstream().head) {
		t.Errorf("the events before the terminal one changed:\n%s", body)
	}
}

// Without the header, the stream goes out as the upstream sent it.
func TestB3ResponsesStreamUnchangedWithoutMetadataHeader(t *testing.T) {
	upstream, _ := streamingUpstream(t, upstreamFinishes)
	gateway := streamingGateway(t, upstream.URL, &metadataPostPlugin{})

	stream := b3ResponsesUpstream()
	_, body := postStream(t, gateway, b3ResponsesRoute, nil)
	if strings.Contains(body, "agentcc_metadata") {
		t.Fatalf("metadata sent without the header:\n%s", body)
	}
	if body != stream.head+stream.tail {
		t.Errorf("relayed stream differs from the upstream's:\n got %q\nwant %q", body, stream.head+stream.tail)
	}
}

// A stream ends when its upstream does, without an error.
func TestB3ResponsesStreamEndsWhenTheUpstreamDoes(t *testing.T) {
	capture := &capturePlugin{}
	upstream, _ := streamingUpstream(t, upstreamFinishes)
	gateway := streamingGateway(t, upstream.URL, capture)

	start := time.Now()
	_, body := postStream(t, gateway, b3ResponsesRoute, map[string]string{"x-agentcc-timeout": "5s"})

	if elapsed := time.Since(start); elapsed > 2*time.Second {
		t.Errorf("stream took %v to end after its upstream finished", elapsed)
	}
	if strings.Contains(body, `"error"`) {
		t.Errorf("a finished stream reported an error:\n%s", body)
	}
	if got := capture.status.Load(); got != http.StatusOK {
		t.Errorf("request recorded as %d, want 200", got)
	}
}

// b3SlowPostPlugin stands in for a post-stage plugin that makes a network call.
type b3SlowPostPlugin struct{}

func (b3SlowPostPlugin) Name() string  { return "b3_slow_post" }
func (b3SlowPostPlugin) Priority() int { return 100 }
func (b3SlowPostPlugin) ProcessRequest(context.Context, *models.RequestContext) pipeline.PluginResult {
	return pipeline.ResultContinue()
}
func (b3SlowPostPlugin) ProcessResponse(context.Context, *models.RequestContext) pipeline.PluginResult {
	time.Sleep(400 * time.Millisecond)
	return pipeline.ResultContinue()
}

// The terminal event waits for the post-plugins only when it carries their
// result. SDK helpers return the final response on that event, so holding it
// for every caller would add the post-plugins' time to every stream.
func TestB3ResponsesTerminalEventWaitsForPostPluginsOnlyForMetadata(t *testing.T) {
	upstream, _ := streamingUpstream(t, upstreamFinishes)
	gateway := streamingGateway(t, upstream.URL, b3SlowPostPlugin{})

	timeToTerminal := func(t *testing.T, headers map[string]string) time.Duration {
		start := time.Now()
		resp, err := http.DefaultClient.Do(streamRequest(t, gateway, b3ResponsesRoute, headers))
		if err != nil {
			t.Fatal(err)
		}
		defer resp.Body.Close()
		reader := bufio.NewReader(resp.Body)
		for {
			line, err := reader.ReadString('\n')
			if strings.HasPrefix(line, "event: response.completed") {
				return time.Since(start)
			}
			if err != nil {
				t.Fatalf("no terminal event: %v", err)
			}
		}
	}
	if got := timeToTerminal(t, nil); got > 200*time.Millisecond {
		t.Errorf("without metadata the terminal event took %v, want it before the 400ms post-plugin", got)
	}
	if got := timeToTerminal(t, map[string]string{"x-agentcc-include-metadata": "true"}); got < 400*time.Millisecond {
		t.Errorf("with metadata the terminal event took %v, want it after the 400ms post-plugin", got)
	}
}

// A streamed /v1/responses call carries its usage on response.completed
// (PRESENT on this line: responsesStreamUsage; pinned here so the event-by-
// event relay keeps it).
func TestB3ResponsesStreamIsPricedFromTheTerminalEvent(t *testing.T) {
	capture := &capturePlugin{}
	upstream, _ := streamingUpstream(t, upstreamFinishes)
	gateway := streamingGateway(t, upstream.URL, capture)

	postStream(t, gateway, b3ResponsesRoute, nil)

	got := capture.usage.Load()
	if got == nil {
		t.Fatal("post-plugins saw no usage for a streamed /v1/responses call")
	}
	if got.PromptTokens != 11 || got.CompletionTokens != 7 || got.TotalTokens != 18 {
		t.Errorf("usage = %+v, want 11 in, 7 out, 18 total", *got)
	}
	if runs := capture.runs.Load(); runs != 1 {
		t.Errorf("post-plugins ran %d times, want once", runs)
	}
}

// The relay must read the upstream to its end: closed early, the transport
// drops the connection, and every streamed call pays for a new handshake.
func TestB3ResponsesStreamRelayKeepsTheUpstreamConnection(t *testing.T) {
	upstream, conns := streamingUpstream(t, upstreamFinishes)
	gateway := streamingGateway(t, upstream.URL)

	for range 4 {
		postStream(t, gateway, b3ResponsesRoute, nil)
		postStream(t, gateway, b3ResponsesRoute, map[string]string{"x-agentcc-include-metadata": "true"})
	}
	seen, _ := conns.Load("/v1/responses")
	count := 0
	seen.(*sync.Map).Range(func(any, any) bool { count++; return true })
	if count != 1 {
		t.Errorf("eight streamed calls used %d upstream connections, want 1", count)
	}
}

// An event past streaming.MaxEventBytes is not relayed: the stream ends with
// an error event instead, and the request is recorded as failed.
func TestB3ResponsesStreamEventOverTheBoundEndsWithAnErrorEvent(t *testing.T) {
	capture := &capturePlugin{}
	head := b3ResponsesUpstream().head
	upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if !strings.HasSuffix(r.URL.Path, "/responses") {
			io.WriteString(w, `{"data":[]}`)
			return
		}
		_, _ = io.Copy(io.Discard, r.Body)
		w.Header().Set("Content-Type", "text/event-stream")
		io.WriteString(w, head)
		io.WriteString(w, "event: response.output_text.delta\ndata: {\"type\":\"response.output_text.delta\",\"delta\":\"")
		chunk := strings.Repeat("x", 1<<20)
		for i := 0; i <= streaming.MaxEventBytes>>20; i++ {
			if _, err := io.WriteString(w, chunk); err != nil {
				return
			}
		}
		io.WriteString(w, "\"}\n\n")
	}))
	t.Cleanup(upstream.Close)
	gateway := streamingGateway(t, upstream.URL, capture)

	_, body := postStream(t, gateway, b3ResponsesRoute, nil)

	if len(body) > 1<<20 {
		t.Fatalf("the oversized event was relayed (%d bytes)", len(body))
	}
	if !strings.HasPrefix(body, head) {
		t.Errorf("the events before the oversized one were not relayed:\n%s", body)
	}
	b3ResponsesStreamError(t, body)
	if got := capture.status.Load(); got < http.StatusBadGateway {
		t.Errorf("request recorded as %d, want an upstream failure", got)
	}
}

// response.failed is the upstream's failure too: relayed as sent, recorded
// with the upstream's message.
func TestB3ResponsesFailedEventIsRecorded(t *testing.T) {
	capture := &capturePlugin{}
	failed := "event: response.failed\ndata: {\"type\":\"response.failed\",\"sequence_number\":2,\"response\":{\"id\":\"resp_1\",\"status\":\"failed\",\"model\":\"gpt-4o\",\"error\":{\"code\":\"server_error\",\"message\":\"model fell over\"}}}\n\n"
	head := b3ResponsesUpstream().head
	upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if !strings.HasSuffix(r.URL.Path, "/responses") {
			io.WriteString(w, `{"data":[]}`)
			return
		}
		_, _ = io.Copy(io.Discard, r.Body)
		w.Header().Set("Content-Type", "text/event-stream")
		io.WriteString(w, head+failed)
	}))
	t.Cleanup(upstream.Close)
	gateway := streamingGateway(t, upstream.URL, capture)

	_, body := postStream(t, gateway, b3ResponsesRoute, nil)

	if body != head+failed {
		t.Errorf("relayed stream differs from the upstream's:\n got %q\nwant %q", body, head+failed)
	}
	if got := capture.status.Load(); got != http.StatusBadGateway {
		t.Errorf("request recorded as %d, want 502", got)
	}
}

// The Responses error event carries an error object: without one the OpenAI
// SDKs hand the event to code that may read only text deltas, and the failure
// goes unseen. The fields of OpenAI's own error event stay.
func TestB3ResponsesStreamErrorEventCarriesAnErrorObject(t *testing.T) {
	param := "input"
	raw := string(responsesStreamErrorEvent(&models.APIError{
		Status: http.StatusGatewayTimeout, Type: models.ErrTypeGatewayTimeout, Code: "gateway_timeout",
		Message: "request timed out", Param: &param,
	}))
	data, ok := strings.CutPrefix(raw, "event: error\ndata: ")
	if !ok || !strings.HasSuffix(data, "\n\n") {
		t.Fatalf("not an error event: %q", raw)
	}
	var payload struct {
		Type    string             `json:"type"`
		Code    string             `json:"code"`
		Message string             `json:"message"`
		Param   *string            `json:"param"`
		Error   models.ErrorDetail `json:"error"`
	}
	if err := json.Unmarshal([]byte(data), &payload); err != nil {
		t.Fatal(err)
	}
	if payload.Type != "error" || payload.Code != "gateway_timeout" || payload.Message != "request timed out" ||
		payload.Param == nil || *payload.Param != "input" {
		t.Errorf("OpenAI's error event fields = %+v", payload)
	}
	if payload.Error.Message != "request timed out" || payload.Error.Type != models.ErrTypeGatewayTimeout ||
		payload.Error.Code != "gateway_timeout" || payload.Error.Param == nil || *payload.Error.Param != "input" {
		t.Errorf("error object = %+v", payload.Error)
	}
}

// responsesStreamEndError: nil when the client left, our streamCutError's
// 504 at a deadline, the upstream's failure otherwise.
func TestB3ResponsesStreamEndError(t *testing.T) {
	rc := models.AcquireRequestContext()
	defer rc.Release()

	gone, cancel := context.WithCancel(context.Background())
	cancel()
	if got := responsesStreamEndError(gone, gone, rc, context.Canceled); got != nil {
		t.Errorf("client left: got %v, want nil", got)
	}

	late, cancelLate := context.WithDeadline(context.Background(), time.Now().Add(-time.Second))
	defer cancelLate()
	if got := responsesStreamEndError(context.Background(), late, rc, io.ErrUnexpectedEOF); got == nil || got.Status != http.StatusGatewayTimeout {
		t.Errorf("call deadline passed: got %v, want a 504", got)
	}
	if got := responsesStreamEndError(late, late, rc, io.ErrUnexpectedEOF); got == nil || got.Status != http.StatusGatewayTimeout {
		t.Errorf("request deadline passed: got %v, want a 504", got)
	}

	// With the request's own deadline (x-agentcc-deadline-ms) the cut is
	// streamCutError's, naming that deadline.
	withDeadline := models.AcquireRequestContext()
	defer withDeadline.Release()
	withDeadline.Agent.DeadlineMs = 300
	withDeadline.StartTime = time.Now().Add(-time.Second)
	if got := responsesStreamEndError(context.Background(), late, withDeadline, io.ErrUnexpectedEOF); got == nil ||
		got.Status != http.StatusGatewayTimeout || got.Code != models.ErrTypeGatewayTimeout || got.Metadata.(map[string]any)["deadline_ms"] != 300 {
		t.Errorf("request deadline-ms passed: got %+v, want streamCutError's 504 with its deadline_ms", got)
	}

	live := context.Background()
	if got := responsesStreamEndError(live, live, rc, io.ErrUnexpectedEOF); got == nil || got.Status != http.StatusBadGateway {
		t.Errorf("upstream cut: got %v, want a 502", got)
	}
	if got := responsesStreamEndError(live, live, rc, fmt.Errorf("read: %w", context.DeadlineExceeded)); got == nil || got.Status != http.StatusGatewayTimeout {
		t.Errorf("provider ceiling: got %v, want a 504", got)
	}
	if got := responsesStreamEndError(live, live, rc, streaming.ErrEventTooLarge); got == nil || got.Status != http.StatusBadGateway {
		t.Errorf("event over the bound: got %v, want a 502", got)
	}
	upstreamErr := models.ErrUpstreamProvider(503, "unavailable")
	if got := responsesStreamEndError(live, live, rc, upstreamErr); !errors.Is(got, upstreamErr) {
		t.Errorf("provider error: got %v, want it as it is", got)
	}
}

// responsesUpstreamStreamError reads the message of an error event or of
// response.failed.
func TestB3ResponsesUpstreamStreamError(t *testing.T) {
	for payload, want := range map[string]string{
		`{"type":"error","error":{"type":"overloaded_error","message":"Overloaded"}}`:         "Overloaded",
		`{"type":"error","code":"server_error","message":"boom","param":null}`:                "boom",
		`{"type":"response.failed","response":{"status":"failed","error":{"message":"bad"}}}`: "bad",
		`not json`: "upstream reported an error in the stream",
	} {
		if got := responsesUpstreamStreamError([]byte(payload)); got.Status != http.StatusBadGateway || got.Message != want {
			t.Errorf("%s: got %d %q, want 502 %q", payload, got.Status, got.Message, want)
		}
	}
}

// responsesWithStreamMetadata splices agentcc_metadata into the terminal
// event's payload and keeps the rest of its bytes; an event whose payload is
// not a JSON object, or no metadata, leaves the event as it arrived.
func TestB3ResponsesWithStreamMetadata(t *testing.T) {
	meta := &models.AgentccStreamMetadata{Cost: 0.5, LatencyMs: 7}
	ev := streaming.Event{Name: "response.completed", Raw: []byte("event: response.completed\ndata: {\"type\":\"response.completed\",\"response\":{\"id\":\"r\"}}\n\n")}
	want := "event: response.completed\ndata: {\"type\":\"response.completed\",\"response\":{\"id\":\"r\"},\"agentcc_metadata\":{\"cost\":0.5,\"latency_ms\":7}}\n\n"
	if got := string(responsesWithStreamMetadata(ev, meta)); got != want {
		t.Errorf("got %q\nwant %q", got, want)
	}
	if got := string(responsesWithStreamMetadata(ev, nil)); got != string(ev.Raw) {
		t.Errorf("without metadata: got %q", got)
	}
	notObject := streaming.Event{Raw: []byte("data: [1]\n\n")}
	if got := string(responsesWithStreamMetadata(notObject, meta)); got != string(notObject.Raw) {
		t.Errorf("not an object: got %q", got)
	}
}
