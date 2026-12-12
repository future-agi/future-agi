package server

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
	"testing/iotest"
	"testing/synctest"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/auth"
	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/modeldb"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
	authplugin "github.com/futureagi/agentcc-gateway/internal/plugins/auth"
	"github.com/futureagi/agentcc-gateway/internal/plugins/cost"
	"github.com/futureagi/agentcc-gateway/internal/plugins/logging"
	"github.com/futureagi/agentcc-gateway/internal/providers"
	"github.com/futureagi/agentcc-gateway/internal/tokenizer"
)

// upstreamStream is what a fake upstream sends on one route: the events
// before the point where a test intervenes, the events that finish the
// stream, and the fragments a test cuts the stream at.
type upstreamStream struct {
	head, tail string
	midEvent   string // the head, then part of the next event
	inTerminal string // everything up to the middle of the terminal event
	errorEvent string // an error the upstream reports in its own stream
}

// chatUsageChunk is sent by an OpenAI-format upstream only when the request
// asks for it with stream_options.include_usage.
const chatUsageChunk = "data: {\"id\":\"c1\",\"object\":\"chat.completion.chunk\",\"created\":1,\"model\":\"gpt-4o\",\"choices\":[],\"usage\":{\"prompt_tokens\":5,\"completion_tokens\":2,\"total_tokens\":7}}\n\n"

var upstreamStreams = map[string]upstreamStream{
	"/messages": {
		head: "event: message_start\ndata: {\"type\":\"message_start\",\"message\":{\"id\":\"msg_1\",\"type\":\"message\",\"role\":\"assistant\",\"model\":\"claude-sonnet-5-5\",\"content\":[],\"usage\":{\"input_tokens\":5,\"output_tokens\":1}}}\n\n" +
			"event: content_block_start\ndata: {\"type\":\"content_block_start\",\"index\":0,\"content_block\":{\"type\":\"text\",\"text\":\"\"}}\n\n" +
			"event: content_block_delta\ndata: {\"type\":\"content_block_delta\",\"index\":0,\"delta\":{\"type\":\"text_delta\",\"text\":\"hello there\"}}\n\n",
		tail: "event: content_block_delta\ndata: {\"type\":\"content_block_delta\",\"index\":0,\"delta\":{\"type\":\"text_delta\",\"text\":\"!\"}}\n\n" +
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
			chatUsageChunk +
			"data: [DONE]\n\n",
		midEvent: "data: {\"id\":\"c1\",\"object\":\"chat.completion.chunk\",\"cre",
		// [DONE] is only a sentinel; the chunk that finishes a chat stream is
		// the one with its finish_reason.
		inTerminal: "data: {\"id\":\"c1\",\"object\":\"chat.completion.chunk\",\"created\":1,\"model\":\"gpt-4o\",\"choices\":[{\"index\":0,\"delta\":{},\"finish_re",
	},
	":streamGenerateContent": {
		head:       "data: {\"candidates\":[{\"content\":{\"role\":\"model\",\"parts\":[{\"text\":\"hi\"}]}}],\"modelVersion\":\"gemini-3.7-flash\"}\n\n",
		tail:       "data: {\"candidates\":[{\"content\":{\"role\":\"model\",\"parts\":[{\"text\":\"!\"}]},\"finishReason\":\"STOP\"}],\"usageMetadata\":{\"promptTokenCount\":4,\"candidatesTokenCount\":2,\"totalTokenCount\":6},\"modelVersion\":\"gemini-3.7-flash\"}\n\n",
		midEvent:   "data: {\"candidates\":[{\"content\":{\"ro",
		inTerminal: "data: {\"candidates\":[{\"content\":{\"role\":\"model\",\"parts\":[{\"text\":\"!\"}]},\"finishR",
		errorEvent: "data: {\"error\":{\"code\":500,\"message\":\"backend exploded\",\"status\":\"INTERNAL\"}}\n\n",
	},
	"/audio/speech": {
		head: "audio-bytes-1",
		tail: "audio-bytes-2",
	},
	"/responses": {
		head: "event: response.created\ndata: {\"type\":\"response.created\",\"sequence_number\":0,\"response\":{\"id\":\"resp_1\",\"status\":\"in_progress\",\"model\":\"gpt-4o\"}}\n\n" +
			"event: response.output_text.delta\ndata: {\"type\":\"response.output_text.delta\",\"sequence_number\":1,\"delta\":\"hi\"}\n\n",
		tail:       "event: response.completed\ndata: {\"type\":\"response.completed\",\"sequence_number\":2,\"response\":{\"id\":\"resp_1\",\"status\":\"completed\",\"model\":\"gpt-4o\",\"usage\":{\"input_tokens\":11,\"output_tokens\":7,\"total_tokens\":18}}}\n\n",
		midEvent:   "event: response.output_text.delta\ndata: {\"type\":\"response.outp",
		inTerminal: "event: response.completed\ndata: {\"type\":\"response.completed\",\"sequence_number\":2,\"response\":{\"id\":\"resp_1\",\"status\":\"comp",
		errorEvent: "event: error\ndata: {\"type\":\"error\",\"code\":\"server_error\",\"message\":\"upstream exploded\",\"param\":null}\n\n",
	},
}

// anthropicUpstreamRejection is the 429 body an Anthropic upstream sends.
const anthropicUpstreamRejection = `{"type":"error","error":{"type":"rate_limit_error","message":"slow down"}}`

type upstreamEnd int

const (
	upstreamFinishes            upstreamEnd = iota
	upstreamStalls                          // until the gateway gives up on it
	upstreamDrops                           // the connection, between events
	upstreamDropsMidEvent                   // the connection, inside an event
	upstreamDropsInTerminal                 // the connection, inside the last event
	upstreamSendsError                      // an error event, then closes
	upstreamTrickles                        // one chunk every few milliseconds, for ever
	upstreamRejects                         // with a 429, before any chunk
	upstreamStallsBeforeHeaders             // before its status line, until the gateway gives up on it
	upstreamEndsEarly                       // closes cleanly (EOF) before its terminal event
)

