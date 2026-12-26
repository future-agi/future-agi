package server

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
	"github.com/futureagi/agentcc-gateway/internal/providers"
)

// The GenAI-route tests of the public stream_end_test.go (cd292323), on the
// two GenAI streaming routes: the native relay (a Gemini-format provider)
// and the translated stream (an OpenAI-format provider).

// b3GenAIUpstreamStream is what the fake upstream sends on one route: the
// events before the point where a test intervenes, the events that finish
// the stream, and the fragments a test cuts the stream at.
type b3GenAIUpstreamStream struct {
	head, tail string
	midEvent   string // the head, then part of the next event
	inTerminal string // everything up to the middle of the terminal event
	errorEvent string // an error the upstream reports in its own stream
}

// b3GenAIChatUsageChunk is sent by an OpenAI-format upstream only when the
// request asks for it with stream_options.include_usage.
const b3GenAIChatUsageChunk = "data: {\"id\":\"c1\",\"object\":\"chat.completion.chunk\",\"created\":1,\"model\":\"gpt-4o\",\"choices\":[],\"usage\":{\"prompt_tokens\":5,\"completion_tokens\":2,\"total_tokens\":7}}\n\n"

var b3GenAIUpstreamStreams = map[string]b3GenAIUpstreamStream{
	"/chat/completions": {
		head: "data: {\"id\":\"c1\",\"object\":\"chat.completion.chunk\",\"created\":1,\"model\":\"gpt-4o\",\"choices\":[{\"index\":0,\"delta\":{\"role\":\"assistant\",\"content\":\"hi\"}}]}\n\n",
		tail: "data: {\"id\":\"c1\",\"object\":\"chat.completion.chunk\",\"created\":1,\"model\":\"gpt-4o\",\"choices\":[{\"index\":0,\"delta\":{},\"finish_reason\":\"stop\"}]}\n\n" +
			b3GenAIChatUsageChunk +
			"data: [DONE]\n\n",
		midEvent:   "data: {\"id\":\"c1\",\"object\":\"chat.completion.chunk\",\"cre",
		inTerminal: "data: {\"id\":\"c1\",\"object\":\"chat.completion.chunk\",\"created\":1,\"model\":\"gpt-4o\",\"choices\":[{\"index\":0,\"delta\":{},\"finish_re",
	},
	":streamGenerateContent": {
		head:       "data: {\"candidates\":[{\"content\":{\"role\":\"model\",\"parts\":[{\"text\":\"hi\"}]}}],\"modelVersion\":\"gemini-3.7-flash\"}\n\n",
		tail:       "data: {\"candidates\":[{\"content\":{\"role\":\"model\",\"parts\":[{\"text\":\"!\"}]},\"finishReason\":\"STOP\"}],\"usageMetadata\":{\"promptTokenCount\":4,\"candidatesTokenCount\":2,\"totalTokenCount\":6},\"modelVersion\":\"gemini-3.7-flash\"}\n\n",
		midEvent:   "data: {\"candidates\":[{\"content\":{\"ro",
		inTerminal: "data: {\"candidates\":[{\"content\":{\"role\":\"model\",\"parts\":[{\"text\":\"!\"}]},\"finishR",
		errorEvent: "data: {\"error\":{\"code\":500,\"message\":\"backend exploded\",\"status\":\"INTERNAL\"}}\n\n",
	},
}

type b3GenAIUpstreamEnd int

const (
	b3GenAIUpstreamFinishes        b3GenAIUpstreamEnd = iota
	b3GenAIUpstreamStalls                             // until the gateway gives up on it
	b3GenAIUpstreamDrops                              // the connection, between events
	b3GenAIUpstreamDropsMidEvent                      // the connection, inside an event
	b3GenAIUpstreamDropsInTerminal                    // the connection, inside the last event
	b3GenAIUpstreamSendsError                         // an error event, then closes
	b3GenAIUpstreamTrickles                           // one chunk every few milliseconds, for ever
)

