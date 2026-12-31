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
	// Give the per-gap idle/provider limit enough headroom for a starved runner
	// while the fake provider trickles chunks every 50ms, and keep wholeLimit
	// strictly above idleLimit so every stream outlives the idle timeout before
	// ending at the whole-answer limit.
	const (
		idleLimit  = 2500 * time.Millisecond
		wholeLimit = 4 * time.Second
		minElapsed = 3 * time.Second
		maxElapsed = 30 * time.Second
	)
	for _, tt := range []struct {
		name    string
		ceiling time.Duration
		headers map[string]string
		routes  []streamRoute
	}{
		{"server.max_request_timeout", wholeLimit, nil, streamRoutes},
		{"the caller's timeout", time.Minute, map[string]string{"x-agentcc-timeout": wholeLimit.String()}, streamRoutes},
		{"the caller's deadline", time.Minute, map[string]string{"x-agentcc-deadline-ms": "4000"}, []streamRoute{chatRoute}},
	} {
		for _, route := range tt.routes {
			t.Run(tt.name+"/"+route.name, func(t *testing.T) {
				t.Parallel()
				plugin := &callEndPlugin{}
				gateway, srv := limitedGateway(t, tricklingUpstream(t, 1000, testStreamLimit/8).URL, idleLimit, idleLimit, tt.ceiling, plugin)
				began := time.Now()
				_, body := postStream(t, gateway, route, tt.headers)
				if took := time.Since(began); took < minElapsed || took > maxElapsed {
					t.Errorf("ended after %s, want about %s", took, wholeLimit)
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

// waitingUpstream answers a path that ends in answers with stream, and every
// other one with lead and then nothing but keep-alives.
func waitingUpstream(t *testing.T, answers, stream, lead string) *httptest.Server {
	t.Helper()
	ts := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Method != http.MethodPost {
			_, _ = io.WriteString(w, `{"data":[]}`)
			return
		}
		_, _ = io.Copy(io.Discard, r.Body)
		w.Header().Set("Content-Type", "text/event-stream")
		if answers != "" && strings.HasSuffix(r.URL.Path, answers) {
			_, _ = io.WriteString(w, stream)
			return
		}
		_, _ = io.WriteString(w, lead)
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
	type timeouts struct{ request, provider time.Duration }
	for name, limits := range map[string]timeouts{"the request's timeout": {testStreamLimit, time.Minute}, "the provider's timeout": {8 * testStreamLimit, testStreamLimit}} {
		for _, route := range append(slices.Clone(eventRoutes), assistantsRoute) {
			t.Run(name+"/"+route.name, func(t *testing.T) {
				t.Parallel()
				plugin := &callEndPlugin{}
				gateway, _ := limitedGateway(t, waitingUpstream(t, "", "", "").URL, limits.request, limits.provider, 10*testStreamLimit, plugin)
				began := time.Now()
				_, body := postStream(t, gateway, route, nil)
				if took := time.Since(began); took > 5*testStreamLimit || plugin.status.Load() != http.StatusGatewayTimeout {
					t.Errorf("recorded as %d after %s, want 504 after about %s: %s", plugin.status.Load(), took, testStreamLimit, body)
				}
			})
		}
	}
}

// roleChunk names the speaker of an answer, and nothing of the answer.
const roleChunk = "data: {\"id\":\"c1\",\"object\":\"chat.completion.chunk\",\"created\":1,\"model\":\"gpt-4o\",\"choices\":[{\"index\":0,\"delta\":{\"role\":\"assistant\"}}]}\n\n"

func TestARoleIsNotTheFirstWords(t *testing.T) {
	for _, route := range []streamRoute{chatRoute, translatedRoute, genaiTranslatedRoute, completionsRoute} {
		t.Run(route.name, func(t *testing.T) {
			t.Parallel()
			plugin := &callEndPlugin{}
			gateway, _ := limitedGateway(t, waitingUpstream(t, "", "", roleChunk).URL, testStreamLimit, time.Minute, 10*testStreamLimit, plugin)
			began := time.Now()
			_, body := postStream(t, gateway, route, nil)
			if took := time.Since(began); took > 5*testStreamLimit || plugin.status.Load() != http.StatusGatewayTimeout {
				t.Errorf("recorded as %d after %s, want 504 after about %s: %s", plugin.status.Load(), took, testStreamLimit, body)
			}
		})
	}
}

// Nothing has been sent to the caller then, so the next model can answer.
func TestAFallbackAnswersForAProviderThatOnlyKeepsAlive(t *testing.T) {
	stream := streamEndUpstreams["/messages"]
	gateway, _ := limitedGateway(t, waitingUpstream(t, "/messages", stream.head+stream.tail, "").URL, 8*testStreamLimit, testStreamLimit, 10*testStreamLimit, &callEndPlugin{}, func(cfg *config.Config) {
		cfg.Routing.Failover = config.FailoverConfig{Enabled: true, MaxAttempts: 3, OnTimeout: true}
		cfg.Routing.Targets = map[string][]config.RoutingTargetConfig{"gpt-4o": {{Provider: "openai"}}}
		cfg.Routing.ModelFallbacks = map[string][]string{"gpt-4o": {"claude-sonnet-5-5"}}
	})
	resp, body := postStream(t, gateway, chatRoute, nil)
	if resp.StatusCode != http.StatusOK || !strings.Contains(body, "[DONE]") || strings.Contains(body, "error") {
		t.Errorf("%d, want the answer of the second model: %s", resp.StatusCode, body)
	}
}

// A model that thinks sends events all the time, in whatever form its provider
// has for them. The caller can get nothing of them, and the stream has begun all
// the same: neither the request's timeout nor the provider's own cuts it.
func TestAModelMayThinkLongerThanTheTimeout(t *testing.T) {
	const (
		claudeStart  = "event: message_start\ndata: {\"type\":\"message_start\",\"message\":{\"id\":\"msg_1\",\"type\":\"message\",\"role\":\"assistant\",\"model\":\"claude-sonnet-5-5\",\"content\":[],\"usage\":{\"input_tokens\":5,\"output_tokens\":1}}}\n\n"
		claudeAnswer = "event: content_block_delta\ndata: {\"type\":\"content_block_delta\",\"index\":1,\"delta\":{\"type\":\"text_delta\",\"text\":\"the answer\"}}\n\n" +
			"event: message_delta\ndata: {\"type\":\"message_delta\",\"delta\":{\"stop_reason\":\"end_turn\"},\"usage\":{\"output_tokens\":9}}\n\n" +
			"event: message_stop\ndata: {\"type\":\"message_stop\"}\n\n"
		claudeThinks = "event: content_block_delta\ndata: {\"type\":\"content_block_delta\",\"index\":0,\"delta\":{\"type\":\"thinking_delta\",\"thinking\":\"so\"}}\n\n"
	)
	chatOf := func(model string) streamRoute {
		return streamRoute{"chat", "/v1/chat/completions", `{"model":"` + model + `","stream":true,"messages":[{"role":"user","content":"hi"}]}`}
	}
	data := func(events ...string) string { return "data: " + strings.Join(events, "\n\ndata: ") + "\n\n" }
	openAI := func(delta string) string {
		return data(`{"id":"c1","object":"chat.completion.chunk","created":1,"model":"gpt-4o","choices":[{"index":0,"delta":` + delta + `}]}`)
	}
	geminiPart := func(part, end string) string {
		return data(`{"candidates":[{"content":{"role":"model","parts":[` + part + `]}` + end + `}],"modelVersion":"gemini-3.7-flash"}`)
	}
	type form struct {
		name                   string
		routes                 []streamRoute
		start, thinks, answers string
		ownOnly                bool // the gateway cannot read it: the request's timeout holds on
	}
	openAIAnswer := openAI(`{"content":"the answer"}`) + streamEndUpstreams["/chat/completions"].tail
	translated := []streamRoute{chatRoute, translatedRoute, genaiTranslatedRoute, completionsRoute}
	forms := []form{
		{"claude", []streamRoute{chatOf("claude-sonnet-5-5")}, claudeStart, claudeThinks, claudeAnswer, false},
		{"claude without event lines", []streamRoute{chatOf("claude-sonnet-5-5")}, claudeStart, claudeThinks[strings.Index(claudeThinks, "data:"):], claudeAnswer, false},
		{"gemini thought", []streamRoute{chatOf("gemini-3.7-flash")}, "", geminiPart(`{"text":"so","thought":true}`, ""), geminiPart(`{"text":"the answer"}`, `,"finishReason":"STOP"`), false},
		{"gemini signature", []streamRoute{chatOf("gemini-3.7-flash")}, "", geminiPart(`{"text":"","thoughtSignature":"c2ln"}`, ""), geminiPart(`{"text":"the answer"}`, `,"finishReason":"STOP"`), false},
		{"a form the gateway does not know", []streamRoute{completionsRoute}, openAI(`{"role":"assistant"}`), openAI(`{"musing":"so"}`), openAIAnswer, false},
		{"a form the gateway does not know, on chat", []streamRoute{chatRoute}, openAI(`{"role":"assistant"}`), openAI(`{"musing":"so"}`), openAIAnswer, true},
	}
	for name, delta := range map[string]string{
		"reasoning_content": `{"reasoning_content":"so"}`,
		"reasoning":         `{"reasoning":"so"}`,
		"reasoning_details": `{"reasoning_details":[{"type":"reasoning.text","text":"so"}]}`,
		"refusal":           `{"refusal":"no"}`,
		"tool call":         `{"tool_calls":[{"index":0,"id":"call_1","type":"function","function":{"name":"look","arguments":""}}]}`,
		"signature":         `{"tool_calls":[{"index":0,"id":"call_1","type":"function","function":{"name":"look","arguments":""},"extra_content":{"google":{"thought_signature":"c2ln"}}}]}`,
	} {
		forms = append(forms, form{name, translated, openAI(`{"role":"assistant","content":""}`), openAI(delta), openAIAnswer, false})
	}
	for name, event := range map[string]string{
		"cohere thinking":  `{"type":"content-delta","index":0,"delta":{"message":{"content":{"thinking":"so"}}}}`,
		"cohere tool plan": `{"type":"tool-plan-delta","delta":{"message":{"tool_plan":"so"}}}`,
	} {
		forms = append(forms, form{name, []streamRoute{chatOf("command-a")}, data(`{"type":"message-start","id":"m1","delta":{"message":{"role":"assistant"}}}`), data(event),
			data(`{"type":"content-delta","index":1,"delta":{"message":{"content":{"text":"the answer"}}}}`, `{"type":"message-end","delta":{"finish_reason":"COMPLETE"}}`), false})
	}
	for _, f := range forms {
		upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
			_, _ = io.Copy(io.Discard, r.Body)
			w.Header().Set("Content-Type", "text/event-stream")
			for _, piece := range append(append([]string{f.start}, slices.Repeat([]string{f.thinks}, 10)...), f.answers) {
				_, _ = io.WriteString(w, piece)
				w.(http.Flusher).Flush()
				time.Sleep(testStreamLimit / 4)
			}
		}))
		t.Cleanup(upstream.Close)
		for name, request := range map[string]time.Duration{"the request's timeout": testStreamLimit, "the provider's timeout": 8 * testStreamLimit} {
			if f.ownOnly && request == testStreamLimit {
				continue
			}
			for _, route := range f.routes {
				t.Run(f.name+"/"+name+"/"+route.name, func(t *testing.T) {
					t.Parallel()
					plugin := &callEndPlugin{}
					gateway, srv := limitedGateway(t, upstream.URL, request, testStreamLimit, 20*testStreamLimit, plugin, func(cfg *config.Config) {
						cfg.Providers["cohere"] = config.ProviderConfig{BaseURL: upstream.URL, APIKey: "test-key", APIFormat: "cohere", Models: []string{"command-a"}, DefaultTimeout: testStreamLimit}
					})
					_, body := postStream(t, gateway, route, nil)
					if plugin.status.Load() != http.StatusOK || !strings.Contains(body, "the answer") || errorsOf(srv) != 0 {
						t.Errorf("recorded as %d with %d provider errors, want 200 and the answer: %s", plugin.status.Load(), errorsOf(srv), body)
					}
				})
			}
		}
	}
}

// The first model's thoughts say nothing of the second one, which has the
// timeouts for its own first words: the provider's when it sends nothing but
// keep-alives, and the request's when it accepts the call and goes on like that.
func TestAFallbackHasTheTimeoutsForItsOwnFirstWords(t *testing.T) {
	events := strings.SplitAfter(streamEndUpstreams["/messages"].head, "\n\n")
	thinks := events[0] + strings.Replace(events[1], `"content_block":{"type":"text","text":""}`, `"content_block":{"type":"thinking","thinking":""}`, 1)
	for name, lead := range map[string]string{
		"keep-alives":              "",
		"a role, then keep-alives": roleChunk,
	} {
		t.Run(name, func(t *testing.T) {
			t.Parallel()
			gateway, _ := limitedGateway(t, waitingUpstream(t, "/messages", thinks, lead).URL, 2*testStreamLimit, testStreamLimit, 20*testStreamLimit, &callEndPlugin{}, func(cfg *config.Config) {
				cfg.Routing.Failover = config.FailoverConfig{Enabled: true, MaxAttempts: 3, OnTimeout: true, OnStatusCodes: []int{502}}
				cfg.Routing.Targets = map[string][]config.RoutingTargetConfig{"claude-sonnet-5-5": {{Provider: "anthropic"}}}
				cfg.Routing.ModelFallbacks = map[string][]string{"claude-sonnet-5-5": {"gpt-4o"}}
			})
			began := time.Now()
			resp, body := postStream(t, gateway, claudeChatRoute, nil)
			if took := time.Since(began); took < testStreamLimit || took > 10*testStreamLimit || resp.StatusCode < 500 {
				t.Errorf("%d after %s, want an error after at most about %s: %s", resp.StatusCode, took, 2*testStreamLimit, body)
			}
		})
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
