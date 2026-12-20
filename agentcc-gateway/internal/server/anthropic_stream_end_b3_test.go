package server

// Ported from the public cd292323 stream_end_test.go, for /v1/messages: the
// native Anthropic relay and the translated route. A failed stream ends with
// an Anthropic error event and is recorded as the failure it was; the native
// relay reads the upstream event by event, never forwards a cut-off event and
// reads the upstream to its end; x-agentcc-include-metadata puts cost and
// latency on message_stop, and without it the stream is unchanged and not
// held for the post-plugins.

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
	"sync/atomic"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/anthropicfmt"
	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
	"github.com/futureagi/agentcc-gateway/internal/providers"
	"github.com/futureagi/agentcc-gateway/internal/streaming"
)

// b3AnthUpstreamStream is what a fake upstream sends on one route: the
// events before the point where a test intervenes, the events that finish
// the stream, and the fragments a test cuts the stream at.
type b3AnthUpstreamStream struct {
	head, tail string
	midEvent   string // the head, then part of the next event
	inTerminal string // everything up to the middle of the terminal event
	errorEvent string // an error the upstream reports in its own stream
}

const b3AnthChatUsageChunk = "data: {\"id\":\"c1\",\"object\":\"chat.completion.chunk\",\"created\":1,\"model\":\"gpt-4o\",\"choices\":[],\"usage\":{\"prompt_tokens\":5,\"completion_tokens\":2,\"total_tokens\":7}}\n\n"

var b3AnthUpstreamStreams = map[string]b3AnthUpstreamStream{
	"/messages": {
		head: "event: message_start\ndata: {\"type\":\"message_start\",\"message\":{\"id\":\"msg_1\",\"type\":\"message\",\"role\":\"assistant\",\"model\":\"claude-sonnet-5-5\",\"content\":[],\"usage\":{\"input_tokens\":5,\"output_tokens\":1}}}\n\n" +
			"event: content_block_start\ndata: {\"type\":\"content_block_start\",\"index\":0,\"content_block\":{\"type\":\"text\",\"text\":\"\"}}\n\n",
		tail: "event: content_block_delta\ndata: {\"type\":\"content_block_delta\",\"index\":0,\"delta\":{\"type\":\"text_delta\",\"text\":\"hi\"}}\n\n" +
			"event: content_block_stop\ndata: {\"type\":\"content_block_stop\",\"index\":0}\n\n" +
			"event: message_delta\ndata: {\"type\":\"message_delta\",\"delta\":{\"stop_reason\":\"end_turn\"},\"usage\":{\"output_tokens\":2}}\n\n" +
			"event: message_stop\ndata: {\"type\":\"message_stop\"}\n\n",
		midEvent:   "event: content_block_delta\ndata: {\"type\":\"content_block_delta\",\"index\":0,\"delta\":{\"type\":\"text_delta\",\"text",
		inTerminal: "event: message_delta\ndata: {\"type\":\"message_delta\",\"delta\":{\"stop_reason\":\"end_turn\"},\"usage\":{\"output_tokens\":2}}\n\nevent: message_stop\n",
		errorEvent: "event: error\ndata: {\"type\":\"error\",\"error\":{\"type\":\"overloaded_error\",\"message\":\"Overloaded\"}}\n\n",
	},
	"/chat/completions": {
		head: "data: {\"id\":\"c1\",\"object\":\"chat.completion.chunk\",\"created\":1,\"model\":\"gpt-4o\",\"choices\":[{\"index\":0,\"delta\":{\"role\":\"assistant\",\"content\":\"hi\"}}]}\n\n",
		tail: "data: {\"id\":\"c1\",\"object\":\"chat.completion.chunk\",\"created\":1,\"model\":\"gpt-4o\",\"choices\":[{\"index\":0,\"delta\":{},\"finish_reason\":\"stop\"}]}\n\n" +
			b3AnthChatUsageChunk +
			"data: [DONE]\n\n",
		midEvent:   "data: {\"id\":\"c1\",\"object\":\"chat.completion.chunk\",\"cre",
		inTerminal: "data: {\"id\":\"c1\",\"object\":\"chat.completion.chunk\",\"created\":1,\"model\":\"gpt-4o\",\"choices\":[{\"index\":0,\"delta\":{},\"finish_re",
	},
}