// b3GenAIUpstream serves the stream for whichever route the gateway calls,
// ended as end says. It records the connection each stream arrived on.
func b3GenAIUpstream(t *testing.T, end b3GenAIUpstreamEnd) (*httptest.Server, *sync.Map) {
	t.Helper()
	conns := &sync.Map{} // path → *sync.Map of remote addresses; "include_usage <path>" → true
	ts := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		var stream b3GenAIUpstreamStream
		for suffix, s := range b3GenAIUpstreamStreams {
			if strings.HasSuffix(r.URL.Path, suffix) {
				stream = s
			}
		}
		if stream.head == "" {
			io.WriteString(w, `{"data":[]}`) // the startup connectivity check
			return
		}
		seen, _ := conns.LoadOrStore(r.URL.Path, &sync.Map{})
		seen.(*sync.Map).Store(r.RemoteAddr, true)
		body, _ := io.ReadAll(r.Body)
		if strings.Contains(string(body), `"include_usage":true`) {
			conns.Store("include_usage "+r.URL.Path, true)
		} else {
			stream.tail = strings.Replace(stream.tail, b3GenAIChatUsageChunk, "", 1)
		}

		w.Header().Set("Content-Type", "text/event-stream")
		w.WriteHeader(http.StatusOK)
		io.WriteString(w, stream.head)
		w.(http.Flusher).Flush()

		drop := func(rest string) {
			io.WriteString(w, rest)
			w.(http.Flusher).Flush()
			conn, _, err := http.NewResponseController(w).Hijack()
			if err != nil {
				t.Errorf("hijack: %v", err)
				return
			}
			conn.Close()
		}
		switch end {
		case b3GenAIUpstreamStalls:
			select {
			case <-r.Context().Done():
			case <-time.After(10 * time.Second):
			}
		case b3GenAIUpstreamDrops:
			drop("")
		case b3GenAIUpstreamDropsMidEvent:
			drop(stream.midEvent)
		case b3GenAIUpstreamDropsInTerminal:
			drop(stream.inTerminal)
		case b3GenAIUpstreamSendsError:
			io.WriteString(w, stream.errorEvent)
		case b3GenAIUpstreamTrickles:
			for {
				select {
				case <-r.Context().Done():
					return
				case <-time.After(3 * time.Millisecond):
					io.WriteString(w, stream.head)
					w.(http.Flusher).Flush()
				}
			}
		default:
			// End the body a moment after the last event, as a real upstream
			// may: a relay that stops reading at the terminal event then
			// closes the body before EOF.
			io.WriteString(w, stream.tail)
			w.(http.Flusher).Flush()
			time.Sleep(20 * time.Millisecond)
		}
	}))
	t.Cleanup(ts.Close)
	return ts, conns
}

func b3GenAIServer(t *testing.T, upstreamURL string, plugins ...pipeline.Plugin) *Server {
	t.Helper()
	cfg := config.DefaultConfig()
	cfg.Providers["openai"] = config.ProviderConfig{
		BaseURL: upstreamURL, APIKey: "test-key", APIFormat: "openai",
		Models: []string{"gpt-4o"},
	}
	cfg.Providers["gemini"] = config.ProviderConfig{
		BaseURL: upstreamURL, APIKey: "test-key", APIFormat: "gemini",
		Models: []string{"gemini-3.7-flash"},
	}
	registry, err := providers.NewRegistry(cfg)
	if err != nil {
		t.Fatalf("creating registry: %v", err)
	}
	srv := New(cfg, "", registry, pipeline.NewEngine(plugins...), nil, nil, nil, nil, testModelDBPtr(), nil, nil)
	srv.ready.Store(true)
	return srv
}

// b3GenAIGateway serves the full handler chain from a real http.Server, so
// the timeouts and write deadlines a client meets are the real ones.
func b3GenAIGateway(t *testing.T, upstreamURL string, plugins ...pipeline.Plugin) string {
	t.Helper()
	srv := b3GenAIServer(t, upstreamURL, plugins...)
	ts := httptest.NewUnstartedServer(srv.httpServer.Handler)
	ts.Config.ReadHeaderTimeout = srv.httpServer.ReadHeaderTimeout
	ts.Config.ReadTimeout = srv.httpServer.ReadTimeout
	ts.Config.WriteTimeout = srv.httpServer.WriteTimeout
	ts.Config.IdleTimeout = srv.httpServer.IdleTimeout
	ts.Start()
	t.Cleanup(ts.Close)
	return ts.URL
}

type b3GenAIRoute struct {
	name, path, body string
}

var (
	b3GenAINativeRoute     = b3GenAIRoute{"genai native", "/v1beta/models/gemini-3.7-flash:streamGenerateContent", `{"contents":[{"role":"user","parts":[{"text":"hi"}]}]}`}
	b3GenAITranslatedRoute = b3GenAIRoute{"genai translated", "/v1beta/models/gpt-4o:streamGenerateContent", `{"contents":[{"role":"user","parts":[{"text":"hi"}]}]}`}

	// Both GenAI streaming routes: each must end a failed stream with an error.
	b3GenAIRoutes = []b3GenAIRoute{b3GenAINativeRoute, b3GenAITranslatedRoute}
)