// streamingUpstream serves the stream for whichever route the gateway calls,
// ended as end says. It records the connection each stream arrived on.
func streamingUpstream(t *testing.T, end upstreamEnd) (*httptest.Server, *sync.Map) {
	t.Helper()
	conns := &sync.Map{} // path → *sync.Map of remote addresses; "include_usage <path>" → true
	ts := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		var stream upstreamStream
		for suffix, s := range upstreamStreams {
			if strings.HasSuffix(r.URL.Path, suffix) {
				stream = s
			}
		}
		if stream.head == "" {
			io.WriteString(w, `{"data":[]}`) // the startup connectivity check
			return
		}
		if end == upstreamRejects {
			w.Header().Set("Content-Type", "application/json")
			w.WriteHeader(http.StatusTooManyRequests)
			if strings.HasSuffix(r.URL.Path, "/messages") {
				io.WriteString(w, anthropicUpstreamRejection)
				return
			}
			io.WriteString(w, `{"error":{"message":"slow down","type":"rate_limit_error","code":"rate_limited"}}`)
			return
		}
		if end == upstreamStallsBeforeHeaders {
			// The server notices the gateway hang up only once the body is read.
			_, _ = io.Copy(io.Discard, r.Body)
			select {
			case <-r.Context().Done():
			case <-time.After(10 * time.Second):
			}
			return
		}
		seen, _ := conns.LoadOrStore(r.URL.Path, &sync.Map{})
		seen.(*sync.Map).Store(r.RemoteAddr, true)
		body, _ := io.ReadAll(r.Body)
		if strings.Contains(string(body), `"include_usage":true`) {
			conns.Store("include_usage "+r.URL.Path, true)
		} else {
			stream.tail = strings.Replace(stream.tail, chatUsageChunk, "", 1)
		}

		contentType := "text/event-stream"
		if strings.HasSuffix(r.URL.Path, "/audio/speech") {
			contentType = "audio/mpeg"
		}
		w.Header().Set("Content-Type", contentType)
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
		case upstreamStalls:
			select {
			case <-r.Context().Done():
			case <-time.After(10 * time.Second):
			}
		case upstreamDrops:
			drop("")
		case upstreamDropsMidEvent:
			drop(stream.midEvent)
		case upstreamDropsInTerminal:
			drop(stream.inTerminal)
		case upstreamSendsError:
			io.WriteString(w, stream.errorEvent)
		case upstreamEndsEarly:
			// Clean EOF after the head, with no terminal event.
		case upstreamTrickles:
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

func streamingServer(t *testing.T, upstreamURL string, plugins ...pipeline.Plugin) *Server {
	t.Helper()
	cfg := config.DefaultConfig()
	cfg.Providers["anthropic"] = config.ProviderConfig{
		BaseURL: upstreamURL, APIKey: "test-key", APIFormat: "anthropic",
		Models: []string{"claude-sonnet-5-5"},
	}
	cfg.Providers["openai"] = config.ProviderConfig{
		BaseURL: upstreamURL, APIKey: "test-key", APIFormat: "openai",
		Models: []string{"gpt-4o", "tts-1"},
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

// streamingGateway serves the full handler chain from a real http.Server, so
// the timeouts and write deadlines a client meets are the real ones.
func streamingGateway(t *testing.T, upstreamURL string, plugins ...pipeline.Plugin) string {
	t.Helper()
	srv := streamingServer(t, upstreamURL, plugins...)
	ts := httptest.NewUnstartedServer(srv.httpServer.Handler)
	ts.Config.ReadHeaderTimeout = srv.httpServer.ReadHeaderTimeout
	ts.Config.ReadTimeout = srv.httpServer.ReadTimeout
	ts.Config.WriteTimeout = srv.httpServer.WriteTimeout
	ts.Config.IdleTimeout = srv.httpServer.IdleTimeout
	ts.Start()
	t.Cleanup(ts.Close)
	return ts.URL
}

type streamRoute struct {
	name, path, body string
}

var (
	chatRoute            = streamRoute{"chat", "/v1/chat/completions", `{"model":"gpt-4o","stream":true,"messages":[{"role":"user","content":"hi"}]}`}
	nativeRoute          = streamRoute{"messages native", "/v1/messages", `{"model":"claude-sonnet-5-5","max_tokens":32,"stream":true,"messages":[{"role":"user","content":"hi"}]}`}
	translatedRoute      = streamRoute{"messages translated", "/v1/messages", `{"model":"gpt-4o","max_tokens":32,"stream":true,"messages":[{"role":"user","content":"hi"}]}`}
	responsesRoute       = streamRoute{"responses", "/v1/responses", `{"model":"gpt-4o","stream":true,"input":"hi"}`}
	completionsRoute     = streamRoute{"completions", "/v1/completions", `{"model":"gpt-4o","prompt":"hi","stream":true}`}
	genaiNativeRoute     = streamRoute{"genai native", "/v1beta/models/gemini-3.7-flash:streamGenerateContent", `{"contents":[{"role":"user","parts":[{"text":"hi"}]}]}`}
	genaiTranslatedRoute = streamRoute{"genai translated", "/v1beta/models/gpt-4o:streamGenerateContent", `{"contents":[{"role":"user","parts":[{"text":"hi"}]}]}`}
	speechRoute          = streamRoute{"speech", "/v1/audio/speech/stream", `{"model":"tts-1","input":"hello","voice":"alloy"}`}

	// Every route that streams: each must end a failed stream with an error.
	streamRoutes = []streamRoute{chatRoute, nativeRoute, translatedRoute, responsesRoute, completionsRoute, genaiNativeRoute, genaiTranslatedRoute, speechRoute}
	// The routes whose upstream stream is text events, which a cut can split.
	eventRoutes = []streamRoute{chatRoute, nativeRoute, translatedRoute, responsesRoute, completionsRoute, genaiNativeRoute, genaiTranslatedRoute}
)

func streamRequest(t *testing.T, gatewayURL string, route streamRoute, headers map[string]string) *http.Request {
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

func postStream(t *testing.T, gatewayURL string, route streamRoute, headers map[string]string) (*http.Response, string) {
	t.Helper()
	resp, err := http.DefaultClient.Do(streamRequest(t, gatewayURL, route, headers))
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

// sseFrame is one event as a client's SSE parser sees it.
type sseFrame struct {
	event, data string
}

// sseFrames parses a stream the way a client does: an event ends at a blank
// line, and one the stream ends inside is dropped.
func sseFrames(body string) []sseFrame {
	var frames []sseFrame
	var cur sseFrame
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
			cur, lines = sseFrame{}, nil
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

// streamError is the error a stream ended with: its last event must be the
// error, whole and parseable, in whichever form its route uses — an OpenAI
// data line with an error object, or an error event.
func streamError(t *testing.T, body string) (code, message string) {
	t.Helper()
	frames := sseFrames(body)
	if len(frames) == 0 {
		t.Fatalf("no events in the stream:\n%s", body)
	}
	last := frames[len(frames)-1]
	var payload struct {
		Error struct {
			Type    string `json:"type"`
			Code    any    `json:"code"` // a string, or a number in a GenAI stream
			Status  string `json:"status"`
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
	if payload.Error.Status != "" {
		return payload.Error.Status, payload.Error.Message
	}
	return payload.Error.Type, payload.Error.Message
}

// assertNotFinished fails when a stream that failed tells the client it finished.
func assertNotFinished(t *testing.T, body string) {
	t.Helper()
	for _, frame := range sseFrames(body) {
		if frame.data == "[DONE]" || frame.event == "message_stop" || frame.event == "response.completed" ||
			strings.Contains(frame.data, `"done":true`) || strings.Contains(frame.data, `"finishReason":"STOP"`) {
			t.Errorf("a failed stream sent its finishing event %q%q:\n%s", frame.event, frame.data, body)
		}
	}
}

// capturePlugin records what the post-plugins were given: the usage the cost
// plugin prices, and the status the request log records.
type capturePlugin struct {
	usage     atomic.Pointer[models.Usage]
	status    atomic.Int32
	runs      atomic.Int32
	estimated atomic.Bool
}

func (p *capturePlugin) Name() string  { return "capture" }
func (p *capturePlugin) Priority() int { return 100 }
func (p *capturePlugin) ProcessRequest(context.Context, *models.RequestContext) pipeline.PluginResult {
	return pipeline.ResultContinue()
}
func (p *capturePlugin) ProcessResponse(_ context.Context, rc *models.RequestContext) pipeline.PluginResult {
	p.runs.Add(1)
	p.estimated.Store(rc.Metadata[usageEstimatedKey] == "true")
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
func TestStreamAtDeadlineEndsWithAnErrorEvent(t *testing.T) {
	for _, route := range streamRoutes {
		t.Run(route.name, func(t *testing.T) {
			capture := &capturePlugin{}
			upstream, _ := streamingUpstream(t, upstreamStalls)
			gateway := streamingGateway(t, upstream.URL, capture)

			resp, body := postStream(t, gateway, route, map[string]string{"x-agentcc-timeout": "300ms"})

			if resp.StatusCode != http.StatusOK {
				t.Fatalf("status = %d, want the 200 the stream started with", resp.StatusCode)
			}
			if code, message := streamError(t, body); !strings.Contains(message, "timed out") {
				t.Errorf("error = %s %q, want a timeout", code, message)
			}
			assertNotFinished(t, body)
			if got := capture.status.Load(); got != http.StatusGatewayTimeout {
				t.Errorf("request recorded as %d, want 504", got)
			}
		})
	}
}

// slowWriter keeps the handler busy writing, so the deadline lands while it
// is away from its select. Every channel is then ready at once when it comes
// back: the closed chunk channel must not read as a finished stream.
type slowWriter struct {
	*httptest.ResponseRecorder
}

func (w *slowWriter) Write(b []byte) (int, error) {
	time.Sleep(3 * time.Millisecond)
	return w.ResponseRecorder.Write(b)
}

func (w *slowWriter) Flush() {}

func TestStreamAtDeadlineWhileTheHandlerIsBusy(t *testing.T) {
	upstream, _ := streamingUpstream(t, upstreamTrickles)
	srv := streamingServer(t, upstream.URL)

	for i := range 20 {
		w := &slowWriter{httptest.NewRecorder()}
		srv.httpServer.Handler.ServeHTTP(w, streamRequest(t, "", chatRoute, map[string]string{"x-agentcc-timeout": "60ms"}))

		body := w.Body.String()
		assertNotFinished(t, body)
		if code, _ := streamError(t, body); code != models.ErrTypeGatewayTimeout {
			t.Fatalf("run %d: stream ended with %q, want a gateway timeout", i, code)
		}
	}
}

// An upstream that drops the connection is an upstream failure, wherever in
// the stream it happens, and must not be dressed up as a finished stream.
func TestStreamCutByTheUpstreamEndsWithAnErrorEvent(t *testing.T) {
	cuts := map[string]upstreamEnd{
		"between events":         upstreamDrops,
		"inside an event":        upstreamDropsMidEvent,
		"inside the final event": upstreamDropsInTerminal,
	}
	for cutName, cut := range cuts {
		routes := eventRoutes
		if cut == upstreamDrops {
			routes = streamRoutes
		}
		for _, route := range routes {
			t.Run(cutName+"/"+route.name, func(t *testing.T) {
				capture := &capturePlugin{}
				upstream, _ := streamingUpstream(t, cut)
				gateway := streamingGateway(t, upstream.URL, capture)

				_, body := postStream(t, gateway, route, nil)

				streamError(t, body)
				assertNotFinished(t, body)
				if got := capture.status.Load(); got < http.StatusBadGateway {
					t.Errorf("request recorded as %d, want an upstream failure", got)
				}
			})
		}
	}
}

// assertMappedStreamError checks the entire client stream, including bytes a
// client would discard after the last complete event. The Responses route
// reports the gateway's mapped provider rejection; the other native routes
// report the generic stream failure message.
func assertMappedStreamError(t *testing.T, body, head, event, code, providerText string) {
	t.Helper()
	if strings.Contains(body, providerText) || !strings.HasPrefix(body, head) {
		t.Fatalf("unexpected relayed bytes: %q", body)
	}
	rest := body[len(head):]
	frames := sseFrames(rest)
	if len(frames) != 1 || frames[0].event != event || !strings.HasSuffix(rest, "\n\n") {
		t.Fatalf("want one %q error frame after the relayed events, got %q", event, rest)
	}
	wantMessage := "upstream reported an error in the stream"
	if code == "provider_502" {
		wantMessage = models.UpstreamRejection(http.StatusBadGateway).Message
	}
	var got, message string
	if event == "response.failed" {
		var failed struct {
			Response struct {
				Error models.ErrorDetail `json:"error"`
			} `json:"response"`
		}
		if err := json.Unmarshal([]byte(frames[0].data), &failed); err != nil {
			t.Fatalf("unreadable response.failed event %q: %v", frames[0].data, err)
		}
		got, message = failed.Response.Error.Code, failed.Response.Error.Message
	} else {
		got, message = streamError(t, rest)
	}
	if got != code || message != wantMessage {
		t.Errorf("mapped error = %q %q, want %q and %q", got, message, code, wantMessage)
	}
}

// A native relay records the failure reported by the upstream event.
func TestUpstreamErrorEventIsRecorded(t *testing.T) {
	for _, tc := range []struct {
		route                     streamRoute
		event, code, providerText string
	}{
		{nativeRoute, "error", "upstream_error", "Overloaded"},
		{responsesRoute, "error", "provider_502", "upstream exploded"},
		{genaiNativeRoute, "", "INTERNAL", "backend exploded"},
	} {
		t.Run(tc.route.name, func(t *testing.T) {
			capture := &capturePlugin{}
			upstream, _ := streamingUpstream(t, upstreamSendsError)
			gateway := streamingGateway(t, upstream.URL, capture)

			_, body := postStream(t, gateway, tc.route, nil)

			assertMappedStreamError(t, body, upstreamStreamFor(tc.route).head, tc.event, tc.code, tc.providerText)
			if got := capture.status.Load(); got != http.StatusBadGateway {
				t.Errorf("request recorded as %d, want 502", got)
			}
		})
	}
}

// A clean EOF before the terminal event ends every event stream with one
// gateway error event and records a 502 failure, rather than finishing as 200.
func TestStreamCleanEOFBeforeTerminalEventEndsWithAnErrorEvent(t *testing.T) {
	for _, route := range eventRoutes {
		t.Run(route.name, func(t *testing.T) {
			capture := &capturePlugin{}
			upstream, _ := streamingUpstream(t, upstreamEndsEarly)
			gateway := streamingGateway(t, upstream.URL, capture)

			resp, body := postStream(t, gateway, route, nil)

			if resp.StatusCode != http.StatusOK {
				t.Fatalf("status = %d, want 200", resp.StatusCode)
			}
			wantCode := "upstream_error"
			wantMessage := "upstream stream ended before completing"
			switch route {
			case responsesRoute:
				wantCode = "provider_502"
				wantMessage = models.UpstreamRejection(http.StatusBadGateway).Message
			case genaiNativeRoute, genaiTranslatedRoute:
				wantCode = "INTERNAL"
			}
			code, message := streamError(t, body)
			if code != wantCode || message != wantMessage {
				t.Errorf("error = %q %q, want %q %q\nbody:\n%s", code, message, wantCode, wantMessage, body)
			}
			assertNotFinished(t, body)
			if capture.runs.Load() != 1 || capture.status.Load() != http.StatusBadGateway {
				t.Errorf("post-plugins ran %d times with status %d, want once with 502", capture.runs.Load(), capture.status.Load())
			}
		})
	}
}

func TestNativeRelayEarlyEOFDetails(t *testing.T) {
	const truncated = "provider-truncated-tail"
	const responsesCreated = "event: response.created\ndata: {\"type\":\"response.created\",\"sequence_number\":0,\"response\":{\"id\":\"resp_1\",\"status\":\"in_progress\",\"model\":\"gpt-4o\"}}\n\n"
	const anthropicDelta = "event: message_delta\ndata: {\"type\":\"message_delta\",\"delta\":{\"stop_reason\":\"end_turn\"},\"usage\":{\"output_tokens\":2}}\n\n"
	const genaiWithUsage = "data: {\"candidates\":[{\"content\":{\"role\":\"model\",\"parts\":[{\"text\":\"hi\"}]}}],\"usageMetadata\":{\"promptTokenCount\":4,\"candidatesTokenCount\":2,\"totalTokenCount\":6},\"modelVersion\":\"gemini-3.7-flash\"}\n\n"
	const genaiUnspecified = "data: {\"candidates\":[{\"content\":{\"role\":\"model\",\"parts\":[{\"text\":\"hi\"}]},\"finishReason\":\"FINISH_REASON_UNSPECIFIED\"}],\"modelVersion\":\"gemini-3.7-flash\"}\n\n"
	wantResponses := models.UpstreamRejection(http.StatusBadGateway)

	for _, tc := range []struct {
		name        string
		route       streamRoute
		stream      string
		wantHead    string
		headers     map[string]string
		wantEvent   string
		wantCode    string
		wantMessage string
		wantTokens  int // 0 requires nil usage
	}{
		{
			name:        "responses created only",
			route:       responsesRoute,
			stream:      responsesCreated,
			wantHead:    responsesCreated,
			wantEvent:   "error",
			wantCode:    wantResponses.Code,
			wantMessage: wantResponses.Message,
			wantTokens:  0,
		},
		{
			name:        "responses sentinel without completion",
			route:       responsesRoute,
			stream:      responsesCreated + "data: [DONE]\n\n",
			wantHead:    responsesCreated,
			wantEvent:   "error",
			wantCode:    wantResponses.Code,
			wantMessage: wantResponses.Message,
			wantTokens:  0,
		},
		{
			name:        "responses unterminated delta at EOF",
			route:       responsesRoute,
			stream:      responsesCreated + "event: response.output_text.delta\ndata: {\"type\":\"response.output_text.delta\",\"delta\":\"" + truncated + "\"}",
			wantHead:    responsesCreated,
			wantEvent:   "error",
			wantCode:    wantResponses.Code,
			wantMessage: wantResponses.Message,
			wantTokens:  0,
		},
		{
			name:        "anthropic reported usage without message_stop",
			route:       nativeRoute,
			stream:      upstreamStreams["/messages"].head + anthropicDelta,
			wantHead:    upstreamStreams["/messages"].head + anthropicDelta,
			wantEvent:   "error",
			wantCode:    "upstream_error",
			wantMessage: "upstream stream ended before completing",
			wantTokens:  7,
		},
		{
			name:        "anthropic comment only",
			route:       nativeRoute,
			stream:      ": keep-alive\n\n",
			wantHead:    ": keep-alive\n\n",
			wantEvent:   "error",
			wantCode:    "upstream_error",
			wantMessage: "upstream stream ended before completing",
			wantTokens:  0,
		},
		{
			name:        "anthropic unterminated delta at EOF",
			route:       nativeRoute,
			stream:      ": keep-alive\n\n" + "event: content_block_delta\ndata: {\"type\":\"content_block_delta\",\"delta\":{\"type\":\"text_delta\",\"text\":\"" + truncated + "\"}}",
			wantHead:    ": keep-alive\n\n",
			wantEvent:   "error",
			wantCode:    "upstream_error",
			wantMessage: "upstream stream ended before completing",
			wantTokens:  0,
		},
		{
			name:        "genai chunk without finishReason or usage",
			route:       genaiNativeRoute,
			stream:      upstreamStreams[":streamGenerateContent"].head,
			wantHead:    upstreamStreams[":streamGenerateContent"].head,
			wantEvent:   "",
			wantCode:    "INTERNAL",
			wantMessage: "upstream stream ended before completing",
			wantTokens:  0,
		},
		{
			name:        "genai held chunk with metadata header and usage",
			route:       genaiNativeRoute,
			stream:      genaiWithUsage,
			wantHead:    genaiWithUsage,
			headers:     map[string]string{"x-agentcc-include-metadata": "true"},
			wantEvent:   "",
			wantCode:    "INTERNAL",
			wantMessage: "upstream stream ended before completing",
			wantTokens:  6,
		},
		{
			name:        "genai unspecified finishReason",
			route:       genaiNativeRoute,
			stream:      genaiUnspecified,
			wantHead:    genaiUnspecified,
			wantEvent:   "",
			wantCode:    "INTERNAL",
			wantMessage: "upstream stream ended before completing",
			wantTokens:  0,
		},
		{
			name:        "genai unterminated chunk at EOF",
			route:       genaiNativeRoute,
			stream:      genaiWithUsage + "data: {\"candidates\":[{\"content\":{\"parts\":[{\"text\":\"" + truncated,
			wantHead:    genaiWithUsage,
			wantEvent:   "",
			wantCode:    "INTERNAL",
			wantMessage: "upstream stream ended before completing",
			wantTokens:  6,
		},
		{
			name:        "chat reported usage without DONE",
			route:       chatRoute,
			stream:      upstreamStreams["/chat/completions"].head + chatUsageChunk,
			wantHead:    "",
			wantEvent:   "",
			wantCode:    "upstream_error",
			wantMessage: "upstream stream ended before completing",
			wantTokens:  7,
		},
	} {
		t.Run(tc.name, func(t *testing.T) {
			var received safeBuffer
			hook := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				_, _ = io.Copy(&received, r.Body)
			}))
			t.Cleanup(hook.Close)
			logs := logging.New(config.RequestLoggingConfig{Enabled: true}, nil)
			logs.SetFlusher(logging.NewLogFlusher(hook.URL, "", time.Hour, 10))
			capture := &capturePlugin{}
			gateway := gatewayForEventStream(t, tc.stream, logs, capture)

			resp, body := postStream(t, gateway, tc.route, tc.headers)
			logs.Close()

			if resp.StatusCode != http.StatusOK || strings.Contains(body, truncated) || strings.Contains(body, "agentcc_metadata") {
				t.Fatalf("unexpected stream: status=%d body=%q", resp.StatusCode, body)
			}
			assertNotFinished(t, body)
			if tc.wantHead != "" {
				rest, ok := strings.CutPrefix(body, tc.wantHead)
				if !ok {
					t.Fatalf("relayed prefix mismatch:\n got %q\nwant prefix %q", body, tc.wantHead)
				}
				frames := sseFrames(rest)
				if len(frames) != 1 || frames[0].event != tc.wantEvent || !strings.HasSuffix(rest, "\n\n") {
					t.Fatalf("want one %q error frame after relayed events, got %q", tc.wantEvent, rest)
				}
				if code, message := streamError(t, rest); code != tc.wantCode || message != tc.wantMessage {
					t.Errorf("error = %q %q, want %q %q", code, message, tc.wantCode, tc.wantMessage)
				}
			} else {
				errorFrames := 0
				for _, frame := range sseFrames(body) {
					if strings.Contains(frame.data, `"error"`) {
						errorFrames++
					}
				}
				if errorFrames != 1 {
					t.Fatalf("want one error frame, got %d in %q", errorFrames, body)
				}
				if code, message := streamError(t, body); code != tc.wantCode || message != tc.wantMessage {
					t.Errorf("error = %q %q, want %q %q", code, message, tc.wantCode, tc.wantMessage)
				}
			}
			if capture.runs.Load() != 1 || capture.status.Load() != http.StatusBadGateway {
				t.Errorf("post-plugins ran %d times with status %d, want once with 502", capture.runs.Load(), capture.status.Load())
			}
			u := capture.usage.Load()
			switch {
			case tc.wantTokens == 0:
				if u != nil || capture.estimated.Load() {
					t.Errorf("usage = %+v estimated=%t, want nil", u, capture.estimated.Load())
				}
			case tc.wantTokens > 0:
				if u == nil || u.TotalTokens != tc.wantTokens || capture.estimated.Load() {
					t.Errorf("usage = %+v estimated=%t, want %d provider-reported tokens", u, capture.estimated.Load(), tc.wantTokens)
				}
			}
			var batch struct {
				Logs []logging.TraceRecord `json:"logs"`
			}
			if err := json.Unmarshal([]byte(received.String()), &batch); err != nil || len(batch.Logs) != 1 {
				t.Fatalf("expected one request log row, got %q", received.String())
			}
			if row := batch.Logs[0]; row.StatusCode != http.StatusBadGateway || row.TotalTokens != tc.wantTokens {
				t.Errorf("request log = status %d tokens %d, want status 502 tokens %d", row.StatusCode, row.TotalTokens, tc.wantTokens)
			}
		})
	}
}

func TestGenAINativePromptBlockFinishesCleanly(t *testing.T) {
	const blocked = `data: {"promptFeedback":{"blockReason":"SAFETY"}}` + "\n\n"
	capture := &capturePlugin{}
	gateway := gatewayForEventStream(t, blocked, capture)

	resp, body := postStream(t, gateway, genaiNativeRoute, nil)

	if resp.StatusCode != http.StatusOK || body != blocked {
		t.Fatalf("unexpected stream: status=%d body=%q", resp.StatusCode, body)
	}
	if capture.runs.Load() != 1 || capture.status.Load() != http.StatusOK {
		t.Errorf("post-plugins ran %d times with status %d, want once with 200", capture.runs.Load(), capture.status.Load())
	}
}

func relayResponsesStream(t *testing.T, stream string, headers map[string]string, plugins ...pipeline.Plugin) (*httptest.ResponseRecorder, *capturePlugin) {
	t.Helper()
	upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Path != responsesRoute.path {
			io.WriteString(w, `{"data":[]}`)
			return
		}
		w.Header().Set("Content-Type", "text/event-stream")
		io.WriteString(w, stream)
	}))
	t.Cleanup(upstream.Close)
	capture := &capturePlugin{}
	srv := streamingServer(t, upstream.URL, append(plugins, capture)...)
	shutdownOnCleanup(t, srv)
	w := httptest.NewRecorder()
	srv.httpServer.Handler.ServeHTTP(w, streamRequest(t, "", responsesRoute, headers))
	return w, capture
}

const responsesDiagnosticMarker = "provider diagnostic text"
const responsesRateLimitDiagnostic = `{"code":"rate_limit_exceeded","message":"` + responsesDiagnosticMarker + `"}`
const responsesMessageDiagnostic = `{"message":"` + responsesDiagnosticMarker + `"}`
const responsesTaggedDiagnostic = `{"object":"error","output":[],"message":"` + responsesDiagnosticMarker + `"}`
const responsesFailedEnvelope = `{"type":"response.failed","sequence_number":2,` +
	`"response":{"id":"resp_1","status":"failed","model":"` + responsesDiagnosticMarker + `",` +
	`"error":{"type":"permission_error","message":"` + responsesDiagnosticMarker + `"},` +
	`"usage":{"input_tokens":11,"output_tokens":7,"total_tokens":18,"provider_detail":"` + responsesDiagnosticMarker + `",` +
	`"input_tokens_details":{"cached_tokens":3,"note":"` + responsesDiagnosticMarker + `"},` +
	`"cost":{"currency":"USD","total_cost":0.01,"note":"` + responsesDiagnosticMarker + `"}}}}`

func TestResponsesStreamFailureMapping(t *testing.T) {
	const marker = responsesDiagnosticMarker
	for _, tc := range []struct {
		name        string
		frame       string
		wantStatus  int32
		wantCode    string
		wantMessage string
	}{
		{"error", "event: error\ndata: " + `{"type":"error","sequence_number":2,"code":"rate_limit_exceeded","message":"` + marker + `"}`, 429,
			"provider_429", "The provider is rate limiting requests. Retry after a short wait."},
		{"response.failed", "data: " + responsesFailedEnvelope, 403,
			"provider_403", "The provider refused permission for this request."},
	} {
		t.Run(tc.name, func(t *testing.T) {
			stream := upstreamStreamFor(responsesRoute)
			w, capture := relayResponsesStream(t, stream.head+tc.frame+"\n\n"+stream.tail, map[string]string{"x-agentcc-include-metadata": "true"})

			body := w.Body.String()
			if w.Code != http.StatusOK || !strings.HasPrefix(body, stream.head) || strings.Contains(body, marker) {
				t.Fatalf("unexpected stream: %d %s", w.Code, body)
			}
			frames := sseFrames(strings.TrimPrefix(body, stream.head))
			if len(frames) != 1 || frames[0].event != tc.name {
				t.Fatalf("want one %s event after the deltas, got %+v", tc.name, frames)
			}
			var event struct {
				Type           string                        `json:"type"`
				SequenceNumber int                           `json:"sequence_number"`
				Code           string                        `json:"code"`
				Message        string                        `json:"message"`
				Error          models.ErrorDetail            `json:"error"`
				Metadata       *models.AgentccStreamMetadata `json:"agentcc_metadata"`
				Response       struct {
					ID     string             `json:"id"`
					Status string             `json:"status"`
					Error  models.ErrorDetail `json:"error"`
					Usage  struct {
						InputTokens  int `json:"input_tokens"`
						OutputTokens int `json:"output_tokens"`
						TotalTokens  int `json:"total_tokens"`
					} `json:"usage"`
				} `json:"response"`
			}
			if err := json.Unmarshal([]byte(frames[0].data), &event); err != nil || event.Type != tc.name || event.SequenceNumber != 2 {
				t.Fatalf("unexpected event payload: %s", frames[0].data)
			}
			detail := event.Error
			if tc.name == "response.failed" {
				detail = event.Response.Error
				if event.Response.ID != "resp_1" || event.Response.Status != "failed" || event.Metadata == nil {
					t.Errorf("want failed resp_1 with terminal metadata: %s", frames[0].data)
				}
				if usage := event.Response.Usage; usage.InputTokens != 11 || usage.OutputTokens != 7 || usage.TotalTokens != 18 {
					t.Errorf("client usage = %+v, want 11 input, 7 output and 18 total tokens", usage)
				}
			} else if event.Code != tc.wantCode || event.Message != tc.wantMessage {
				t.Errorf("top-level error = %s %q", event.Code, event.Message)
			}
			if usage := capture.usage.Load(); usage == nil || usage.TotalTokens != 18 || capture.estimated.Load() {
				t.Errorf("recorded usage = %+v, want the provider's 18 tokens", usage)
			}
			if detail.Code != tc.wantCode || detail.Message != tc.wantMessage {
				t.Errorf("error = %+v, want %s %q", detail, tc.wantCode, tc.wantMessage)
			}
			if capture.runs.Load() != 1 || capture.status.Load() != tc.wantStatus {
				t.Errorf("post-plugins ran %d times with status %d, want once with %d", capture.runs.Load(), capture.status.Load(), tc.wantStatus)
			}
		})
	}
}

func TestResponsesFailureRequestLogCarriesAccounting(t *testing.T) {
	const alias, target = "responses-alias", "gpt-4o"
	const failed = "data: " + responsesFailedEnvelope + "\n\n"
	db := modeldb.New(map[string]*modeldb.ModelInfo{
		target: {Pricing: modeldb.PricingInfo{InputPerToken: 0.001, OutputPerToken: 0.002}},
	}, nil)
	for _, tc := range []struct {
		name, upstream, wantBody string
		stream                   bool
		status                   int
	}{
		{"failed JSON response", responsesFailedEnvelope, "provider_403", false, http.StatusForbidden},
		{"failed event", failed, "event: response.failed", true, http.StatusOK},
		{"trailing usage", "event: permission_error\ndata: " + responsesMessageDiagnostic + "\n\n" + failed, "event: error", true, http.StatusOK},
	} {
		t.Run(tc.name, func(t *testing.T) {
			upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				if r.URL.Path != responsesRoute.path {
					io.WriteString(w, `{"data":[]}`)
					return
				}
				var req models.ResponsesRequest
				if err := json.NewDecoder(r.Body).Decode(&req); err != nil || req.Model != target {
					t.Errorf("upstream model = %q, want %q; decode error = %v", req.Model, target, err)
				}
				if tc.stream {
					w.Header().Set("Content-Type", "text/event-stream")
				} else {
					w.Header().Set("Content-Type", "application/json")
				}
				io.WriteString(w, tc.upstream)
			}))
			t.Cleanup(upstream.Close)
			var received safeBuffer
			hook := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				_, _ = io.Copy(&received, r.Body)
			}))
			t.Cleanup(hook.Close)
			logs := logging.New(config.RequestLoggingConfig{Enabled: true, IncludeBodies: true}, nil)
			logs.SetFlusher(logging.NewLogFlusher(hook.URL, "", time.Hour, 10))
			const key = "sk-test-responses-accounting"
			keys := auth.NewKeyStore(config.AuthConfig{Keys: []config.AuthKeyConfig{{Key: key, KeyType: "managed"}}})
			capture := &capturePlugin{}
			price := cost.New(true, func() *modeldb.ModelDB { return db }, nil, nil)
			srv := streamingServer(t, upstream.URL, authplugin.New(keys, true), price, logs, capture)
			shutdownOnCleanup(t, srv)
			if err := srv.handlers.registry.ReloadRouter(config.RoutingConfig{Targets: map[string][]config.RoutingTargetConfig{
				alias: {{Provider: "openai", ModelOverride: target}},
			}}); err != nil {
				t.Fatal(err)
			}
			route := responsesRoute
			route.body = fmt.Sprintf(`{"model":%q,"input":"hi","stream":%t}`, alias, tc.stream)
			w := httptest.NewRecorder()
			srv.httpServer.Handler.ServeHTTP(w, streamRequest(t, "", route, map[string]string{"Authorization": "Bearer " + key}))
			logs.Close()
			if w.Code != tc.status || !strings.Contains(w.Body.String(), tc.wantBody) || strings.Contains(w.Body.String(), responsesDiagnosticMarker) {
				t.Fatalf("expected a mapped failure, got %d %s", w.Code, w.Body.String())
			}
			u := capture.usage.Load()
			if u == nil || u.CachedTokens() != 3 {
				t.Fatalf("accounting usage = %+v, want 3 cached tokens", u)
			}
			var reported struct {
				Currency string  `json:"currency"`
				Total    float64 `json:"total_cost"`
			}
			encoded, err := json.Marshal(u)
			if err != nil || strings.Contains(string(encoded), responsesDiagnosticMarker) || json.Unmarshal(u.Extra["cost"], &reported) != nil || reported.Currency != "USD" || reported.Total != 0.01 {
				t.Fatalf("expected accounting fields and a USD price, got %s", encoded)
			}

			raw := received.String()
			var batch struct {
				Logs []logging.TraceRecord `json:"logs"`
			}
			if err := json.Unmarshal([]byte(raw), &batch); err != nil || len(batch.Logs) != 1 || strings.Contains(raw, responsesDiagnosticMarker) {
				t.Fatalf("expected one request log without provider diagnostics, got %q", raw)
			}
			row := batch.Logs[0]
			if row.Metadata["key_type"] != "managed" || row.StatusCode != http.StatusForbidden || row.PromptTokens != 11 || row.CompletionTokens != 7 || row.TotalTokens != 18 || row.ResponseBody != nil {
				t.Fatalf("expected a managed-key failure with counts 11/7/18 and no response body, got %s", raw)
			}
			if row.Model != alias || row.ResolvedModel != target || row.Metadata["cost"] != "0.025000" {
				t.Errorf("expected %q routed to %q to cost 0.025 USD, got %s", alias, target, raw)
			}
		})
	}
}

