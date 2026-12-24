package server

import (
	"context"
	"io"
	"maps"
	"net/http"
	"net/http/httptest"
	"slices"
	"strings"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
	"github.com/futureagi/agentcc-gateway/internal/providers"
	"github.com/futureagi/agentcc-gateway/internal/streaming"
)

const testStreamLimit = 400 * time.Millisecond

// assistantsRoute is a streamed Assistants run, beside streamRoutes.
var (
	assistantsRoute  = streamRoute{"assistants run", "/v1/threads/thread_1/runs", `{"assistant_id":"asst_1","model":"gpt-4o","stream":true}`}
	assistantsStream = streamEndUpstream{
		head: b3AsstRunCreated + "event: thread.message.delta\ndata: {\"id\":\"msg_1\",\"object\":\"thread.message.delta\",\"delta\":{\"content\":[{\"index\":0,\"type\":\"text\",\"text\":{\"value\":\"hi\"}}]}}\n\n",
		tail: b3AsstRunFinished,
	}
)

// callEndPlugin records what a stream's post-plugins read of its end.
type callEndPlugin struct {
	capturePlugin
	callEnd string
}

func (p *callEndPlugin) ProcessResponse(ctx context.Context, rc *models.RequestContext) pipeline.PluginResult {
	p.callEnd = rc.Metadata[callEndMetadataKey]
	return p.capturePlugin.ProcessResponse(ctx, rc)
}

// limitedGateway is streamingGateway with these timeouts for a request and for a
// provider's answer, and ceiling as the longest a request may run.
func limitedGateway(t *testing.T, upstreamURL string, request, provider, ceiling time.Duration, plugin pipeline.Plugin, change ...func(*config.Config)) (string, *Server) {
	t.Helper()
	cfg := config.DefaultConfig()
	cfg.Server.DefaultRequestTimeout = request
	cfg.Server.MaxRequestTimeout = ceiling
	for name, model := range map[string][]string{"anthropic": {"claude-sonnet-5-5"}, "openai": {"gpt-4o", "tts-1"}, "gemini": {"gemini-3.7-flash"}} {
		cfg.Providers[name] = config.ProviderConfig{
			BaseURL: upstreamURL, APIKey: "test-key", APIFormat: name, Models: model, DefaultTimeout: provider,
		}
	}
	for _, f := range change {
		f(cfg)
	}
	registry, err := providers.NewRegistry(cfg)
	if err != nil {
		t.Fatal(err)
	}
	srv := New(cfg, "", registry, pipeline.NewEngine(plugin), nil, nil, nil, nil, testModelDBPtr(), nil, nil)
	releaseTestServer(t, srv)
	srv.ready.Store(true)
	ts := httptest.NewServer(srv.httpServer.Handler)
	t.Cleanup(ts.Close)
	return ts.URL, srv
}

// tricklingUpstream sends the start of a stream, then one more piece of it
// every gap, pieces times, and then its end.
func tricklingUpstream(t *testing.T, pieces int, gap time.Duration) *httptest.Server {
	t.Helper()
	ts := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		streams := maps.Clone(streamEndUpstreams)
		streams["/runs"] = assistantsStream
		for suffix, stream := range streams {
			if !strings.HasSuffix(r.URL.Path, suffix) {
				continue
			}
			_, _ = io.Copy(io.Discard, r.Body)
			contentType, piece := "text/event-stream", stream.head
			if suffix == "/audio/speech" {
				contentType = "audio/mpeg"
			} else {
				events := strings.SplitAfter(stream.head, "\n\n")
				piece = events[len(events)-2]
			}
			w.Header().Set("Content-Type", contentType)
			send := func(s string) {
				_, _ = io.WriteString(w, s)
				w.(http.Flusher).Flush()
			}
			send(stream.head)
			for range pieces {
				select {
				case <-r.Context().Done():
					return
				case <-time.After(gap):
				}
				send(piece)
			}
			send(stream.tail)
			return
		}
		_, _ = io.WriteString(w, `{"data":[]}`)
	}))
	t.Cleanup(ts.Close)
	return ts
}