func b3GenAIRequest(t *testing.T, gatewayURL string, route b3GenAIRoute, headers map[string]string) *http.Request {
	t.Helper()
	req, err := http.NewRequest(http.MethodPost, gatewayURL+route.path, strings.NewReader(route.body))
	if err != nil {
		t.Fatal(err)
	}
	req.Header.Set("Content-Type", "application/json")
	for k, v := range headers {
		req.Header.Set(k, v)
	}
	return req
}

func b3GenAIPost(t *testing.T, gatewayURL string, route b3GenAIRoute, headers map[string]string) (*http.Response, string) {
	t.Helper()
	resp, err := http.DefaultClient.Do(b3GenAIRequest(t, gatewayURL, route, headers))
	if err != nil {
		t.Fatalf("request: %v", err)
	}
	defer resp.Body.Close()
	body, err := io.ReadAll(resp.Body)
	if err != nil {
		t.Fatalf("reading the stream: %v (a stream must end cleanly, with its error inside it)", err)
	}
	return resp, string(body)
}

// b3GenAIFrame is one event as a client's SSE parser sees it.
type b3GenAIFrame struct {
	event, data string
}

// b3GenAIFrames parses a stream the way a client does: an event ends at a
// blank line, and one the stream ends inside is dropped.
func b3GenAIFrames(body string) []b3GenAIFrame {
	var frames []b3GenAIFrame
	var cur b3GenAIFrame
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
			cur, lines = b3GenAIFrame{}, nil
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

// b3GenAIStreamError is the error a stream ended with: its last event must
// be the error, whole and parseable, as a GenAI error object.
func b3GenAIStreamError(t *testing.T, body string) (code, message string) {
	t.Helper()
	frames := b3GenAIFrames(body)
	if len(frames) == 0 {
		t.Fatalf("no events in the stream:\n%s", body)
	}
	last := frames[len(frames)-1]
	var payload struct {
		Error struct {
			Type    string `json:"type"`
			Code    any    `json:"code"` // a number in a GenAI stream
			Status  string `json:"status"`
			Message string `json:"message"`
		} `json:"error"`
	}
	if err := json.Unmarshal([]byte(last.data), &payload); err != nil || payload.Error.Message == "" {
		t.Fatalf("stream did not end with a readable error event; last event %q %q:\n%s", last.event, last.data, body)
	}
	if code, ok := payload.Error.Code.(string); ok && code != "" {
		return code, payload.Error.Message
	}
	if payload.Error.Status != "" {
		return payload.Error.Status, payload.Error.Message
	}
	return payload.Error.Type, payload.Error.Message
}

// b3GenAIAssertNotFinished fails when a stream that failed tells the client
// it finished.
func b3GenAIAssertNotFinished(t *testing.T, body string) {
	t.Helper()
	for _, frame := range b3GenAIFrames(body) {
		if frame.data == "[DONE]" || strings.Contains(frame.data, `"finishReason":"STOP"`) {
			t.Errorf("a failed stream sent its finishing event %q%q:\n%s", frame.event, frame.data, body)
		}
	}
}

// b3GenAICapturePlugin records what the post-plugins were given: the usage
// the cost plugin prices, and the status the request log records.
type b3GenAICapturePlugin struct {
	usage  atomic.Pointer[models.Usage]
	status atomic.Int32
	runs   atomic.Int32
}

func (p *b3GenAICapturePlugin) Name() string  { return "capture" }
func (p *b3GenAICapturePlugin) Priority() int { return 100 }
func (p *b3GenAICapturePlugin) ProcessRequest(context.Context, *models.RequestContext) pipeline.PluginResult {
	return pipeline.ResultContinue()
}
func (p *b3GenAICapturePlugin) ProcessResponse(_ context.Context, rc *models.RequestContext) pipeline.PluginResult {
	p.runs.Add(1)
	if rc.Response != nil && rc.Response.Usage != nil {
		usage := *rc.Response.Usage
		p.usage.Store(&usage)
	}
	status := int32(http.StatusOK)
	var apiErr *models.APIError
	if len(rc.Errors) > 0 && errors.As(rc.Errors[len(rc.Errors)-1], &apiErr) {
		status = int32(apiErr.Status)
	}
	p.status.Store(status)
	return pipeline.ResultContinue()
}

// A stream that reaches its deadline has already answered 200, so the error
// has to be inside it. Without one the client reads a cut stream as finished.
func TestB3GenAIStreamAtDeadlineEndsWithAnErrorEvent(t *testing.T) {
	for _, route := range b3GenAIRoutes {
		t.Run(route.name, func(t *testing.T) {
			capture := &b3GenAICapturePlugin{}
			upstream, _ := b3GenAIUpstream(t, b3GenAIUpstreamStalls)
			gateway := b3GenAIGateway(t, upstream.URL, capture)

			resp, body := b3GenAIPost(t, gateway, route, map[string]string{"x-agentcc-timeout": "300ms"})

			if resp.StatusCode != http.StatusOK {
				t.Fatalf("status = %d, want the 200 the stream started with", resp.StatusCode)
			}
			if code, message := b3GenAIStreamError(t, body); !strings.Contains(message, "timed out") {
				t.Errorf("error = %s %q, want a timeout", code, message)
			}
			b3GenAIAssertNotFinished(t, body)
			if got := capture.status.Load(); got != http.StatusGatewayTimeout {
				t.Errorf("request recorded as %d, want 504", got)
			}
		})
	}
}

// A server can write its whole answer beside the finish reason and leave the stream open.
// The text waits a moment for the end then, and still goes out when the request's time is
// over first.
func TestB3GenAITheLastTextOutlivesTheDeadline(t *testing.T) {
	upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Method != http.MethodPost {
			io.WriteString(w, `{"data":[]}`)
			return
		}
		w.Header().Set("Content-Type", "text/event-stream")
		io.WriteString(w, `data: {"id":"c1","object":"chat.completion.chunk","created":1,"model":"gpt-4o","choices":[{"index":0,"delta":{"role":"assistant","content":"the whole answer"},"finish_reason":"stop"}]}`+"\n\n")
		w.(http.Flusher).Flush()
		<-r.Context().Done()
	}))
	defer upstream.Close()
	gateway := b3GenAIGateway(t, upstream.URL)
	for range 10 {
		for _, headers := range []map[string]string{
			{"x-agentcc-timeout": "200ms"},
			{"x-agentcc-timeout": "200ms", "x-agentcc-include-metadata": "true"},
		} {
			_, body := b3GenAIPost(t, gateway, b3GenAITranslatedRoute, headers)
			if !strings.Contains(body, "the whole answer") {
				t.Fatalf("%v: the text is lost:\n%s", headers, body)
			}
			if code, _ := b3GenAIStreamError(t, body); code != "DEADLINE_EXCEEDED" {
				t.Errorf("the stream ended with %q", code)
			}
		}
	}
}