type responsesTransportResult struct {
	status int
	err    error
	body   io.ReadCloser
}

func (p responsesTransportResult) CreateResponse(context.Context, []byte) ([]byte, int, error) {
	return nil, p.status, p.err
}

func (p responsesTransportResult) StreamResponse(context.Context, []byte) (io.ReadCloser, int, error) {
	return p.body, p.status, p.err
}

func TestResponsesTransportFailureMapping(t *testing.T) {
	const marker = "synthetic transport diagnostic"
	head := upstreamStreamFor(responsesRoute).head
	beforeHeaders := responsesTransportResult{err: models.ErrUpstreamProvider(0, marker)}
	readErr := errors.New(marker)
	afterHead := func(err error) responsesTransportResult {
		body := io.MultiReader(strings.NewReader(head), iotest.ErrReader(err))
		return responsesTransportResult{status: 200, body: io.NopCloser(body)}
	}
	badGateway := models.UpstreamRejection(http.StatusBadGateway)
	timeout := models.ErrGatewayTimeout("responses request timed out")
	for _, tc := range []struct {
		name    string
		stream  bool
		result  responsesTransportResult
		relayed bool
		want    *models.APIError
	}{
		{"non-stream before headers", false, beforeHeaders, false, badGateway},
		{"non-stream body read", false, responsesTransportResult{status: 200, err: models.ErrUpstreamProvider(200, marker)}, false, badGateway},
		{"stream before headers", true, beforeHeaders, false, badGateway},
		{"stream probe", true, responsesTransportResult{status: 200, body: io.NopCloser(iotest.ErrReader(readErr))}, false, badGateway},
		{"stream read", true, afterHead(readErr), true, badGateway},
		{"stream startup timeout", true, responsesTransportResult{err: models.ErrGatewayTimeout(marker)}, false, timeout},
		{"stream read timeout", true, afterHead(fmt.Errorf("%s: %w", marker, context.DeadlineExceeded)), true, timeout},
	} {
		t.Run(tc.name, func(t *testing.T) {
			capture := &capturePlugin{}
			h := &Handlers{engine: pipeline.NewEngine(capture)}
			rc := models.AcquireRequestContext()
			defer rc.Release()
			rc.EndpointType = "responses"
			rc.IsStream = tc.stream
			w := httptest.NewRecorder()
			if tc.stream {
				h.handleResponseStream(context.Background(), w, rc, tc.result, nil, "")
			} else {
				h.handleResponseNonStream(context.Background(), w, rc, tc.result, nil, "")
			}

			body := w.Body.String()
			if strings.Contains(body, marker) {
				t.Fatalf("client body contains the transport diagnostic: %q", body)
			}
			var code, message string
			if tc.relayed {
				tail, ok := strings.CutPrefix(body, head)
				frames := sseFrames(tail)
				if w.Code != http.StatusOK || !ok || len(frames) != 1 || frames[0].event != "error" {
					t.Fatalf("want one terminal error after the deltas, got %d %q", w.Code, body)
				}
				code, message = streamError(t, tail)
			} else {
				var got models.ErrorResponse
				if w.Code != tc.want.Status || json.Unmarshal(w.Body.Bytes(), &got) != nil {
					t.Fatalf("want HTTP %d with a JSON error, got %d %q", tc.want.Status, w.Code, body)
				}
				code, message = got.Error.Code, got.Error.Message
			}
			if code != tc.want.Code || message != tc.want.Message {
				t.Errorf("error = %s %q, want %s %q", code, message, tc.want.Code, tc.want.Message)
			}
			if capture.runs.Load() != 1 || int(capture.status.Load()) != tc.want.Status {
				t.Errorf("post-plugins ran %d times with status %d, want once with %d", capture.runs.Load(), capture.status.Load(), tc.want.Status)
			}
		})
	}
}