type b3AnthUpstreamEnd int

const (
	b3AnthUpstreamFinishes        b3AnthUpstreamEnd = iota
	b3AnthUpstreamStalls                            // until the gateway gives up on it
	b3AnthUpstreamDrops                             // the connection, between events
	b3AnthUpstreamDropsMidEvent                     // the connection, inside an event
	b3AnthUpstreamDropsInTerminal                   // the connection, inside the last event
	b3AnthUpstreamSendsError                        // an error event, then closes
	b3AnthUpstreamTrickles                          // one chunk every few milliseconds, for ever
)

// b3AnthStreamingUpstream serves the stream for whichever route the gateway
// calls, ended as end says. It records the connection each stream arrived on.
func b3AnthStreamingUpstream(t *testing.T, end b3AnthUpstreamEnd) (*httptest.Server, *sync.Map) {
	t.Helper()
	conns := &sync.Map{} // path → *sync.Map of remote addresses
	ts := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		var stream b3AnthUpstreamStream
		for suffix, s := range b3AnthUpstreamStreams {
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
		if !strings.Contains(string(body), `"include_usage":true`) {
			stream.tail = strings.Replace(stream.tail, b3AnthChatUsageChunk, "", 1)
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
		case b3AnthUpstreamStalls:
			select {
			case <-r.Context().Done():
			case <-time.After(10 * time.Second):
			}
		case b3AnthUpstreamDrops:
			drop("")
		case b3AnthUpstreamDropsMidEvent:
			drop(stream.midEvent)
		case b3AnthUpstreamDropsInTerminal:
			drop(stream.inTerminal)
		case b3AnthUpstreamSendsError:
			io.WriteString(w, stream.errorEvent)
		case b3AnthUpstreamTrickles:
			trickle := stream.head
			if strings.HasSuffix(r.URL.Path, "/messages") {
				trickle = "event: content_block_delta\ndata: {\"type\":\"content_block_delta\",\"index\":0,\"delta\":{\"type\":\"text_delta\",\"text\":\"hi\"}}\n\n"
			}
			for {
				select {
				case <-r.Context().Done():
					return
				case <-time.After(3 * time.Millisecond):
					io.WriteString(w, trickle)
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

func b3AnthStreamingServer(t *testing.T, upstreamURL string, plugins ...pipeline.Plugin) *Server {
	t.Helper()
	cfg := config.DefaultConfig()
	cfg.Providers["anthropic"] = config.ProviderConfig{
		BaseURL: upstreamURL, APIKey: "test-key", APIFormat: "anthropic",
		Models: []string{"claude-sonnet-5-5"},
	}
	cfg.Providers["openai"] = config.ProviderConfig{
		BaseURL: upstreamURL, APIKey: "test-key", APIFormat: "openai",
		Models: []string{"gpt-4o"},
	}
	registry, err := providers.NewRegistry(cfg)
	if err != nil {
		t.Fatalf("creating registry: %v", err)
	}
	srv := New(cfg, "", registry, pipeline.NewEngine(plugins...), nil, nil, nil, nil, testModelDBPtr(), nil, nil)
	srv.ready.Store(true)
	return srv
}

// b3AnthStreamingGateway serves the full handler chain from a real
// http.Server, so the timeouts and write deadlines a client meets are the
// real ones.
func b3AnthStreamingGateway(t *testing.T, upstreamURL string, plugins ...pipeline.Plugin) string {
	t.Helper()
	srv := b3AnthStreamingServer(t, upstreamURL, plugins...)
	ts := httptest.NewUnstartedServer(srv.httpServer.Handler)
	ts.Config.ReadHeaderTimeout = srv.httpServer.ReadHeaderTimeout
	ts.Config.ReadTimeout = srv.httpServer.ReadTimeout
	ts.Config.WriteTimeout = srv.httpServer.WriteTimeout
	ts.Config.IdleTimeout = srv.httpServer.IdleTimeout
	ts.Start()
	t.Cleanup(ts.Close)
	return ts.URL
}

type b3AnthRoute struct {
	name, path, body string
}

var (
	b3AnthNativeRoute     = b3AnthRoute{"messages native", "/v1/messages", `{"model":"claude-sonnet-5-5","max_tokens":32,"stream":true,"messages":[{"role":"user","content":"hi"}]}`}
	b3AnthTranslatedRoute = b3AnthRoute{"messages translated", "/v1/messages", `{"model":"gpt-4o","max_tokens":32,"stream":true,"messages":[{"role":"user","content":"hi"}]}`}

	b3AnthRoutes = []b3AnthRoute{b3AnthNativeRoute, b3AnthTranslatedRoute}
)

func b3AnthStreamRequest(t *testing.T, gatewayURL string, route b3AnthRoute, headers map[string]string) *http.Request {
	t.Helper()
	req, err := http.NewRequest(http.MethodPost, gatewayURL+route.path, strings.NewReader(route.body))
	if err != nil {
		t.Fatal(err)
	}
	req.Header.Set("Content-Type", "application/json")
	req.Header.Set("anthropic-version", "2023-06-01")
	for k, v := range headers {
		req.Header.Set(k, v)
	}
	return req
}

func b3AnthPostStream(t *testing.T, gatewayURL string, route b3AnthRoute, headers map[string]string) (*http.Response, string) {
	t.Helper()
	resp, err := http.DefaultClient.Do(b3AnthStreamRequest(t, gatewayURL, route, headers))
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

// b3AnthFrame is one event as a client's SSE parser sees it.
type b3AnthFrame struct {
	event, data string
}

// b3AnthFrames parses a stream the way a client does: an event ends at a
// blank line, and one the stream ends inside is dropped.
func b3AnthFrames(body string) []b3AnthFrame {
	var frames []b3AnthFrame
	var cur b3AnthFrame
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
			cur, lines = b3AnthFrame{}, nil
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

// b3AnthStreamError is the error a stream ended with: its last event must be
// the error, whole and parseable, as an Anthropic error event.
func b3AnthStreamError(t *testing.T, body string) (code, message string) {
	t.Helper()
	frames := b3AnthFrames(body)
	if len(frames) == 0 {
		t.Fatalf("no events in the stream:\n%s", body)
	}
	last := frames[len(frames)-1]
	var payload struct {
		Error struct {
			Type    string `json:"type"`
			Code    any    `json:"code"`
			Message string `json:"message"`
		} `json:"error"`
	}
	if err := json.Unmarshal([]byte(last.data), &payload); err != nil || payload.Error.Message == "" {
		t.Fatalf("stream did not end with a readable error event; last event %q %q:\n%s", last.event, last.data, body)
	}
	if strings.HasPrefix(last.data, `{"type":"error"`) && last.event != "error" {
		t.Fatalf("error payload sent without event: error, which the Anthropic SDK skips:\n%s", body)
	}
	if code, ok := payload.Error.Code.(string); ok && code != "" {
		return code, payload.Error.Message
	}
	return payload.Error.Type, payload.Error.Message
}

// b3AnthAssertNotFinished fails when a stream that failed tells the client it
// finished.
func b3AnthAssertNotFinished(t *testing.T, body string) {
	t.Helper()
	for _, frame := range b3AnthFrames(body) {
		if frame.event == "message_stop" {
			t.Errorf("a failed stream sent its finishing event %q%q:\n%s", frame.event, frame.data, body)
		}
	}
}

// b3AnthCapturePlugin records what the post-plugins were given: the status
// the request log records.
type b3AnthCapturePlugin struct {
	status atomic.Int32
	runs   atomic.Int32
}

func (p *b3AnthCapturePlugin) Name() string  { return "b3_capture" }
func (p *b3AnthCapturePlugin) Priority() int { return 100 }
func (p *b3AnthCapturePlugin) ProcessRequest(context.Context, *models.RequestContext) pipeline.PluginResult {
	return pipeline.ResultContinue()
}
func (p *b3AnthCapturePlugin) ProcessResponse(_ context.Context, rc *models.RequestContext) pipeline.PluginResult {
	p.runs.Add(1)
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
func TestB3AnthropicStreamAtDeadlineEndsWithAnErrorEvent(t *testing.T) {
	for _, route := range b3AnthRoutes {
		t.Run(route.name, func(t *testing.T) {
			capture := &b3AnthCapturePlugin{}
			upstream, _ := b3AnthStreamingUpstream(t, b3AnthUpstreamStalls)
			gateway := b3AnthStreamingGateway(t, upstream.URL, capture)

			resp, body := b3AnthPostStream(t, gateway, route, map[string]string{"x-agentcc-timeout": "300ms"})

			if resp.StatusCode != http.StatusOK {
				t.Fatalf("status = %d, want the 200 the stream started with", resp.StatusCode)
			}
			if code, message := b3AnthStreamError(t, body); !strings.Contains(message, "timed out") {
				t.Errorf("error = %s %q, want a timeout", code, message)
			}
			b3AnthAssertNotFinished(t, body)
			if got := capture.status.Load(); got != http.StatusGatewayTimeout {
				t.Errorf("request recorded as %d, want 504", got)
			}
		})
	}
}

// b3AnthSlowWriter keeps the handler busy writing, so the deadline lands
// while it is away from its select. Every channel is then ready at once when
// it comes back: the translator's message_stop, sent when the chunk channel
// closes, must not end the stream as a finished one.
type b3AnthSlowWriter struct {
	*httptest.ResponseRecorder
}

func (w *b3AnthSlowWriter) Write(b []byte) (int, error) {
	time.Sleep(3 * time.Millisecond)
	return w.ResponseRecorder.Write(b)
}

func (w *b3AnthSlowWriter) Flush() {}

func TestB3AnthropicStreamAtDeadlineWhileTheHandlerIsBusy(t *testing.T) {
	upstream, _ := b3AnthStreamingUpstream(t, b3AnthUpstreamTrickles)
	srv := b3AnthStreamingServer(t, upstream.URL)

	for _, route := range b3AnthRoutes {
		t.Run(route.name, func(t *testing.T) {
			for i := range 20 {
				w := &b3AnthSlowWriter{httptest.NewRecorder()}
				srv.httpServer.Handler.ServeHTTP(w, b3AnthStreamRequest(t, "", route, map[string]string{"x-agentcc-timeout": "60ms"}))

				body := w.Body.String()
				b3AnthAssertNotFinished(t, body)
				if code, _ := b3AnthStreamError(t, body); code != models.ErrTypeGatewayTimeout {
					t.Fatalf("run %d: stream ended with %q, want a gateway timeout", i, code)
				}
			}
		})
	}
}

// An upstream that drops the connection is an upstream failure, wherever in
// the stream it happens, and must not be dressed up as a finished stream.
func TestB3AnthropicStreamCutByTheUpstreamEndsWithAnErrorEvent(t *testing.T) {
	cuts := map[string]b3AnthUpstreamEnd{
		"between events":         b3AnthUpstreamDrops,
		"inside an event":        b3AnthUpstreamDropsMidEvent,
		"inside the final event": b3AnthUpstreamDropsInTerminal,
	}
	for cutName, cut := range cuts {
		for _, route := range b3AnthRoutes {
			t.Run(cutName+"/"+route.name, func(t *testing.T) {
				capture := &b3AnthCapturePlugin{}
				upstream, _ := b3AnthStreamingUpstream(t, cut)
				gateway := b3AnthStreamingGateway(t, upstream.URL, capture)

				_, body := b3AnthPostStream(t, gateway, route, nil)

				b3AnthStreamError(t, body)
				b3AnthAssertNotFinished(t, body)
				if got := capture.status.Load(); got < http.StatusBadGateway {
					t.Errorf("request recorded as %d, want an upstream failure", got)
				}
			})
		}
	}
}

// The native relay never forwards the event a cut split: run into the error
// event, its partial bytes would hide that event from the client's parser.
func TestB3AnthropicNativeRelayDropsTheCutOffEvent(t *testing.T) {
	for name, cut := range map[string]b3AnthUpstreamEnd{
		"inside an event":        b3AnthUpstreamDropsMidEvent,
		"inside the final event": b3AnthUpstreamDropsInTerminal,
	} {
		t.Run(name, func(t *testing.T) {
			upstream, _ := b3AnthStreamingUpstream(t, cut)
			gateway := b3AnthStreamingGateway(t, upstream.URL)

			_, body := b3AnthPostStream(t, gateway, b3AnthNativeRoute, nil)

			stream := b3AnthUpstreamStreams["/messages"]
			partial := stream.midEvent
			if cut == b3AnthUpstreamDropsInTerminal {
				partial = "event: message_stop\n"
			}
			if strings.Contains(body, partial+"event: error") || strings.HasSuffix(strings.TrimSuffix(body, "\n\n"), partial) {
				t.Errorf("the cut-off event was forwarded:\n%s", body)
			}
			if !strings.HasPrefix(body, stream.head) {
				t.Errorf("the whole events before the cut were not relayed:\n%s", body)
			}
		})
	}
}

// An error the upstream reports in its own stream reaches the client as the
// upstream sent it, and the request is recorded as the failure it was.
func TestB3AnthropicUpstreamErrorEventIsRecorded(t *testing.T) {
	capture := &b3AnthCapturePlugin{}
	upstream, _ := b3AnthStreamingUpstream(t, b3AnthUpstreamSendsError)
	gateway := b3AnthStreamingGateway(t, upstream.URL, capture)

	_, body := b3AnthPostStream(t, gateway, b3AnthNativeRoute, nil)

	if !strings.HasSuffix(body, b3AnthUpstreamStreams["/messages"].errorEvent) {
		t.Errorf("upstream error event not relayed as sent:\n%s", body)
	}
	if got := capture.status.Load(); got != http.StatusBadGateway {
		t.Errorf("request recorded as %d, want 502", got)
	}
}

// x-agentcc-include-metadata puts the cost on message_stop, where the SDKs
// keep it as an extra field.
func TestB3AnthropicStreamMetadataOnTheTerminalEvent(t *testing.T) {
	upstream, _ := b3AnthStreamingUpstream(t, b3AnthUpstreamFinishes)
	gateway := b3AnthStreamingGateway(t, upstream.URL, &metadataPostPlugin{})

	for _, route := range b3AnthRoutes {
		t.Run(route.name, func(t *testing.T) {
			_, body := b3AnthPostStream(t, gateway, route, map[string]string{"x-agentcc-include-metadata": "true"})

			var data string
			for _, frame := range b3AnthFrames(body) {
				if frame.event == "message_stop" {
					data = frame.data
				}
			}
			var payload struct {
				Type     string                        `json:"type"`
				Metadata *models.AgentccStreamMetadata `json:"agentcc_metadata"`
			}
			if err := json.Unmarshal([]byte(data), &payload); err != nil {
				t.Fatalf("terminal event is not JSON: %v\n%s", err, body)
			}
			if payload.Metadata == nil || payload.Metadata.Cost != 0.0045 {
				t.Fatalf("terminal event carries %+v, want agentcc_metadata with cost 0.0045:\n%s", payload.Metadata, body)
			}
			if payload.Type != "message_stop" {
				t.Errorf("terminal event type = %q, want message_stop kept:\n%s", payload.Type, body)
			}
		})
	}
}

// Without the header, the stream goes out as the upstream sent it.
func TestB3AnthropicStreamUnchangedWithoutMetadataHeader(t *testing.T) {
	upstream, _ := b3AnthStreamingUpstream(t, b3AnthUpstreamFinishes)
	gateway := b3AnthStreamingGateway(t, upstream.URL, &metadataPostPlugin{})

	for _, route := range b3AnthRoutes {
		t.Run(route.name, func(t *testing.T) {
			_, body := b3AnthPostStream(t, gateway, route, nil)
			if strings.Contains(body, "agentcc_metadata") {
				t.Fatalf("metadata sent without the header:\n%s", body)
			}
		})
	}
	stream := b3AnthUpstreamStreams["/messages"]
	if _, body := b3AnthPostStream(t, gateway, b3AnthNativeRoute, nil); body != stream.head+stream.tail {
		t.Errorf("relayed stream differs from the upstream's:\n got %q\nwant %q", body, stream.head+stream.tail)
	}
}

// A stream ends when its upstream does, and a finished stream reports no
// error.
func TestB3AnthropicStreamEndsWhenTheUpstreamDoes(t *testing.T) {
	for _, route := range b3AnthRoutes {
		t.Run(route.name, func(t *testing.T) {
			capture := &b3AnthCapturePlugin{}
			upstream, _ := b3AnthStreamingUpstream(t, b3AnthUpstreamFinishes)
			gateway := b3AnthStreamingGateway(t, upstream.URL, capture)

			start := time.Now()
			_, body := b3AnthPostStream(t, gateway, route, map[string]string{"x-agentcc-timeout": "5s"})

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

// b3AnthSlowPostPlugin stands in for a post-stage plugin that makes a
// network call.
type b3AnthSlowPostPlugin struct{}

func (b3AnthSlowPostPlugin) Name() string  { return "b3_slow_post" }
func (b3AnthSlowPostPlugin) Priority() int { return 100 }
func (b3AnthSlowPostPlugin) ProcessRequest(context.Context, *models.RequestContext) pipeline.PluginResult {
	return pipeline.ResultContinue()
}
func (b3AnthSlowPostPlugin) ProcessResponse(context.Context, *models.RequestContext) pipeline.PluginResult {
	time.Sleep(400 * time.Millisecond)
	return pipeline.ResultContinue()
}

// The terminal event waits for the post-plugins only when it carries their
// result. SDK helpers return the final response on that event, so holding it
// for every caller would add the post-plugins' time to every stream.
func TestB3AnthropicTerminalEventWaitsForPostPluginsOnlyForMetadata(t *testing.T) {
	upstream, _ := b3AnthStreamingUpstream(t, b3AnthUpstreamFinishes)
	gateway := b3AnthStreamingGateway(t, upstream.URL, b3AnthSlowPostPlugin{})

	timeToTerminal := func(t *testing.T, route b3AnthRoute, headers map[string]string) time.Duration {
		start := time.Now()
		resp, err := http.DefaultClient.Do(b3AnthStreamRequest(t, gateway, route, headers))
		if err != nil {
			t.Fatal(err)
		}
		defer resp.Body.Close()
		reader := bufio.NewReader(resp.Body)
		for {
			line, err := reader.ReadString('\n')
			if strings.HasPrefix(line, "event: message_stop") {
				return time.Since(start)
			}
			if err != nil {
				t.Fatalf("no terminal event: %v", err)
			}
		}
	}
	for _, route := range b3AnthRoutes {
		t.Run(route.name, func(t *testing.T) {
			if got := timeToTerminal(t, route, nil); got > 200*time.Millisecond {
				t.Errorf("without metadata the terminal event took %v, want it before the 400ms post-plugin", got)
			}
			if got := timeToTerminal(t, route, map[string]string{"x-agentcc-include-metadata": "true"}); got < 400*time.Millisecond {
				t.Errorf("with metadata the terminal event took %v, want it after the 400ms post-plugin", got)
			}
		})
	}
}

// The relay stops at the terminal event, but must still read the upstream to
// its end: closed early, the transport drops the connection, and every
// streamed call pays for a new TCP and TLS handshake.
func TestB3AnthropicStreamRelayKeepsTheUpstreamConnection(t *testing.T) {
	upstream, conns := b3AnthStreamingUpstream(t, b3AnthUpstreamFinishes)
	gateway := b3AnthStreamingGateway(t, upstream.URL)

	for range 4 {
		b3AnthPostStream(t, gateway, b3AnthNativeRoute, nil)
	}
	seen, ok := conns.Load("/v1/messages")
	if !ok {
		t.Fatal("the upstream saw no /v1/messages stream")
	}
	count := 0
	seen.(*sync.Map).Range(func(any, any) bool { count++; return true })
	if count != 1 {
		t.Errorf("four streamed calls used %d upstream connections, want 1", count)
	}
}

func TestB3AnthropicStreamEndError(t *testing.T) {
	gone, cancel := context.WithCancel(context.Background())
	cancel()
	if got := anthropicStreamEndError(gone, context.Canceled); got != nil {
		t.Errorf("client left: got %v, want nil", got)
	}

	late, cancelLate := context.WithDeadline(context.Background(), time.Now().Add(-time.Second))
	defer cancelLate()
	if got := anthropicStreamEndError(late, io.ErrUnexpectedEOF); got == nil || got.Status != http.StatusGatewayTimeout {
		t.Errorf("deadline passed: got %v, want a 504", got)
	}

	live := context.Background()
	if got := anthropicStreamEndError(live, io.ErrUnexpectedEOF); got == nil || got.Status != http.StatusBadGateway {
		t.Errorf("upstream cut: got %v, want a 502", got)
	}
	if got := anthropicStreamEndError(live, fmt.Errorf("read: %w", context.DeadlineExceeded)); got == nil || got.Status != http.StatusGatewayTimeout {
		t.Errorf("provider ceiling: got %v, want a 504", got)
	}
	if got := anthropicStreamEndError(live, streaming.ErrEventTooLarge); got == nil || got.Status != http.StatusBadGateway {
		t.Errorf("oversized event: got %v, want a 502", got)
	}
}

func TestB3AnthropicUpstreamStreamError(t *testing.T) {
	for payload, want := range map[string]string{
		`{"type":"error","error":{"type":"overloaded_error","message":"Overloaded"}}`: "Overloaded",
		`{"type":"error","message":"boom"}`:                                           "boom",
		`not json`:                                                                    "upstream reported an error in the stream",
	} {
		if got := anthropicUpstreamStreamError([]byte(payload)); got.Status != http.StatusBadGateway || got.Message != want {
			t.Errorf("%s: got %d %q, want 502 %q", payload, got.Status, got.Message, want)
		}
	}
}

func TestB3AnthropicWithStreamMetadata(t *testing.T) {
	meta := &models.AgentccStreamMetadata{Cost: 0.5, LatencyMs: 12}
	stop, _ := streaming.NewEventReader(strings.NewReader("event: message_stop\ndata: {\"type\":\"message_stop\"}\n\n")).Next()

	if got := string(anthropicWithStreamMetadata(stop, nil)); got != string(stop.Raw) {
		t.Errorf("nil metadata changed the event: %q", got)
	}
	got := string(anthropicWithStreamMetadata(stop, meta))
	want := "event: message_stop\ndata: {\"type\":\"message_stop\",\"agentcc_metadata\":{\"cost\":0.5,\"latency_ms\":12}}\n\n"
	if got != want {
		t.Errorf("got %q\nwant %q", got, want)
	}
	empty, _ := streaming.NewEventReader(strings.NewReader("event: message_stop\ndata: {}\n\n")).Next()
	if got := string(anthropicWithStreamMetadata(empty, meta)); got != "event: message_stop\ndata: {\"agentcc_metadata\":{\"cost\":0.5,\"latency_ms\":12}}\n\n" {
		t.Errorf("empty object: got %q", got)
	}
	notObject, _ := streaming.NewEventReader(strings.NewReader("event: message_stop\ndata: [1]\n\n")).Next()
	if got := string(anthropicWithStreamMetadata(notObject, meta)); got != string(notObject.Raw) {
		t.Errorf("non-object payload changed: %q", got)
	}
}

// The error event is Anthropic's, the frame its SDKs raise on.
func TestB3AnthropicStreamErrorEventShape(t *testing.T) {
	frame := anthropicfmt.StreamErrorEvent(models.ErrUpstreamProvider(0, "connection reset"))
	frames := b3AnthFrames(string(frame))
	if len(frames) != 1 || frames[0].event != "error" {
		t.Fatalf("frame = %q, want one event: error", frame)
	}
	var payload struct {
		Type  string `json:"type"`
		Error struct {
			Type    string `json:"type"`
			Message string `json:"message"`
		} `json:"error"`
	}
	if err := json.Unmarshal([]byte(frames[0].data), &payload); err != nil || payload.Type != "error" || payload.Error.Type == "" || payload.Error.Message == "" {
		t.Errorf("frame data = %q (%v), want {type:error,error:{type,message}}", frames[0].data, err)
	}
}