// b3GenAISlowWriter keeps the handler busy writing, so the deadline lands
// while it is away from its select. Every channel is then ready at once when
// it comes back: the closed chunk channel must not read as a finished stream.
type b3GenAISlowWriter struct {
	*httptest.ResponseRecorder
}

func (w *b3GenAISlowWriter) Write(b []byte) (int, error) {
	time.Sleep(3 * time.Millisecond)
	return w.ResponseRecorder.Write(b)
}

func (w *b3GenAISlowWriter) Flush() {}

// The public test runs this on the chat route; the translated GenAI stream
// has the same select over a closed chunk channel and the deadline.
func TestB3GenAITranslatedStreamAtDeadlineWhileTheHandlerIsBusy(t *testing.T) {
	upstream, _ := b3GenAIUpstream(t, b3GenAIUpstreamTrickles)
	srv := b3GenAIServer(t, upstream.URL)

	for i := range 20 {
		w := &b3GenAISlowWriter{httptest.NewRecorder()}
		srv.httpServer.Handler.ServeHTTP(w, b3GenAIRequest(t, "", b3GenAITranslatedRoute, map[string]string{"x-agentcc-timeout": "60ms"}))

		body := w.Body.String()
		b3GenAIAssertNotFinished(t, body)
		if code, _ := b3GenAIStreamError(t, body); code != "DEADLINE_EXCEEDED" {
			t.Fatalf("run %d: stream ended with %q, want a gateway timeout (DEADLINE_EXCEEDED)", i, code)
		}
	}
}