func errorsOf(srv *Server) (n int64) {
	for _, name := range []string{"openai", "anthropic", "gemini"} {
		n += srv.handlers.healthMonitor.GetHealth(name).ErrorCount
	}
	return n
}

// The timeout of a request ended every stream that took longer, also one the
// model was still writing.
func TestAStreamThatStillArrivesOutlivesTheTimeout(t *testing.T) {
	for _, route := range append(slices.Clone(streamRoutes), assistantsRoute) {
		t.Run(route.name, func(t *testing.T) {
			t.Parallel()
			plugin := &callEndPlugin{}
			gateway, srv := limitedGateway(t, tricklingUpstream(t, 12, testStreamLimit/4).URL, testStreamLimit, testStreamLimit, time.Minute, plugin)
			began := time.Now()
			_, body := postStream(t, gateway, route, nil)
			if took := time.Since(began); took < 2*testStreamLimit {
				t.Fatalf("the stream took %s, too short to show anything", took)
			}
			if strings.Contains(body, "timed out") || plugin.status.Load() != http.StatusOK {
				t.Errorf("recorded as %d, want 200 and the whole stream:\n%s", plugin.status.Load(), body)
			}
			if plugin.callEnd != "" || plugin.runs.Load() != 1 || errorsOf(srv) != 0 {
				t.Errorf("call_end %q, settled %d times, %d provider errors; want a finished stream, settled once", plugin.callEnd, plugin.runs.Load(), errorsOf(srv))
			}
		})
	}
}

// A provider that goes silent mid-stream is still cut at the timeout, that of the
// request or its own, as the gateway's timeout and not as a client that left.
func TestASilentStreamStillEndsAtTheTimeout(t *testing.T) {
	for _, tt := range []struct {
		name              string
		request, provider time.Duration
	}{
		{"the request's timeout", testStreamLimit, time.Minute},
		{"the provider's timeout", time.Minute, testStreamLimit},
	} {
		for _, route := range streamRoutes {
			t.Run(tt.name+"/"+route.name, func(t *testing.T) {
				t.Parallel()
				plugin := &callEndPlugin{}
				upstream, _ := streamingUpstream(t, upstreamStalls)
				gateway, srv := limitedGateway(t, upstream.URL, tt.request, tt.provider, time.Minute, plugin)
				began := time.Now()
				_, body := postStream(t, gateway, route, nil)
				if took := time.Since(began); took < testStreamLimit || took > 5*time.Second {
					t.Errorf("ended after %s, want about %s", took, testStreamLimit)
				}
				if _, message := streamError(t, body); !strings.Contains(message, "timed out") {
					t.Errorf("error %q, want a timeout", message)
				}
				assertNotFinished(t, body)
				if plugin.status.Load() != http.StatusGatewayTimeout || plugin.runs.Load() != 1 || plugin.callEnd == callEndClientCancelled {
					t.Errorf("recorded as %d, call_end %q, settled %d times; want one 504 of the gateway", plugin.status.Load(), plugin.callEnd, plugin.runs.Load())
				}
				if route.name == chatRoute.name && errorsOf(srv) != 1 {
					t.Errorf("%d provider errors, want the silence counted", errorsOf(srv))
				}
			})
		}
	}
}