func gatewayForEventStream(t *testing.T, stream string, plugins ...pipeline.Plugin) string {
	t.Helper()
	upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Method != http.MethodPost {
			io.WriteString(w, `{"data":[]}`)
			return
		}
		w.Header().Set("Content-Type", "text/event-stream")
		io.WriteString(w, stream)
	}))
	t.Cleanup(upstream.Close)
	return streamingGateway(t, upstream.URL, plugins...)
}

// A Responses error on a native relay ends the client stream with one error
// event that carries the gateway's mapped status and text. The provider's own
// text and any later error events stay out, and the provider's final usage is
// still accounted.
func TestResponsesNativeRelayErrorIsOneMappedEvent(t *testing.T) {
	const detail = "provider-only detail"
	stream := upstreamStreams["/responses"]
	failure := "event: error\ndata: " + `{"type":"error","code":"rate_limit_exceeded","message":"` + detail + `"}` + "\n\n"
	later := "event: error\ndata: " + `{"type":"error","code":"server_error","message":"` + detail + ` again"}` + "\n\n"
	capture := &capturePlugin{}
	gateway := gatewayForEventStream(t, stream.head+failure+later+stream.tail, capture)

	resp, body := postStream(t, gateway, responsesRoute, nil)

	rest, relayed := strings.CutPrefix(body, stream.head)
	if resp.StatusCode != http.StatusOK || !relayed || strings.Contains(body, detail) {
		t.Fatalf("unexpected stream: %d %q", resp.StatusCode, body)
	}
	if frames := sseFrames(rest); len(frames) != 1 || frames[0].event != "error" {
		t.Fatalf("want exactly one error event after the relayed deltas, got %q", rest)
	}
	want := models.UpstreamRejection(http.StatusTooManyRequests)
	if code, message := streamError(t, rest); code != want.Code || message != want.Message {
		t.Errorf("error = %s %q, want %s %q", code, message, want.Code, want.Message)
	}
	if capture.runs.Load() != 1 || capture.status.Load() != http.StatusTooManyRequests {
		t.Errorf("post-plugins ran %d times with status %d, want once with 429", capture.runs.Load(), capture.status.Load())
	}
	if usage := capture.usage.Load(); usage == nil || usage.TotalTokens != 18 || capture.estimated.Load() {
		t.Errorf("recorded usage = %+v, want the provider's 18 tokens", usage)
	}
}

func TestNativeStreamErrorEnvelopes(t *testing.T) {
	const safeChunk = `data: {"error":null,"candidates":[{"content":{"parts":[{"text":"an error is a possible result"},{"functionCall":{"args":{"error":"expected argument"}}}]}}],"usageMetadata":{"promptTokenCount":4,"candidatesTokenCount":2,"totalTokenCount":6}}` + "\n\n: keep-alive\n\n"
	const detail = "provider-only detail"
	for _, tc := range []struct {
		name        string
		route       streamRoute
		head, frame string
		event, code string
		tokens      int
	}{
		{"partial object at EOF", genaiNativeRoute, safeChunk,
			`data: {"error":{"message":"provider-only detail`, "", "INTERNAL", 6},
		{"partial object with leading whitespace", genaiNativeRoute, safeChunk,
			"data: \v" + `{"error":{"message":"provider-only detail`, "", "INTERNAL", 6},
		{"case variant with leading whitespace at EOF", genaiNativeRoute, safeChunk,
			"data: \v" + `{"Error":{"message":"provider-only detail`, "", "INTERNAL", 6},
		{"final Gemini usage after an error", genaiNativeRoute, safeChunk,
			upstreamStreams[":streamGenerateContent"].errorEvent + `data: {"candidates":[{"content":{"parts":[{"text":"provider-only detail"}]}}],"usageMetadata":{"promptTokenCount":4,"candidatesTokenCount":9,"totalTokenCount":13}}` + "\n\n", "", "INTERNAL", 13},
		{"final message usage after an error", nativeRoute, upstreamStreams["/messages"].head,
			"event: error\ndata: " + `{"type":"error","error":{"message":"provider-only detail"}}` + "\n\n" + upstreamStreams["/messages"].tail +
				": " + strings.Repeat("x", 32<<10) + "\n\n", "error", "upstream_error", 7},
		{"initial data field", genaiNativeRoute, "",
			"\xef\xbb\xbfdata: {\ndata: \"error\":\"provider-only detail\"}\n\n", "", "INTERNAL", 0},
		{"initial event name", nativeRoute, "",
			"\xef\xbb\xbfevent: error\ndata: provider-only detail\n\n", "error", "upstream_error", 0},
		{"case variant on message stop", nativeRoute, "",
			"event: message_stop\ndata: " + `{"type":"message_stop","Error":["provider-only detail"]}` + "\n\n", "error", "upstream_error", 0},
		{"failed response type", responsesRoute, "",
			`data: {"type":"response.failed","message":"provider-only detail","response":{"error":null}}` + "\n\n", "response.failed", "provider_502", 0},
		{"output item error distinct from tool argument", responsesRoute,
			`data: {"type":"response.output_item.done","item":{"type":"function_call","arguments":{"error":"expected argument"}}}` + "\n\n",
			`data: {"type":"response.output_item.done","item":{"type":"function_call","error":{"message":"provider-only detail"}}}` + "\n\n", "error", "provider_502", 0},
		{"item error on terminal response", responsesRoute, upstreamStreams["/responses"].head,
			`data: {"type":"response.completed","response":{"output":[{"type":"message","content":[]},{"type":"function_call","error":{"message":"provider-only detail"}}],"usage":{"input_tokens":4,"output_tokens":2,"total_tokens":6}}}` + "\n\n", "error", "provider_502", 6},
		{"terminal usage after a standalone error", responsesRoute, upstreamStreams["/responses"].head,
			upstreamStreams["/responses"].errorEvent + `data: {"type":"response.output_text.delta","delta":"provider-only detail"}` + "\n\n" +
				`data: {"type":"response.failed","response":{"status":"failed","error":{"message":"provider-only detail"},"usage":{"input_tokens":11,"output_tokens":7,"total_tokens":18}}}` + "\n\n", "error", "provider_502", 18},
		{"nested on terminal response", responsesRoute, "",
			`data: {"type":"response.completed","response":{"details":[{"error":{"message":"provider-only detail"}}],"usage":{"input_tokens":4,"output_tokens":2,"total_tokens":6}}}` + "\n\n", "error", "provider_502", 6},
	} {
		t.Run(tc.name, func(t *testing.T) {
			capture := &capturePlugin{}
			gateway := gatewayForEventStream(t, tc.head+tc.frame, capture)
			resp, body := postStream(t, gateway, tc.route, map[string]string{"x-agentcc-include-metadata": "true"})
			if resp.StatusCode != http.StatusOK {
				t.Fatalf("stream status = %d, want 200", resp.StatusCode)
			}
			assertMappedStreamError(t, body, tc.head, tc.event, tc.code, detail)
			if capture.runs.Load() != 1 || capture.status.Load() != http.StatusBadGateway {
				t.Errorf("post-plugins: %d runs, status %d; want one failure", capture.runs.Load(), capture.status.Load())
			}
			if tc.tokens > 0 {
				if capture.estimated.Load() {
					t.Error("provider usage marked as estimated")
				}
				if got := capture.usage.Load(); got == nil || got.TotalTokens != tc.tokens {
					t.Errorf("usage = %+v, want %d tokens", got, tc.tokens)
				}
			}
		})
	}
}

type pendingResponsesBody struct {
	ctx    context.Context
	closes int
}

func (b *pendingResponsesBody) Read([]byte) (int, error) {
	<-b.ctx.Done()
	return 0, b.ctx.Err()
}

func (b *pendingResponsesBody) Close() error {
	b.closes++
	return nil
}