// An upstream that drops the connection is an upstream failure, wherever in
// the stream it happens, and must not be dressed up as a finished stream.
func TestB3GenAIStreamCutByTheUpstreamEndsWithAnErrorEvent(t *testing.T) {
	cuts := map[string]b3GenAIUpstreamEnd{
		"between events":         b3GenAIUpstreamDrops,
		"inside an event":        b3GenAIUpstreamDropsMidEvent,
		"inside the final event": b3GenAIUpstreamDropsInTerminal,
	}
	for cutName, cut := range cuts {
		for _, route := range b3GenAIRoutes {
			t.Run(cutName+"/"+route.name, func(t *testing.T) {
				capture := &b3GenAICapturePlugin{}
				upstream, _ := b3GenAIUpstream(t, cut)
				gateway := b3GenAIGateway(t, upstream.URL, capture)

				_, body := b3GenAIPost(t, gateway, route, nil)

				b3GenAIStreamError(t, body)
				b3GenAIAssertNotFinished(t, body)
				if got := capture.status.Load(); got < http.StatusBadGateway {
					t.Errorf("request recorded as %d, want an upstream failure", got)
				}
			})
		}
	}
}

// An error the upstream reports in its own stream reaches the client as the
// upstream sent it, and the request is recorded as the failure it was.
func TestB3GenAIUpstreamErrorEventIsRecorded(t *testing.T) {
	route := b3GenAINativeRoute
	capture := &b3GenAICapturePlugin{}
	upstream, _ := b3GenAIUpstream(t, b3GenAIUpstreamSendsError)
	gateway := b3GenAIGateway(t, upstream.URL, capture)

	_, body := b3GenAIPost(t, gateway, route, nil)

	if !strings.HasSuffix(body, b3GenAIUpstreamFor(route).errorEvent) {
		t.Errorf("upstream error event not relayed as sent:\n%s", body)
	}
	if got := capture.status.Load(); got != http.StatusBadGateway {
		t.Errorf("request recorded as %d, want 502", got)
	}
}

// x-agentcc-include-metadata puts the cost on the terminal event of every
// streaming route, where the SDKs keep it as an extra field. A GenAI stream
// has no terminal event of its own: its last chunk carries it.
func TestB3GenAIStreamMetadataOnTheTerminalEvent(t *testing.T) {
	upstream, _ := b3GenAIUpstream(t, b3GenAIUpstreamFinishes)
	gateway := b3GenAIGateway(t, upstream.URL, &metadataPostPlugin{})

	for _, route := range b3GenAIRoutes {
		t.Run(route.name, func(t *testing.T) {
			_, body := b3GenAIPost(t, gateway, route, map[string]string{"x-agentcc-include-metadata": "true"})

			var data string
			for _, frame := range b3GenAIFrames(body) {
				if frame.event == "" && frame.data != "[DONE]" {
					data = frame.data
				}
			}
			var payload struct {
				Metadata *models.AgentccStreamMetadata `json:"agentcc_metadata"`
			}
			if err := json.Unmarshal([]byte(data), &payload); err != nil {
				t.Fatalf("terminal event is not JSON: %v\n%s", err, body)
			}
			if payload.Metadata == nil || payload.Metadata.Cost != 0.0045 {
				t.Fatalf("terminal event carries %+v, want agentcc_metadata with cost 0.0045:\n%s", payload.Metadata, body)
			}
		})
	}
}

// Without the header, the stream goes out as the upstream sent it.
func TestB3GenAIStreamUnchangedWithoutMetadataHeader(t *testing.T) {
	upstream, _ := b3GenAIUpstream(t, b3GenAIUpstreamFinishes)
	gateway := b3GenAIGateway(t, upstream.URL, &metadataPostPlugin{})

	for _, route := range b3GenAIRoutes {
		t.Run(route.name, func(t *testing.T) {
			_, body := b3GenAIPost(t, gateway, route, nil)
			if strings.Contains(body, "agentcc_metadata") {
				t.Fatalf("metadata sent without the header:\n%s", body)
			}
		})
	}
	stream := b3GenAIUpstreamFor(b3GenAINativeRoute)
	if _, body := b3GenAIPost(t, gateway, b3GenAINativeRoute, nil); body != stream.head+stream.tail {
		t.Errorf("%s: relayed stream differs from the upstream's:\n got %q\nwant %q", b3GenAINativeRoute.name, body, stream.head+stream.tail)
	}
}

// b3GenAIUpstreamFor is the fake upstream's stream for a gateway route.
func b3GenAIUpstreamFor(route b3GenAIRoute) b3GenAIUpstreamStream {
	for suffix, s := range b3GenAIUpstreamStreams {
		if strings.HasSuffix(route.path, suffix) {
			return s
		}
	}
	panic("no upstream stream for " + route.path)
}