// The limits on the whole answer still hold: the server's ceiling and the time
// the caller set. A provider that was still sending is not blamed for them.
func TestAStreamStillEndsAtTheLimitsOnTheWholeAnswer(t *testing.T) {
	for _, tt := range []struct {
		name    string
		ceiling time.Duration
		headers map[string]string
		routes  []streamRoute
	}{
		{"server.max_request_timeout", 3 * testStreamLimit, nil, streamRoutes},
		{"the caller's timeout", time.Minute, map[string]string{"x-agentcc-timeout": (3 * testStreamLimit).String()}, streamRoutes},
		{"the caller's deadline", time.Minute, map[string]string{"x-agentcc-deadline-ms": "1200"}, []streamRoute{chatRoute}},
	} {
		for _, route := range tt.routes {
			t.Run(tt.name+"/"+route.name, func(t *testing.T) {
				t.Parallel()
				plugin := &callEndPlugin{}
				gateway, srv := limitedGateway(t, tricklingUpstream(t, 1000, testStreamLimit/8).URL, testStreamLimit, testStreamLimit, tt.ceiling, plugin)
				began := time.Now()
				_, body := postStream(t, gateway, route, tt.headers)
				if took := time.Since(began); took < 2*testStreamLimit || took > 6*testStreamLimit {
					t.Errorf("ended after %s, want about %s", took, 3*testStreamLimit)
				}
				assertNotFinished(t, body)
				if plugin.status.Load() != http.StatusGatewayTimeout || plugin.runs.Load() != 1 {
					t.Errorf("recorded as %d, settled %d times; want one 504", plugin.status.Load(), plugin.runs.Load())
				}
				if n := errorsOf(srv); n != 0 {
					t.Errorf("%d provider errors for a provider that was still sending", n)
				}
			})
		}
	}
}

// waitingUpstream answers a path that ends in answers with a stream, and every
// other one with nothing but keep-alives.
func waitingUpstream(t *testing.T, answers string) *httptest.Server {
	t.Helper()
	ts := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Method != http.MethodPost {
			_, _ = io.WriteString(w, `{"data":[]}`)
			return
		}
		_, _ = io.Copy(io.Discard, r.Body)
		w.Header().Set("Content-Type", "text/event-stream")
		if answers != "" && strings.HasSuffix(r.URL.Path, answers) {
			stream := streamEndUpstreams[answers]
			_, _ = io.WriteString(w, stream.head+stream.tail)
			return
		}
		keepAlives := []string{": waiting\n\n", "data: {\"type\":\"ping\"}\n\n"}
		if strings.HasSuffix(r.URL.Path, "/messages") {
			keepAlives = append(keepAlives, "event: ping\ndata: {\"type\": \"ping\"}\n\n")
		}
		if strings.HasSuffix(r.URL.Path, "/responses") {
			keepAlives = append(keepAlives, "event: keepalive\ndata: {\"type\":\"keepalive\",\"sequence_number\":1}\n\n")
		}
		for i := 0; r.Context().Err() == nil; i++ {
			_, _ = io.WriteString(w, keepAlives[i%len(keepAlives)])
			w.(http.Flusher).Flush()
			time.Sleep(testStreamLimit / 8)
		}
	}))
	t.Cleanup(ts.Close)
	return ts
}

// The first words have the timeout, the request's or the provider's own,
// whatever keep-alives come before them.
func TestAStreamHasTheTimeoutForItsFirstWords(t *testing.T) {
	for name, request := range map[string]time.Duration{"the request's timeout": testStreamLimit, "the provider's timeout": 8 * testStreamLimit} {
		for _, route := range append(slices.Clone(eventRoutes), assistantsRoute) {
			t.Run(name+"/"+route.name, func(t *testing.T) {
				t.Parallel()
				plugin := &callEndPlugin{}
				gateway, _ := limitedGateway(t, waitingUpstream(t, "").URL, request, testStreamLimit, 10*testStreamLimit, plugin)
				began := time.Now()
				_, body := postStream(t, gateway, route, nil)
				if took := time.Since(began); took > 5*testStreamLimit || plugin.status.Load() != http.StatusGatewayTimeout {
					t.Errorf("recorded as %d after %s, want 504 after about %s: %s", plugin.status.Load(), took, testStreamLimit, body)
				}
			})
		}
	}
}