func TestResponsesStreamWaitingForFirstField(t *testing.T) {
	for _, name := range []string{"client cancellation", "request deadline"} {
		t.Run(name, func(t *testing.T) {
			synctest.Test(t, func(t *testing.T) {
				ctx, cancel := context.WithTimeout(t.Context(), time.Second)
				defer cancel()
				if name == "client cancellation" {
					time.AfterFunc(time.Millisecond, cancel)
				}
				body := &pendingResponsesBody{ctx: ctx}
				upstream := responsesTransportResult{status: http.StatusOK, body: body}
				capture := &capturePlugin{}
				h := &Handlers{engine: pipeline.NewEngine(capture)}
				rc := models.AcquireRequestContext()
				defer rc.Release()
				rc.EndpointType, rc.IsStream = "responses", true
				w := httptest.NewRecorder()
				w.Code = 0 // Distinguish an untouched recorder from a committed 200.
				h.handleResponseStream(ctx, w, rc, upstream, nil, "")

				if body.closes != 1 || capture.runs.Load() != 1 {
					t.Errorf("upstream closes = %d, post-plugin calls = %d; want one each", body.closes, capture.runs.Load())
				}
				if name == "client cancellation" {
					if w.Code != 0 || w.Body.Len() != 0 || w.Flushed || len(rc.Errors) != 0 {
						t.Errorf("client left: status=%d body=%q errors=%v", w.Code, w.Body.String(), rc.Errors)
					}
					return
				}
				var got models.ErrorResponse
				if w.Code != http.StatusGatewayTimeout || json.Unmarshal(w.Body.Bytes(), &got) != nil || got.Error.Code != "gateway_timeout" || capture.status.Load() != http.StatusGatewayTimeout {
					t.Errorf("deadline: status=%d body=%q recorded=%d", w.Code, w.Body.String(), capture.status.Load())
				}
			})
		})
	}
}

func TestResponsesStartupReadLimit(t *testing.T) {
	const size = 2 * maxResponsesStartupBody
	body := strings.NewReader("<html>" + strings.Repeat("x", size))
	upstream := responsesTransportResult{status: http.StatusOK, body: io.NopCloser(body)}
	capture := &capturePlugin{}
	h := &Handlers{engine: pipeline.NewEngine(capture)}
	rc := models.AcquireRequestContext()
	defer rc.Release()
	rc.EndpointType, rc.IsStream = "responses", true
	w := httptest.NewRecorder()
	h.handleResponseStream(t.Context(), w, rc, upstream, nil, "")

	if read := body.Size() - int64(body.Len()); read == 0 || read > maxResponsesStartupBody {
		t.Errorf("startup consumed %d bytes, want at most %d", read, maxResponsesStartupBody)
	}
	var got models.ErrorResponse
	if w.Code != http.StatusBadGateway || json.Unmarshal(w.Body.Bytes(), &got) != nil || got.Error.Code != "provider_502" {
		t.Errorf("want a mapped HTTP 502, got %d %q", w.Code, w.Body.String())
	}
	if capture.runs.Load() != 1 || capture.status.Load() != http.StatusBadGateway {
		t.Errorf("post-plugins ran %d times with status %d, want once with 502", capture.runs.Load(), capture.status.Load())
	}
}

func TestResponsesNamedFailureWithoutDetails(t *testing.T) {
	const marker = "provider diagnostic text"
	for _, tc := range []struct{ name, data string }{
		{"no data", ""},
		{"empty data", "data:\n"},
		{"text", "data: " + marker + "\n"},
		{"sentinel", "data: [DONE]\n"},
	} {
		t.Run(tc.name, func(t *testing.T) {
			frame := "event: response.failed\n" + tc.data + "\n"
			w, capture := relayResponsesStream(t, frame+upstreamStreamFor(responsesRoute).tail, nil)
			body := w.Body.String()
			frames := sseFrames(body)
			if w.Code != http.StatusOK || len(frames) != 1 || frames[0].event != "response.failed" || strings.Contains(body, marker) {
				t.Fatalf("want one response.failed event, got %d %q", w.Code, body)
			}
			var event struct {
				Type     string `json:"type"`
				Response struct {
					Status string             `json:"status"`
					Error  models.ErrorDetail `json:"error"`
				} `json:"response"`
			}
			want := models.UpstreamRejection(http.StatusOK)
			if json.Unmarshal([]byte(frames[0].data), &event) != nil || event.Type != "response.failed" || event.Response.Status != "failed" ||
				event.Response.Error.Code != want.Code || event.Response.Error.Message != want.Message {
				t.Errorf("want a mapped failed response, got %s", frames[0].data)
			}
			if capture.runs.Load() != 1 || capture.status.Load() != http.StatusBadGateway {
				t.Errorf("post-plugins ran %d times with status %d, want once with 502", capture.runs.Load(), capture.status.Load())
			}
		})
	}
}

func TestResponsesStreamMessageDiagnostic(t *testing.T) {
	stream := upstreamStreamFor(responsesRoute)
	const nullCompleted = `{"type":"response.completed","response":null,"message":"` + responsesDiagnosticMarker + `"}`
	const nullIncomplete = `{"type":"response.incomplete","response":null,"message":"` + responsesDiagnosticMarker + `"}`
	for _, tc := range []struct{ name, prefix, data string }{
		{"data only", "", responsesMessageDiagnostic},
		{"default event", "event: message\n", responsesMessageDiagnostic},
		{"completed event", "event: response.completed\n", responsesMessageDiagnostic},
		{"incomplete event", "event: response.incomplete\n", responsesMessageDiagnostic},
		{"null response completed", "", nullCompleted},
		{"null response incomplete", "", nullIncomplete},
		{"null response under completed event", "event: response.completed\n", nullCompleted},
		{"null response under incomplete event", "event: response.incomplete\n", nullIncomplete},
	} {
		t.Run(tc.name, func(t *testing.T) {
			frame := tc.prefix + "data: " + tc.data + "\n\n"
			w, capture := relayResponsesStream(t, stream.head+frame+stream.tail, nil)
			tail, ok := strings.CutPrefix(w.Body.String(), stream.head)
			frames := sseFrames(tail)
			if w.Code != http.StatusOK || !ok || len(frames) != 1 || frames[0].event != "error" || strings.Contains(tail, responsesDiagnosticMarker) {
				t.Fatalf("want deltas followed by one gateway error, got %d %q", w.Code, w.Body.String())
			}
			want := models.UpstreamRejection(http.StatusBadGateway)
			if code, message := streamError(t, tail); code != want.Code || message != want.Message {
				t.Errorf("error = %s %q, want %s %q", code, message, want.Code, want.Message)
			}
			if capture.runs.Load() != 1 || capture.status.Load() != http.StatusBadGateway {
				t.Errorf("post-plugins ran %d times with status %d, want once with 502", capture.runs.Load(), capture.status.Load())
			}
			if usage := capture.usage.Load(); usage == nil || usage.TotalTokens != 18 || capture.estimated.Load() {
				t.Errorf("recorded usage = %+v, want the provider's 18 tokens", usage)
			}
		})
	}
}

// A terminal payload returned together with a clean end of stream, without a
// final blank line, still reports the usage after a generic error.
func TestResponsesTrailingUsageAtEndOfStream(t *testing.T) {
	stream := upstreamStreamFor(responsesRoute)
	frame := "event: permission_error\ndata: " + responsesMessageDiagnostic + "\n\n"
	w, capture := relayResponsesStream(t, stream.head+frame+"data: "+responsesFailedEnvelope, nil)
	tail, ok := strings.CutPrefix(w.Body.String(), stream.head)
	frames := sseFrames(tail)
	if w.Code != http.StatusOK || !ok || len(frames) != 1 || frames[0].event != "error" || strings.Contains(w.Body.String(), responsesDiagnosticMarker) {
		t.Fatalf("want deltas followed by one gateway error, got %d %q", w.Code, w.Body.String())
	}
	if capture.runs.Load() != 1 || capture.status.Load() != http.StatusForbidden {
		t.Errorf("post-plugins ran %d times with status %d, want once with 403", capture.runs.Load(), capture.status.Load())
	}
	if usage := capture.usage.Load(); usage == nil || usage.TotalTokens != 18 || capture.estimated.Load() {
		t.Errorf("recorded usage = %+v, want the provider's 18 tokens", usage)
	}
}

func TestResponsesStreamFraming(t *testing.T) {
	const marker = responsesDiagnosticMarker
	const partial = `data: {"type":"error","code":429,"message":"` + marker + `"`
	const controls = ": keep-alive\r\nid: 1\r\nretry: 1000\r\n\r\ndata: [DONE]\n\n"
	stream := upstreamStreamFor(responsesRoute)
	complete := stream.head + stream.tail
	blanks := strings.Repeat("\r\n", 4096)
	extension := "x-padding: " + strings.Repeat("x", 8192) + "\n\n"
	for _, tc := range []struct {
		name, upstream, wantRelay string
		wantStatus                int32
	}{
		{"malformed data frame", stream.head + partial + "\n\n" + stream.tail, stream.head, 502},
		{"partial data at EOF", stream.head + partial, stream.head, 502},
		{"empty data field", "data:\n\n", "", 502},
		{"named error with bare data", "event: error\ndata\n\n" + stream.tail, "", 502},
		{"data-only rate limit", `data: {"type":"rate_limit_error","message":"` + marker + `"}` + "\n\n" + stream.tail, "", 429},
		{"named rate limit", "event: rate_limit_error\ndata: " + `{"message":"` + marker + `"}` + "\n\n" + stream.tail, "", 429},
		{"named rate limit with generic type", "event: rate_limit_error\ndata: " + `{"type":"error","message":"` + marker + `"}` + "\n\n" + stream.tail, "", 429},
		{"named rate limit with permission type", "event: rate_limit_error\ndata: " + `{"type":"permission_error","message":"` + marker + `"}` + "\n\n" + stream.tail, "", 502},
		{"named rate limit with permission code", "event: rate_limit_error\ndata: " + `{"code":403,"message":"` + marker + `"}` + "\n\n" + stream.tail, "", 502},
		{"named rate limit with permission code and generic type", "event: rate_limit_error\ndata: " + `{"type":"error","code":403,"message":"` + marker + `"}` + "\n\n" + stream.tail, "", 502},
		{"default event with error object", "event: message\ndata: " + responsesTaggedDiagnostic + "\n\n", "", 502},
		{"delta event with error object", "event: response.output_text.delta\ndata: " + responsesTaggedDiagnostic + "\n\n", "", 502},
		{"data-only server error", `data: {"type":"server_error","message":"` + marker + `"}` + "\n\n" + stream.tail, "", 502},
		{"repeated event type", `data: {"type":"error","TYPE":"response.completed","message":"` + marker + `"}` + "\n\n" + stream.tail, "", 502},
		{"repeated response status", `data: {"type":"response.completed","response":{"status":"failed","status":"completed","message":"` + marker + `"}}` + "\n\n" + stream.tail, "", 502},
		{"leading blank lines", blanks + complete, blanks + complete, 200},
		{"long leading extension", extension + complete, extension + complete, 200},
		{"padding beyond startup limit", strings.Repeat("\n", maxResponsesStartupBody+1) + complete, complete, 200},
		{"untyped diagnostic", `data: {"code":429,"message":"` + marker + `"}` + "\n\n", "", 502},
		{"data-only rate limit code", "data: " + responsesRateLimitDiagnostic + "\n\n" + stream.tail, "", 429},
		{"message event with rate limit code", "event: message\ndata: " + responsesRateLimitDiagnostic + "\n\n" + stream.tail, "", 429},
		{"message event with unknown code", "event: message\ndata: " + `{"code":"other","message":"` + marker + `"}` + "\n\n" + stream.tail, "", 502},
		{"terminal event with rate limit code", "event: response.completed\ndata: " + responsesRateLimitDiagnostic + "\n\n" + stream.tail, "", 429},
		{"controls and sentinel", controls, controls, 200},
		{"bare id before response", "id\r\n" + stream.head + stream.tail, "id\r\n" + stream.head + stream.tail, 200},
		{"extension before response", "x-stream: 1\n\n" + stream.head + stream.tail, "x-stream: 1\n\n" + stream.head + stream.tail, 200},
		{"BOM before response", "\xef\xbb\xbf" + stream.head + stream.tail, stream.head + stream.tail, 200},
		{"BOM before data-only error", "\xef\xbb\xbf" + partial + "}\n\n", "", 429},
	} {
		t.Run(tc.name, func(t *testing.T) {
			w, capture := relayResponsesStream(t, tc.upstream, nil)
			if w.Code != http.StatusOK || w.Header().Get("Content-Type") != "text/event-stream" {
				t.Fatalf("expected an SSE response, got %d %q", w.Code, w.Header().Get("Content-Type"))
			}
			if capture.runs.Load() != 1 || capture.status.Load() != tc.wantStatus {
				t.Errorf("post-plugins ran %d times with status %d, want once with %d", capture.runs.Load(), capture.status.Load(), tc.wantStatus)
			}
			if tc.name == "malformed data frame" {
				// The terminal event after the malformed frame still reports usage.
				if usage := capture.usage.Load(); usage == nil || usage.TotalTokens != 18 || capture.estimated.Load() {
					t.Errorf("recorded usage = %+v, want the provider's 18 tokens", usage)
				}
			}
			tail, ok := strings.CutPrefix(w.Body.String(), tc.wantRelay)
			if !ok || strings.Contains(w.Body.String(), marker) {
				t.Fatalf("unexpected relayed data: %q", w.Body.String())
			}
			if tc.wantStatus == http.StatusOK {
				if tail != "" {
					t.Errorf("unexpected trailing data: %q", tail)
				}
				return
			}
			if frames := sseFrames(tail); len(frames) != 1 || frames[0].event != "error" {
				t.Fatalf("want one error event, got %q", tail)
			}
			want := models.UpstreamRejection(int(tc.wantStatus))
			if code, message := streamError(t, tail); code != want.Code || message != want.Message {
				t.Errorf("error = %s %q, want %s %q", code, message, want.Code, want.Message)
			}
		})
	}
}