// A stream ends when its upstream does. The translated GenAI route used to
// hold every finished stream open until the request deadline and, once the
// deadline reports itself, would have ended a complete stream with a timeout.
func TestB3GenAIStreamEndsWhenTheUpstreamDoes(t *testing.T) {
	for _, route := range b3GenAIRoutes {
		t.Run(route.name, func(t *testing.T) {
			capture := &b3GenAICapturePlugin{}
			upstream, _ := b3GenAIUpstream(t, b3GenAIUpstreamFinishes)
			gateway := b3GenAIGateway(t, upstream.URL, capture)

			start := time.Now()
			_, body := b3GenAIPost(t, gateway, route, map[string]string{"x-agentcc-timeout": "5s"})

			if elapsed := time.Since(start); elapsed > 2*time.Second {
				t.Errorf("stream took %v to end after its upstream finished", elapsed)
			}
			if strings.Contains(body, `"error"`) {
				t.Errorf("a finished stream reported an error:\n%s", body)
			}
			if got := capture.status.Load(); got != http.StatusOK {
				t.Errorf("request recorded as %d, want 200", got)
			}
		})
	}
}

// A GenAI stream holds its latest chunk back to carry the cost. A stream
// that fails must still send that chunk, ahead of the error.
func TestB3GenAIHeldChunkIsSentBeforeAnError(t *testing.T) {
	for _, route := range b3GenAIRoutes {
		t.Run(route.name, func(t *testing.T) {
			upstream, _ := b3GenAIUpstream(t, b3GenAIUpstreamStalls)
			gateway := b3GenAIGateway(t, upstream.URL)

			_, body := b3GenAIPost(t, gateway, route, map[string]string{
				"x-agentcc-include-metadata": "true",
				"x-agentcc-timeout":          "300ms",
			})

			frames := b3GenAIFrames(body)
			if len(frames) < 2 || !strings.Contains(frames[0].data, `"hi"`) {
				t.Fatalf("the chunk that arrived before the deadline was not sent first:\n%s", body)
			}
			b3GenAIStreamError(t, body)
		})
	}
}

// The native relay must read the upstream to its end: closed early, the
// transport drops the connection, and every streamed call pays for a new TCP
// and TLS handshake. (The public test runs this on /v1/messages and
// /v1/responses; the GenAI native relay is the same byte relay.)
func TestB3GenAIStreamRelayKeepsTheUpstreamConnection(t *testing.T) {
	upstream, conns := b3GenAIUpstream(t, b3GenAIUpstreamFinishes)
	gateway := b3GenAIGateway(t, upstream.URL)

	for range 4 {
		b3GenAIPost(t, gateway, b3GenAINativeRoute, map[string]string{"x-agentcc-include-metadata": "true"})
		b3GenAIPost(t, gateway, b3GenAINativeRoute, nil)
	}
	count, paths := 0, 0
	conns.Range(func(key, value any) bool {
		if seen, ok := value.(*sync.Map); ok {
			paths++
			seen.Range(func(any, any) bool { count++; return true })
		}
		return true
	})
	if paths != 1 || count != 1 {
		t.Errorf("eight streamed calls used %d upstream connections on %d paths, want 1 on 1", count, paths)
	}
}

// A native event larger than the relay's read buffer is forwarded whole,
// one event at a time, never split across a failure.
func TestB3GenAINativeRelayForwardsAnEventLargerThanTheReadBuffer(t *testing.T) {
	big := strings.Repeat("x", 100*1024)
	event := fmt.Sprintf("data: {\"candidates\":[{\"content\":{\"role\":\"model\",\"parts\":[{\"text\":%q}]}}]}\n\n", big)
	ts := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if !strings.HasSuffix(r.URL.Path, ":streamGenerateContent") {
			io.WriteString(w, `{"data":[]}`)
			return
		}
		w.Header().Set("Content-Type", "text/event-stream")
		w.WriteHeader(http.StatusOK)
		io.WriteString(w, event)
		io.WriteString(w, b3GenAIUpstreamFor(b3GenAINativeRoute).tail)
	}))
	t.Cleanup(ts.Close)
	gateway := b3GenAIGateway(t, ts.URL)

	_, body := b3GenAIPost(t, gateway, b3GenAINativeRoute, nil)
	if want := event + b3GenAIUpstreamFor(b3GenAINativeRoute).tail; body != want {
		t.Errorf("relayed %d bytes, want the upstream's %d as sent", len(body), len(want))
	}
}