// Nothing has been sent to the caller then, so the next model can answer.
func TestAFallbackAnswersForAProviderThatOnlyKeepsAlive(t *testing.T) {
	gateway, _ := limitedGateway(t, waitingUpstream(t, "/messages").URL, 8*testStreamLimit, testStreamLimit, 10*testStreamLimit, &callEndPlugin{}, func(cfg *config.Config) {
		cfg.Routing.Failover = config.FailoverConfig{Enabled: true, MaxAttempts: 3, OnTimeout: true}
		cfg.Routing.Targets = map[string][]config.RoutingTargetConfig{"gpt-4o": {{Provider: "openai"}}}
		cfg.Routing.ModelFallbacks = map[string][]string{"gpt-4o": {"claude-sonnet-5-5"}}
	})
	resp, body := postStream(t, gateway, chatRoute, nil)
	if resp.StatusCode != http.StatusOK || !strings.Contains(body, "[DONE]") || strings.Contains(body, "error") {
		t.Errorf("%d, want the answer of the second model: %s", resp.StatusCode, body)
	}
}

// A model that thinks sends events all the time. On chat the caller gets
// nothing of them, and the stream has begun all the same.
func TestAModelMayThinkLongerThanTheTimeout(t *testing.T) {
	upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		_, _ = io.Copy(io.Discard, r.Body)
		w.Header().Set("Content-Type", "text/event-stream")
		send := func(s string) {
			_, _ = io.WriteString(w, s)
			w.(http.Flusher).Flush()
			time.Sleep(testStreamLimit / 4)
		}
		send("event: message_start\ndata: {\"type\":\"message_start\",\"message\":{\"id\":\"msg_1\",\"type\":\"message\",\"role\":\"assistant\",\"model\":\"claude-sonnet-5-5\",\"content\":[],\"usage\":{\"input_tokens\":5,\"output_tokens\":1}}}\n\n")
		send("event: content_block_start\ndata: {\"type\":\"content_block_start\",\"index\":0,\"content_block\":{\"type\":\"thinking\",\"thinking\":\"\"}}\n\n")
		for range 8 {
			send("event: content_block_delta\ndata: {\"type\":\"content_block_delta\",\"index\":0,\"delta\":{\"type\":\"thinking_delta\",\"thinking\":\"so\"}}\n\n")
		}
		send("event: content_block_delta\ndata: {\"type\":\"content_block_delta\",\"index\":1,\"delta\":{\"type\":\"text_delta\",\"text\":\"the answer\"}}\n\n" +
			"event: message_delta\ndata: {\"type\":\"message_delta\",\"delta\":{\"stop_reason\":\"end_turn\"},\"usage\":{\"output_tokens\":9}}\n\n" +
			"event: message_stop\ndata: {\"type\":\"message_stop\"}\n\n")
	}))
	t.Cleanup(upstream.Close)
	plugin := &callEndPlugin{}
	gateway, _ := limitedGateway(t, upstream.URL, testStreamLimit, testStreamLimit, 10*testStreamLimit, plugin)
	_, body := postStream(t, gateway, claudeChatRoute, nil)
	if plugin.status.Load() != http.StatusOK || !strings.Contains(body, "the answer") {
		t.Errorf("recorded as %d, want 200 and the answer: %s", plugin.status.Load(), body)
	}
}

func TestKeepsAlive(t *testing.T) {
	for raw, want := range map[string]bool{
		": waiting\n\n": true,
		":\r\n\r\n":     true,
		"event: ping\ndata: {\"type\": \"ping\"}\n\n":          true,
		"event: keepalive\ndata: {\"type\":\"keepalive\"}\n\n": true,
		"data: {\"candidates\":[]}\n\n":                        false,
		": waiting\ndata: {\"candidates\":[]}\n\n":             false,
		"event: message_start\ndata: {}\n\n":                   false,
		"[{\"candidates\":[]}":                                 false,
		"":                                                     true,
		"data: {\"type\":\"ping\"}\n\n":                        true,
		"data: {\"type\":\"message_start\"}\n\n":               false,
		"event: heartbeat\ndata: {}\n\n":                       true,
		"data:\n\n":                                            true,
		"id: 1\nretry: 5000\n\n":                               true,
		"id: 1\ndata: {\"candidates\":[]}\n\n":                 false,
		"data: [DONE]\n\n":                                     false,
	} {
		ev, _ := streaming.NewEventReader(strings.NewReader(raw)).Next()
		if got := keepsAlive(ev); got != want {
			t.Errorf("%q: %v, want %v", raw, got, want)
		}
	}
}