// A delta mapped to an error is not relayed, so a stream that ends without
// its usage is estimated from the deltas the client received.
func TestAnthropicStreamEstimateCountsRelayedDeltasOnly(t *testing.T) {
	head := upstreamStreams["/messages"].head // message_start with 5 input tokens, then "hello there"
	const frame = "event: content_block_delta\ndata: " +
		`{"type":"content_block_delta","index":0,"delta":{"type":"text_delta","text":"provider-only detail, not relayed"},"error":{"type":"overloaded_error"}}` + "\n\n"
	capture := &capturePlugin{}
	gateway := gatewayForEventStream(t, head+frame, capture)

	_, body := postStream(t, gateway, nativeRoute, nil)

	assertMappedStreamError(t, body, head, "error", "upstream_error", "provider-only detail")
	want := estimatedTokens(len("hello there"))
	got := capture.usage.Load()
	if got == nil || got.PromptTokens != 5 || got.CompletionTokens != want || !capture.estimated.Load() {
		t.Errorf("usage = %+v, estimated = %t; want 5 in and %d out, estimated from the relayed deltas",
			got, capture.estimated.Load(), want)
	}
}

func TestResponsesRelaysPromptVariables(t *testing.T) {
	const created = `data: {"type":"response.created","response":{"prompt":{"id":"pmpt_1","variables":{"error":"validation message"}}}}` + "\n\n"
	stream := created + upstreamStreams["/responses"].tail
	gateway := gatewayForEventStream(t, stream)
	_, body := postStream(t, gateway, responsesRoute, nil)
	if body != stream {
		t.Errorf("relayed prompt stream = %q, want %q", body, stream)
	}
}

func TestResponsesRelaysFileSearchAttributes(t *testing.T) {
	const item = `{"type":"file_search_call","id":"fs_1","status":"completed","results":[{"file_id":"file_1","attributes":{"error":"category"}}]}`
	const stream = `data: {"type":"response.output_item.done","item":` + item + `}` + "\n\n" +
		`data: {"type":"response.completed","response":{"output":[` + item + `]}}` + "\n\n"
	gateway := gatewayForEventStream(t, stream)
	_, body := postStream(t, gateway, responsesRoute, nil)
	if body != stream {
		t.Errorf("relayed file-search stream = %q, want %q", body, stream)
	}
}

// x-agentcc-include-metadata puts the cost on the terminal event of every
// streaming route, where the SDKs keep it as an extra field.
func TestStreamMetadataOnTheTerminalEvent(t *testing.T) {
	upstream, _ := streamingUpstream(t, upstreamFinishes)
	gateway := streamingGateway(t, upstream.URL, &metadataPostPlugin{})

	terminal := map[string]string{
		chatRoute.name:            "",
		nativeRoute.name:          "message_stop",
		translatedRoute.name:      "message_stop",
		responsesRoute.name:       "response.completed",
		completionsRoute.name:     "",
		speechRoute.name:          "",
		genaiNativeRoute.name:     "",
		genaiTranslatedRoute.name: "",
	}
	for _, route := range streamRoutes {
		t.Run(route.name, func(t *testing.T) {
			_, body := postStream(t, gateway, route, map[string]string{"x-agentcc-include-metadata": "true"})

			var data string
			for _, frame := range sseFrames(body) {
				if frame.event == terminal[route.name] && frame.data != "[DONE]" {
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
func TestStreamUnchangedWithoutMetadataHeader(t *testing.T) {
	upstream, _ := streamingUpstream(t, upstreamFinishes)
	gateway := streamingGateway(t, upstream.URL, &metadataPostPlugin{})

	for _, route := range streamRoutes {
		t.Run(route.name, func(t *testing.T) {
			_, body := postStream(t, gateway, route, nil)
			if strings.Contains(body, "agentcc_metadata") {
				t.Fatalf("metadata sent without the header:\n%s", body)
			}
		})
	}
	for _, route := range []streamRoute{nativeRoute, responsesRoute, genaiNativeRoute} {
		stream := upstreamStreamFor(route)
		if _, body := postStream(t, gateway, route, nil); body != stream.head+stream.tail {
			t.Errorf("%s: relayed stream differs from the upstream's:\n got %q\nwant %q", route.name, body, stream.head+stream.tail)
		}
	}
}

// upstreamStreamFor is the fake upstream's stream for a gateway route.
func upstreamStreamFor(route streamRoute) upstreamStream {
	for suffix, s := range upstreamStreams {
		if strings.HasSuffix(route.path, suffix) {
			return s
		}
	}
	panic("no upstream stream for " + route.path)
}

// A stream ends when its upstream does. The translated GenAI route used to
// hold every finished stream open until the request deadline — 60s by
// default — and, once the deadline reports itself, would have ended a
// complete stream with a timeout.
func TestStreamEndsWhenTheUpstreamDoes(t *testing.T) {
	for _, route := range streamRoutes {
		t.Run(route.name, func(t *testing.T) {
			capture := &capturePlugin{}
			upstream, _ := streamingUpstream(t, upstreamFinishes)
			gateway := streamingGateway(t, upstream.URL, capture)

			start := time.Now()
			_, body := postStream(t, gateway, route, map[string]string{"x-agentcc-timeout": "5s"})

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

// An OpenAI-format upstream sends a stream's usage only when asked. Only
// /v1/chat/completions used to ask, so every other route that streams through
// an OpenAI-format provider went unpriced.
func TestStreamUsageIsRequestedOnEveryRoute(t *testing.T) {
	for _, route := range []streamRoute{chatRoute, completionsRoute, translatedRoute, genaiTranslatedRoute} {
		t.Run(route.name, func(t *testing.T) {
			capture := &capturePlugin{}
			upstream, conns := streamingUpstream(t, upstreamFinishes)
			gateway := streamingGateway(t, upstream.URL, capture)

			postStream(t, gateway, route, nil)

			if _, asked := conns.Load("include_usage /v1/chat/completions"); !asked {
				t.Error("the upstream was not asked for stream usage")
			}
			if got := capture.usage.Load(); got == nil || got.TotalTokens != 7 {
				t.Errorf("post-plugins saw usage %+v, want the upstream's 7 tokens", got)
			}
		})
	}
}

// The gateway asks for usage to price the stream; the chunk that carries it
// reaches a /v1/completions client only when the client asked for it too.
func TestCompletionsStreamSendsTheUsageChunkOnlyWhenAsked(t *testing.T) {
	upstream, _ := streamingUpstream(t, upstreamFinishes)
	gateway := streamingGateway(t, upstream.URL)

	if _, body := postStream(t, gateway, completionsRoute, nil); strings.Contains(body, `"usage"`) {
		t.Errorf("usage chunk sent to a client that did not ask for it:\n%s", body)
	}
	asked := streamRoute{completionsRoute.name, completionsRoute.path, `{"model":"gpt-4o","prompt":"hi","stream":true,"stream_options":{"include_usage":true}}`}
	if _, body := postStream(t, gateway, asked, nil); !strings.Contains(body, `"total_tokens":7`) {
		t.Errorf("usage chunk missing for a client that asked for it:\n%s", body)
	}
}

// refusePlugin refuses every request before the provider is called, as a
// rate limit or a budget does.
type refusePlugin struct{}

func (refusePlugin) Name() string  { return "refuse" }
func (refusePlugin) Priority() int { return 10 }
func (refusePlugin) ProcessRequest(context.Context, *models.RequestContext) pipeline.PluginResult {
	return pipeline.ResultError(&models.APIError{Status: http.StatusTooManyRequests, Type: "rate_limit_error", Code: "rate_limited", Message: "slow down"})
}
func (refusePlugin) ProcessResponse(context.Context, *models.RequestContext) pipeline.PluginResult {
	return pipeline.ResultContinue()
}

// A /v1/completions stream that never starts answers with the failure's own
// status. It used to answer 200 with the error inside the stream when the
// provider refused, and 500 when a rate limit or budget did.
func TestCompletionsStreamThatCannotStartKeepsItsStatus(t *testing.T) {
	t.Run("the provider refuses", func(t *testing.T) {
		upstream, _ := streamingUpstream(t, upstreamRejects)
		gateway := streamingGateway(t, upstream.URL)
		if resp, body := postStream(t, gateway, completionsRoute, nil); resp.StatusCode != http.StatusTooManyRequests {
			t.Errorf("status = %d, want 429:\n%s", resp.StatusCode, body)
		}
	})
	t.Run("a pre-plugin refuses", func(t *testing.T) {
		upstream, _ := streamingUpstream(t, upstreamFinishes)
		gateway := streamingGateway(t, upstream.URL, refusePlugin{})
		if resp, body := postStream(t, gateway, completionsRoute, nil); resp.StatusCode != http.StatusTooManyRequests {
			t.Errorf("status = %d, want 429:\n%s", resp.StatusCode, body)
		}
	})
}

func TestNativeRelayRejectsProviderRedirect(t *testing.T) {
	genaiModel := strings.TrimSuffix(genaiNativeRoute.path, ":streamGenerateContent")
	routes := []streamRoute{
		nonStreaming(nativeRoute), nativeRoute,
		{"count_tokens", nativeRoute.path + "/count_tokens", `{"model":"claude-sonnet-5-5","messages":[{"role":"user","content":"hi"}]}`},
		genaiNativeRoute,
		{"generateContent", genaiModel + ":generateContent", genaiNativeRoute.body},
		{"countTokens", genaiModel + ":countTokens", genaiNativeRoute.body},
		{"embedContent", genaiModel + ":embedContent", `{"content":{"parts":[{"text":"hi"}]}}`},
	}
	for _, tc := range []struct {
		name, location string
		holdBody       bool
	}{
		{"without Location", "", false},
		{"with same-origin Location", "/redirect-result", false},
		{"with malformed Location", "/provider-location-detail/%zz", false},
		{"with unfinished body", "", true},
	} {
		t.Run(tc.name, func(t *testing.T) {
			testNativeProviderRejection(t, routes, http.StatusFound, tc.location, tc.holdBody,
				nativeRejection{http.StatusBadGateway, "api_error", "INTERNAL"})
		})
	}
}

// nativeSlotProbe makes a second call on the same provider during post-processing.
type nativeSlotProbe struct {
	status int
	err    error
}

func (*nativeSlotProbe) Name() string  { return "native_slot_probe" }
func (*nativeSlotProbe) Priority() int { return 100 }
func (*nativeSlotProbe) ProcessRequest(context.Context, *models.RequestContext) pipeline.PluginResult {
	return pipeline.ResultContinue()
}
func (p *nativeSlotProbe) ProcessResponse(ctx context.Context, rc *models.RequestContext) pipeline.PluginResult {
	ctx, cancel := context.WithTimeout(ctx, 2*time.Second)
	defer cancel()
	switch provider := rc.ServedBy.(type) {
	case providers.AnthropicNativeProvider:
		_, p.status, p.err = provider.CountAnthropicTokens(ctx, []byte(`{}`), nil)
	case providers.GenAINativeProvider:
		_, p.status, p.err = provider.GenAICountTokens(ctx, rc.Model, []byte(`{}`), nil)
	default:
		p.err = fmt.Errorf("expected a native provider, got %T", provider)
	}
	return pipeline.ResultContinue()
}

func TestNativeStreamReleasesProviderSlotBeforeRejectionPostPlugins(t *testing.T) {
	upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if strings.HasSuffix(r.URL.Path, "/messages") || strings.HasSuffix(r.URL.Path, ":streamGenerateContent") {
			w.WriteHeader(http.StatusFound)
			return
		}
		io.WriteString(w, `{}`)
	}))
	t.Cleanup(upstream.Close)

	for _, tc := range []struct {
		route           streamRoute
		provider, model string
	}{
		{nativeRoute, "anthropic", "claude-sonnet-5-5"},
		{genaiNativeRoute, "gemini", "gemini-3.7-flash"},
	} {
		t.Run(tc.route.name, func(t *testing.T) {
			cfg := config.DefaultConfig()
			cfg.Providers[tc.provider] = config.ProviderConfig{
				BaseURL: upstream.URL, APIKey: "test-key", APIFormat: tc.provider,
				Models: []string{tc.model}, MaxConcurrent: 1,
			}
			probe := &nativeSlotProbe{}
			srv, _ := adaptiveServer(t, cfg, probe)
			w := httptest.NewRecorder()
			srv.httpServer.Handler.ServeHTTP(w, streamRequest(t, "", tc.route, nil))
			if w.Code != http.StatusBadGateway {
				t.Errorf("stream status = %d, want 502: %s", w.Code, w.Body.String())
			}
			if probe.status != http.StatusOK || probe.err != nil {
				t.Errorf("post-plugin token count = %d, %v; want 200 on the same provider", probe.status, probe.err)
			}
		})
	}
}

func TestNativeStreamMapsRateLimitBeforeProviderBodyEnds(t *testing.T) {
	routes := []streamRoute{nativeRoute, genaiNativeRoute}
	// A native stream refused with a provider 4xx reports that status, mapped
	// to gateway-owned fields.
	testNativeProviderRejection(t, routes, http.StatusTooManyRequests, "", true,
		nativeRejection{http.StatusTooManyRequests, "rate_limit_error", "RESOURCE_EXHAUSTED"})
}

// nativeRejection is the answer a native route gives for a refused provider
// request: the HTTP status, the Anthropic error type and the GenAI status name.
type nativeRejection struct {
	status      int
	anthropic   string
	genaiStatus string
}

func testNativeProviderRejection(t *testing.T, routes []streamRoute, status int, location string, holdBody bool, want nativeRejection) {
	t.Helper()
	const marker = "provider-response-detail"
	releaseBody := make(chan struct{})
	defer close(releaseBody) // after the clients receive their mapped errors
	upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if location != "" && r.URL.Path == location {
			t.Error("redirect destination received a request")
			io.WriteString(w, `{}`)
			return
		}
		if r.Method != http.MethodPost {
			io.WriteString(w, `{"data":[]}`)
			return
		}
		if location != "" {
			w.Header().Set("Location", location)
		}
		w.WriteHeader(status)
		io.WriteString(w, marker)
		if holdBody {
			w.(http.Flusher).Flush()
			<-releaseBody
		}
	}))
	t.Cleanup(upstream.Close)
	gateway := streamingGateway(t, upstream.URL)
	client := &http.Client{Timeout: 5 * time.Second}
	wantCode := fmt.Sprintf("provider_%d", status)
	wantMessage := models.UpstreamRejectionMessage(status)
	for _, route := range routes {
		t.Run(route.name, func(t *testing.T) {
			resp, err := client.Do(streamRequest(t, gateway, route, nil))
			if err != nil {
				t.Fatal(err)
			}
			defer resp.Body.Close()
			data, err := io.ReadAll(resp.Body)
			if err != nil {
				t.Fatal(err)
			}
			body := string(data)
			if resp.StatusCode != want.status {
				t.Fatalf("status = %d, want %d: %s", resp.StatusCode, want.status, body)
			}
			if got := resp.Header.Get("Content-Type"); !strings.HasPrefix(got, "application/json") {
				t.Errorf("Content-Type = %q, want application/json", got)
			}
			if strings.Contains(body, marker) {
				t.Errorf("response contains the provider body: %s", body)
			}
			if resp.Header.Get("Location") != "" || (location != "" && strings.Contains(body, location)) {
				t.Error("mapped response contains the provider Location")
			}
			if strings.HasPrefix(route.path, nativeRoute.path) {
				e := decodeAnthropicError(t, body).Error
				if e.Type != want.anthropic || e.Code == nil || *e.Code != wantCode || e.Message != wantMessage {
					t.Errorf("want an Anthropic %s %s error, got %s", want.anthropic, wantCode, body)
				}
			} else {
				var payload genaiErrorBody
				if err := json.Unmarshal(data, &payload); err != nil {
					t.Fatal(err)
				}
				if e := payload.Error; e.Code != want.status || e.Status != want.genaiStatus || e.Message != wantMessage {
					t.Errorf("want a GenAI %d %s error, got %s", want.status, want.genaiStatus, body)
				}
			}
		})
	}
}

// A GenAI stream holds its latest chunk back to carry the cost. A stream that
// fails must still send that chunk, ahead of the error.
func TestGenAIHeldChunkIsSentBeforeAnError(t *testing.T) {
	for _, route := range []streamRoute{genaiNativeRoute, genaiTranslatedRoute} {
		t.Run(route.name, func(t *testing.T) {
			upstream, _ := streamingUpstream(t, upstreamStalls)
			gateway := streamingGateway(t, upstream.URL)

			_, body := postStream(t, gateway, route, map[string]string{
				"x-agentcc-include-metadata": "true",
				"x-agentcc-timeout":          "300ms",
			})

			frames := sseFrames(body)
			if len(frames) < 2 || !strings.Contains(frames[0].data, `"hi"`) {
				t.Fatalf("the chunk that arrived before the deadline was not sent first:\n%s", body)
			}
			streamError(t, body)
		})
	}
}

// slowPostPlugin stands in for a post-stage plugin that makes a network call.
type slowPostPlugin struct{}

const slowPostDuration = 400 * time.Millisecond

func (slowPostPlugin) Name() string  { return "slow_post" }
func (slowPostPlugin) Priority() int { return 100 }
func (slowPostPlugin) ProcessRequest(context.Context, *models.RequestContext) pipeline.PluginResult {
	return pipeline.ResultContinue()
}

func (slowPostPlugin) ProcessResponse(context.Context, *models.RequestContext) pipeline.PluginResult {
	time.Sleep(slowPostDuration)
	return pipeline.ResultContinue()
}

func TestNativeRejectionLatencyIncludesPostPlugins(t *testing.T) {
	upstream, _ := streamingUpstream(t, upstreamRejects)
	gateway := streamingGateway(t, upstream.URL, slowPostPlugin{})
	resp, body := postStream(t, gateway, nonStreaming(nativeRoute), nil)
	if resp.StatusCode != http.StatusTooManyRequests {
		t.Fatalf("status = %d, want 429: %s", resp.StatusCode, body)
	}
	value := resp.Header.Get("x-agentcc-latency-ms")
	if latency, err := time.ParseDuration(value + "ms"); err != nil || latency < slowPostDuration {
		t.Errorf("latency = %q ms, want at least %v", value, slowPostDuration)
	}
}

// The terminal event waits for the post-plugins only when it carries their
// result. SDK helpers return the final response on that event, so holding it
// for every caller would add the post-plugins' time to every stream.
func TestTerminalEventWaitsForPostPluginsOnlyForMetadata(t *testing.T) {
	upstream, _ := streamingUpstream(t, upstreamFinishes)
	gateway := streamingGateway(t, upstream.URL, slowPostPlugin{})

	terminal := map[string]string{
		nativeRoute.name:     "event: message_stop",
		translatedRoute.name: "event: message_stop",
		responsesRoute.name:  "event: response.completed",
	}
	// timeToTerminal is how long the client waits for the terminal event.
	timeToTerminal := func(t *testing.T, route streamRoute, headers map[string]string) time.Duration {
		start := time.Now()
		resp, err := http.DefaultClient.Do(streamRequest(t, gateway, route, headers))
		if err != nil {
			t.Fatal(err)
		}
		defer resp.Body.Close()
		reader := bufio.NewReader(resp.Body)
		for {
			line, err := reader.ReadString('\n')
			if strings.HasPrefix(line, terminal[route.name]) {
				return time.Since(start)
			}
			if err != nil {
				t.Fatalf("no terminal event: %v", err)
			}
		}
	}
	for _, route := range []streamRoute{nativeRoute, translatedRoute, responsesRoute} {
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

// A streamed /v1/responses call carries its usage on response.completed.
// The relay used to pass it by, so every such call went unpriced.
func TestResponsesStreamIsPricedFromTheTerminalEvent(t *testing.T) {
	capture := &capturePlugin{}
	upstream, _ := streamingUpstream(t, upstreamFinishes)
	gateway := streamingGateway(t, upstream.URL, capture)

	postStream(t, gateway, responsesRoute, nil)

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

// The relays stop at the terminal event, but must still read the upstream to
// its end: closed early, the transport drops the connection, and every
// streamed call pays for a new TCP and TLS handshake.
func TestStreamRelayKeepsTheUpstreamConnection(t *testing.T) {
	upstream, conns := streamingUpstream(t, upstreamFinishes)
	gateway := streamingGateway(t, upstream.URL)

	for range 4 {
		postStream(t, gateway, nativeRoute, nil)
		postStream(t, gateway, responsesRoute, nil)
	}
	for _, path := range []string{"/v1/messages", "/v1/responses"} {
		seen, _ := conns.Load(path)
		count := 0
		seen.(*sync.Map).Range(func(any, any) bool { count++; return true })
		if count != 1 {
			t.Errorf("%s: four streamed calls used %d upstream connections, want 1", path, count)
		}
	}
}

func TestResponsesTerminalErrorKeepsTheUpstreamConnection(t *testing.T) {
	const failed = `data: {"type":"response.failed","response":{"error":{"message":"provider-only detail"}}}` + "\n\n"
	// Keep more bytes after the terminal event than the relay reads ahead.
	tail := ": " + strings.Repeat("x", 64<<10) + "\n\n"
	var peers sync.Map
	upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if !strings.HasSuffix(r.URL.Path, "/responses") {
			io.WriteString(w, `{"data":[]}`)
			return
		}
		peers.Store(r.RemoteAddr, true)
		w.Header().Set("Content-Type", "text/event-stream")
		io.WriteString(w, failed+tail)
	}))
	t.Cleanup(upstream.Close)
	capture := &capturePlugin{}
	gateway := streamingGateway(t, upstream.URL, capture)
	for range 2 {
		_, body := postStream(t, gateway, responsesRoute, nil)
		assertMappedStreamError(t, body, "", "response.failed", "provider_502", "provider-only detail")
	}
	count := 0
	peers.Range(func(any, any) bool { count++; return true })
	if count != 1 || capture.runs.Load() != 2 {
		t.Errorf("two streams used %d connections and ran post-plugins %d times, want 1 and 2", count, capture.runs.Load())
	}
}

func TestResponsesNestedErrorKeepsTheUpstreamConnection(t *testing.T) {
	const nested = `data: {"type":"response.output_item.done","item":{"type":"function_call","error":{"message":"provider-only detail"}}}` + "\n\n"
	// Keep more bytes after the error than the relay reads ahead.
	tail := ": " + strings.Repeat("x", 64<<10) + "\n\n"
	var peers sync.Map
	upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if !strings.HasSuffix(r.URL.Path, "/responses") {
			io.WriteString(w, `{"data":[]}`)
			return
		}
		peers.Store(r.RemoteAddr, true)
		w.Header().Set("Content-Type", "text/event-stream")
		io.WriteString(w, nested+tail)
	}))
	t.Cleanup(upstream.Close)
	capture := &capturePlugin{}
	gateway := streamingGateway(t, upstream.URL, capture)
	for range 2 {
		_, body := postStream(t, gateway, responsesRoute, nil)
		assertMappedStreamError(t, body, "", "error", "provider_502", "provider-only detail")
	}
	count := 0
	peers.Range(func(any, any) bool { count++; return true })
	if count != 1 || capture.runs.Load() != 2 {
		t.Errorf("two streams used %d connections and ran post-plugins %d times, want 1 and 2", count, capture.runs.Load())
	}
}

func TestResponsesCapitalizedErrorEventWithoutDataIsMapped(t *testing.T) {
	for _, tc := range []struct{ name, frame string }{
		{"no data", "event: Error\n\n"},
		{"sentinel", "event: Error\ndata: [DONE]\n\n"},
	} {
		t.Run(tc.name, func(t *testing.T) {
			capture := &capturePlugin{}
			gateway := gatewayForEventStream(t, tc.frame, capture)
			_, body := postStream(t, gateway, responsesRoute, nil)
			assertMappedStreamError(t, body, "", "error", "provider_502", "Error")
			if capture.runs.Load() != 1 || capture.status.Load() != http.StatusBadGateway {
				t.Errorf("post-plugins ran %d times with status %d, want once with 502", capture.runs.Load(), capture.status.Load())
			}
		})
	}
}

// /v1/messages reports the timeout it applied, as every other route does.
func TestAnthropicMessagesReportsTheAppliedTimeout(t *testing.T) {
	upstream, _ := streamingUpstream(t, upstreamFinishes)
	gateway := streamingGateway(t, upstream.URL)

	resp, _ := postStream(t, gateway, nativeRoute, map[string]string{"x-agentcc-timeout": "7s"})

	if got := resp.Header.Get("x-agentcc-timeout-ms"); got != "7000" {
		t.Errorf("x-agentcc-timeout-ms = %q, want 7000", got)
	}
}

func TestClosedStreamError(t *testing.T) {
	live := context.Background()
	expired, cancelExpired := context.WithDeadline(context.Background(), time.Now().Add(-time.Second))
	defer cancelExpired()
	gone, cancelGone := context.WithCancel(context.Background())
	cancelGone()

	closedWith := func(err error) <-chan error {
		ch := make(chan error, 1)
		if err != nil {
			ch <- err
		}
		close(ch)
		return ch
	}

	cases := []struct {
		name         string
		ctx          context.Context
		errCh        <-chan error
		wantFinished bool
		wantStatus   int
	}{
		{"closed cleanly", live, closedWith(nil), true, 0},
		{"provider error waiting", live, closedWith(models.ErrGatewayTimeout("stream read timed out")), false, http.StatusGatewayTimeout},
		{"plain error waiting", live, closedWith(errors.New("connection reset")), false, http.StatusBadGateway},
		{"deadline, no error", expired, closedWith(nil), false, http.StatusGatewayTimeout},
		{"client left", gone, closedWith(nil), false, 0},
		{"still open", live, make(chan error), true, 0},
		{"nil channel", live, nil, true, 0},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			apiErr, finished := closedStreamError(tc.ctx, tc.errCh)
			if finished != tc.wantFinished {
				t.Errorf("finished = %v, want %v", finished, tc.wantFinished)
			}
			status := 0
			if apiErr != nil {
				status = apiErr.Status
			}
			if status != tc.wantStatus {
				t.Errorf("error status = %d (%v), want %d", status, apiErr, tc.wantStatus)
			}
		})
	}
}

func TestStreamEndError(t *testing.T) {
	gone, cancel := context.WithCancel(context.Background())
	cancel()
	if got := streamEndError(gone, context.Canceled); got != nil {
		t.Errorf("client left: got %v, want nil", got)
	}

	late, cancelLate := context.WithDeadline(context.Background(), time.Now().Add(-time.Second))
	defer cancelLate()
	if got := streamEndError(late, io.ErrUnexpectedEOF); got == nil || got.Status != http.StatusGatewayTimeout {
		t.Errorf("deadline passed: got %v, want a 504", got)
	}

	live := context.Background()
	if got := streamEndError(live, io.ErrUnexpectedEOF); got == nil || got.Status != http.StatusBadGateway {
		t.Errorf("upstream cut: got %v, want a 502", got)
	}
	if got := streamEndError(live, fmt.Errorf("read: %w", context.DeadlineExceeded)); got == nil || got.Status != http.StatusGatewayTimeout {
		t.Errorf("provider ceiling: got %v, want a 504", got)
	}
}

func TestUpstreamStreamError(t *testing.T) {
	for payload, want := range map[string]string{
		`{"type":"error","error":{"type":"overloaded_error","message":"Overloaded"}}`:         "Overloaded",
		`{"type":"error","code":"server_error","message":"boom","param":null}`:                "boom",
		`{"type":"response.failed","response":{"status":"failed","error":{"message":"bad"}}}`: "bad",
		`not json`: "upstream reported an error in the stream",
	} {
		if got := upstreamStreamError([]byte(payload)); got.Status != http.StatusBadGateway || got.Message != want {
			t.Errorf("%s: got %d %q, want 502 %q", payload, got.Status, got.Message, want)
		}
	}
}

// A stream cut before its usage arrives has still spent tokens, which the
// provider bills. It used to be logged with none on chat and Responses, and
// with input only on /v1/messages; it is now priced from its prompt and the
// output relayed, and marked as an estimate.
func TestStreamCutShortIsPricedFromItsOutput(t *testing.T) {
	hiPrompt := chatPromptTokens(&models.ChatCompletionRequest{
		Messages: []models.Message{{Role: "user", Content: json.RawMessage(`"hi"`)}},
	})
	cut := map[string]models.Usage{
		chatRoute.name:       {PromptTokens: hiPrompt, CompletionTokens: 1}, // "hi"
		translatedRoute.name: {PromptTokens: hiPrompt, CompletionTokens: 1},
		nativeRoute.name:     {PromptTokens: 5, CompletionTokens: 3}, // input from message_start, "hello there"
		responsesRoute.name:  {PromptTokens: 1, CompletionTokens: 1}, // input "hi"
	}
	finished := map[string]models.Usage{
		chatRoute.name:       {PromptTokens: 5, CompletionTokens: 2},
		translatedRoute.name: {PromptTokens: 5, CompletionTokens: 2},
		nativeRoute.name:     {PromptTokens: 5, CompletionTokens: 2},
		responsesRoute.name:  {PromptTokens: 11, CompletionTokens: 7},
	}
	for _, route := range []streamRoute{chatRoute, translatedRoute, nativeRoute, responsesRoute} {
		for _, tc := range []struct {
			end       upstreamEnd
			want      models.Usage
			estimated bool
		}{
			{upstreamStalls, cut[route.name], true},
			{upstreamFinishes, finished[route.name], false},
		} {
			name := route.name + " finished"
			if tc.estimated {
				name = route.name + " cut at its deadline"
			}
			t.Run(name, func(t *testing.T) {
				capture := &capturePlugin{}
				upstream, _ := streamingUpstream(t, tc.end)
				gateway := streamingGateway(t, upstream.URL, capture)

				postStream(t, gateway, route, map[string]string{"x-agentcc-timeout": "300ms"})

				got := capture.usage.Load()
				if got == nil {
					t.Fatal("no usage recorded, want the request priced")
				}
				if got.PromptTokens != tc.want.PromptTokens || got.CompletionTokens != tc.want.CompletionTokens {
					t.Errorf("usage = %d in / %d out, want %d / %d",
						got.PromptTokens, got.CompletionTokens, tc.want.PromptTokens, tc.want.CompletionTokens)
				}
				if capture.estimated.Load() != tc.estimated {
					t.Errorf("usage_estimated = %v, want %v", capture.estimated.Load(), tc.estimated)
				}
			})
		}
	}
}

type chargeCapture struct {
	capturePlugin
	charge atomic.Value
}

func (p *chargeCapture) PostPriority() int { return 501 } // after cost
func (p *chargeCapture) ProcessResponse(ctx context.Context, rc *models.RequestContext) pipeline.PluginResult {
	p.charge.Store(rc.Metadata["cost"])
	return p.capturePlugin.ProcessResponse(ctx, rc)
}

func TestAnthropicStreamCacheAccounting(t *testing.T) {
	const model = "claude-sonnet-5-5"
	claude := func(r streamRoute) streamRoute {
		r.path = strings.ReplaceAll(r.path, "gpt-4o", model)
		r.body = strings.ReplaceAll(r.body, "gpt-4o", model)
		return r
	}
	chat := claude(chatRoute)
	both := []streamRoute{nativeRoute, chat}
	db := modeldb.New(map[string]*modeldb.ModelInfo{model: modeldb.BundledModels["claude-sonnet-4-20250514"]}, nil)
	const start = `{"input_tokens":10,"cache_read_input_tokens":900,"output_tokens":1}`
	hiPrompt := chatPromptTokens(&models.ChatCompletionRequest{Messages: []models.Message{{Role: "user", Content: json.RawMessage(`"hi"`)}}})
	for _, tc := range []struct {
		name                          string
		routes                        []streamRoute
		start, text                   string
		deltas                        []string // usage objects, deliberately independent of stop_reason
		prompt, output, reads, writes int
		estimated                     bool
		charge                        string
	}{
		{"late counts", both, `{"input_tokens":10,"cache_read_input_tokens":0}`, strings.Repeat("x", 17<<10), []string{`{"output_tokens":5,"cache_read_input_tokens":900,"cache_creation_input_tokens":100}`}, 1010, 5, 900, 100, false, ""},
		{"final zero retains reads", both, start, "hi", []string{`{"input_tokens":0,"output_tokens":87,"cache_creation_input_tokens":100}`}, 1000, 87, 900, 100, false, ""},
		{"cache revision after output", both, `{"input_tokens":10}`, "hi", []string{`{"output_tokens":5}`, `{"cache_read_input_tokens":900}`}, 910, 5, 900, 0, false, ""},
		{"cut after start", both, start, "", nil, 910, 0, 900, 0, true, ""},
		{"cut after text", []streamRoute{chat}, start, "hello there", nil, 910, 3, 900, 0, true, ""},
		{"deferred prompt cut", []streamRoute{chat}, `{"input_tokens":0,"output_tokens":1}`, "hello there", nil, hiPrompt, 3, 0, 0, true, ""},
		{"confirmed zero", []streamRoute{chat}, `{"input_tokens":10}`, "hi", []string{`{"input_tokens":0,"output_tokens":0}`}, 0, 0, 0, 0, false, ""},
		{"input-only revision cut", []streamRoute{claude(completionsRoute), claude(genaiTranslatedRoute)}, start, "hello there", []string{`{"cache_creation_input_tokens":100}`}, 1010, 3, 900, 100, true, ""},
		{"lifetime-only revision cut", []streamRoute{chat}, `{"input_tokens":10,"cache_creation_input_tokens":100}`, "hello there", []string{`{"cache_creation":{"ephemeral_1h_input_tokens":100}}`}, 110, 3, 0, 100, true, "0.000675"},
	} {
		for _, route := range tc.routes {
			t.Run(tc.name+"/"+route.name, func(t *testing.T) {
				upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
					if !strings.HasSuffix(r.URL.Path, "/messages") {
						io.WriteString(w, `{"data":[]}`)
						return
					}
					w.Header().Set("Content-Type", "text/event-stream")
					fmt.Fprintf(w, "event: message_start\ndata: "+`{"type":"message_start","message":{"id":"msg_1","model":%q,"usage":%s}}`+"\n\n", model, tc.start)
					if tc.text != "" {
						fmt.Fprintf(w, "event: content_block_delta\ndata: "+`{"type":"content_block_delta","delta":{"type":"text_delta","text":%q}}`+"\n\n", tc.text)
					}
					for _, delta := range tc.deltas {
						fmt.Fprintf(w, "event: message_delta\ndata: "+`{"type":"message_delta","usage":%s}`+"\n\n", delta)
					}
					if !tc.estimated {
						io.WriteString(w, "event: message_stop\ndata: {\"type\":\"message_stop\"}\n\n")
					}
				}))
				defer upstream.Close()
				capture := &chargeCapture{}
				price := cost.New(true, func() *modeldb.ModelDB { return db }, nil, nil)
				_, body := postStream(t, streamingGateway(t, upstream.URL, price, capture), route, nil)
				if route == chat && !tc.estimated {
					var final *models.Usage
					for _, frame := range sseFrames(body) {
						var c models.StreamChunk
						if json.Unmarshal([]byte(frame.data), &c) == nil && c.Usage != nil {
							if len(c.Choices) != 0 {
								t.Fatal("usage-only message_delta produced a choice")
							}
							final = c.Usage
						}
					}
					if final == nil || final.PromptTokens != tc.prompt || final.CachedTokens() != tc.reads || final.CacheCreationInputTokens != tc.writes || final.CompletionTokens != tc.output {
						t.Fatalf("final chat chunk usage=%+v", final)
					}
				}
				u := capture.usage.Load()
				if u == nil || u.PromptTokens != tc.prompt || u.CompletionTokens != tc.output || u.TotalTokens != tc.prompt+tc.output || u.CachedTokens() != tc.reads || u.CacheCreationInputTokens != tc.writes || capture.estimated.Load() != tc.estimated {
					t.Fatalf("accounted usage=%+v estimated=%t", u, capture.estimated.Load())
				}
				if tc.charge != "" && capture.charge.Load() != tc.charge {
					t.Errorf("cost=%v, want %s", capture.charge.Load(), tc.charge)
				}
			})
		}
	}
}

func TestStreamedCharsCountsEachDialectsDeltas(t *testing.T) {
	var n streamedChars
	n.addEvent([]byte(`{"type":"content_block_delta","index":0,"delta":{"type":"text_delta","text":"abc"}}`))
	n.addEvent([]byte(`{"type":"content_block_delta","index":1,"delta":{"type":"input_json_delta","partial_json":"{\"a\":1}"}}`))
	n.addEvent([]byte(`{"type":"content_block_delta","index":2,"delta":{"type":"thinking_delta","thinking":"hm"}}`))
	n.addEvent([]byte(`{"type":"response.output_text.delta","delta":"four"}`))
	n.addEvent([]byte(`{"type":"response.function_call_arguments.delta","delta":"{}"}`))
	text, reasoning := "xy", "z"
	n.addChunk(models.StreamChunk{Choices: []models.StreamChoice{{Delta: models.Delta{
		Content:          &text,
		ReasoningContent: &reasoning,
		ToolCalls:        []models.ToolCallDelta{{Function: &models.FunctionCallDelta{Arguments: "[1]"}}},
	}}}})
	if want := 3 + 7 + 2 + 4 + 2 + 2 + 1 + 3; int(n) != want {
		t.Errorf("streamedChars = %d, want %d", n, want)
	}
}

// Only text counts as text: an inline image, file data or encrypted reasoning
// would put a cut Responses stream's prompt at hundreds of thousands of tokens.
func TestResponsesPromptTokensCountsMediaAFixedAmount(t *testing.T) {
	image := "data:image/png;base64," + strings.Repeat("A", 1<<20)
	body, _ := json.Marshal(map[string]any{
		"model":        "gpt-4o",
		"instructions": "Be brief.",
		"input": []any{
			map[string]any{"type": "reasoning", "id": "rs_1", "encrypted_content": strings.Repeat("x", 1<<16), "summary": []any{}},
			map[string]any{"type": "message", "role": "user", "content": []any{
				map[string]any{"type": "input_text", "text": "What is this?"},
				map[string]any{"type": "input_image", "image_url": image, "detail": "auto"},
			}},
			map[string]any{"type": "function_call_output", "call_id": "c1", "output": "sunny"},
		},
	})
	want := estimatedTokens(len("Be brief.")+len("What is this?")+len("sunny")) + tokenizer.MediaPartTokens
	if got := responsesPromptTokens(body); got != want {
		t.Errorf("responsesPromptTokens = %d, want %d", got, want)
	}
	if got := responsesPromptTokens([]byte(`{"input":"hi"}`)); got != 1 {
		t.Errorf("a string input = %d tokens, want 1", got)
	}
}
