package server

import (
	"context"
	"fmt"
	"io"
	"net/http"
	"net/http/httptest"
	"slices"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/guardrails"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
	authplugin "github.com/futureagi/agentcc-gateway/internal/plugins/auth"
	"github.com/futureagi/agentcc-gateway/internal/streaming"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

// flushRoute is a streamed route with the events of its provider: what opens the stream,
// one with the text %s, what ends it, and an error of the provider's.
type flushRoute struct {
	name, path, body         string
	start, text, end, failed string
}

const (
	flushChatChunk = `data: {"id":"c","object":"chat.completion.chunk","model":"m","choices":[{"index":0,"delta":{%s}%s}]%s}` + "\n\n"
	flushChatUsage = `,"usage":{"prompt_tokens":5,"completion_tokens":3,"total_tokens":8}`
	flushGenAIText = `data: {"candidates":[{"content":{"role":"model","parts":[{"text":"%s"}]}%s}]%s}` + "\n\n"
	flushMessages  = `{"model":%q,"stream":true,"max_tokens":16,"messages":[{"role":"user","content":"hi"}]}`
	flushContents  = `{"contents":[{"role":"user","parts":[{"text":"hi"}]}]}`
)

func flushRoutes() []flushRoute {
	chat := flushRoute{start: fmt.Sprintf(flushChatChunk, `"role":"assistant","content":""`, "", ""), text: fmt.Sprintf(flushChatChunk, `"content":"%s"`, "", ""),
		end:    fmt.Sprintf(flushChatChunk, "", `,"finish_reason":"stop"`, flushChatUsage) + "data: [DONE]\n\n",
		failed: "data: {\"error\":{\"message\":\"down\",\"type\":\"server_error\",\"code\":\"overloaded\"}}\n\n"}
	overChat := func(name, path, body string) flushRoute {
		rt := chat
		rt.name, rt.path, rt.body = name, path, body
		return rt
	}
	routes := []flushRoute{
		overChat("chat", "/v1/chat/completions", `{"model":"gpt-5.5","stream":true,"messages":[{"role":"user","content":"hi"}]}`),
		overChat("completions", "/v1/completions", `{"model":"gpt-5.5","stream":true,"prompt":"hi"}`),
		overChat("messages over chat", "/v1/messages", fmt.Sprintf(flushMessages, "gpt-5.5")),
		overChat("generateContent over chat", "/v1beta/models/gpt-5.5:streamGenerateContent?alt=sse", flushContents),
		{"messages", "/v1/messages", fmt.Sprintf(flushMessages, "claude-sonnet-5-5"),
			"event: message_start\ndata: {\"type\":\"message_start\",\"message\":{\"id\":\"m\",\"type\":\"message\",\"role\":\"assistant\",\"model\":\"claude-sonnet-5-5\",\"content\":[],\"usage\":{\"input_tokens\":5,\"output_tokens\":0}}}\n\nevent: content_block_start\ndata: {\"type\":\"content_block_start\",\"index\":0,\"content_block\":{\"type\":\"text\",\"text\":\"\"}}\n\n",
			"event: content_block_delta\ndata: {\"type\":\"content_block_delta\",\"index\":0,\"delta\":{\"type\":\"text_delta\",\"text\":\"%s\"}}\n\n",
			"event: content_block_stop\ndata: {\"type\":\"content_block_stop\",\"index\":0}\n\nevent: message_delta\ndata: {\"type\":\"message_delta\",\"delta\":{\"stop_reason\":\"end_turn\"},\"usage\":{\"output_tokens\":3}}\n\nevent: message_stop\ndata: {\"type\":\"message_stop\"}\n\n",
			"event: error\ndata: {\"type\":\"error\",\"error\":{\"type\":\"overloaded_error\",\"message\":\"down\"}}\n\n"},
		{"responses", "/v1/responses", `{"model":"gpt-5.5","stream":true,"input":"hi"}`,
			"event: response.created\ndata: {\"type\":\"response.created\",\"response\":{\"id\":\"r\",\"model\":\"gpt-5.5\",\"status\":\"in_progress\",\"output\":[]}}\n\n",
			"event: response.output_text.delta\ndata: {\"type\":\"response.output_text.delta\",\"delta\":\"%s\"}\n\n",
			"event: response.completed\ndata: {\"type\":\"response.completed\",\"response\":{\"id\":\"r\",\"model\":\"gpt-5.5\",\"status\":\"completed\",\"output\":[],\"usage\":{\"input_tokens\":5,\"output_tokens\":3,\"total_tokens\":8}}}\n\n",
			"event: error\ndata: {\"type\":\"error\",\"code\":\"server_error\",\"message\":\"down\"}\n\n"},
		{"generateContent", "/v1beta/models/gemini-3.8-flash:streamGenerateContent?alt=sse", flushContents,
			"", fmt.Sprintf(flushGenAIText, "%s", "", ""),
			fmt.Sprintf(flushGenAIText, "", `,"finishReason":"STOP"`, `,"usageMetadata":{"promptTokenCount":5,"candidatesTokenCount":3,"totalTokenCount":8}`),
			"data: {\"error\":{\"code\":503,\"message\":\"down\",\"status\":\"UNAVAILABLE\"}}\n\n"},
		{"a run of an assistant", "/v1/threads/t/runs", `{"assistant_id":"a","stream":true}`,
			"event: thread.run.created\ndata: {\"id\":\"run\",\"object\":\"thread.run\",\"status\":\"queued\"}\n\n",
			"event: thread.message.delta\ndata: {\"id\":\"msg\",\"object\":\"thread.message.delta\",\"delta\":{\"content\":[{\"index\":0,\"type\":\"text\",\"text\":{\"value\":\"%s\"}}]}}\n\n",
			"event: done\ndata: [DONE]\n\n", "event: error\ndata: {\"error\":{\"message\":\"down\",\"type\":\"server_error\"}}\n\n"},
	}
	overMessages := routes[4]
	overMessages.name, overMessages.path, overMessages.body = "responses over messages", "/v1/responses", `{"model":"claude-sonnet-5-5","stream":true,"input":"hi"}`
	return append(routes, overMessages)
}

// texts are the events with the words from to to-1 of rt.
func (rt flushRoute) texts(from, to int) string {
	var b strings.Builder
	for i := from; i < to; i++ {
		fmt.Fprintf(&b, rt.text, flushWord(i))
	}
	return b.String()
}

// words are the words of texts alone.
func (flushRoute) words(from, to int) (text string) {
	for i := from; i < to; i++ {
		text += flushWord(i)
	}
	return text
}

func flushWord(i int) string { return fmt.Sprintf("word-%d.", i) }

// flushClient is what a client has read of its stream so far, and what the gateway does for
// it.
type flushClient struct {
	mu      sync.Mutex
	got     strings.Builder
	flushes atomic.Int64
	waits   atomic.Bool // something is written and not flushed
	refuses string      // the client leaves at a write with it, and that write fails
	leave   func()
	began   chan struct{} // closed when the client has the start of its answer
	ended   chan struct{} // closed when the gateway gives up the provider's stream
}

func (c *flushClient) Write(p []byte) (int, error) {
	c.mu.Lock()
	defer c.mu.Unlock()
	return c.got.Write(p)
}

func (c *flushClient) text() string {
	c.mu.Lock()
	defer c.mu.Unlock()
	return c.got.String()
}

// gets waits until the client has word i. It gives up when a longer wait for a check or a
// provider would show it.
func (c *flushClient) gets(i int) bool {
	for end := time.Now().Add(3 * time.Second); time.Now().Before(end); time.Sleep(time.Millisecond) {
		if strings.Contains(c.text(), flushWord(i)) {
			return true
		}
	}
	return false
}

// flushGateway answers a call of rt over a connection, with send as the provider's stream,
// and counts how often the client's writer is flushed.
func flushGateway(t *testing.T, rt flushRoute, headers map[string]string, client *flushClient, send func(write func(string)) (last string), plugins []pipeline.Plugin, configure func(*config.Config, map[string]guardrails.Guardrail), setUp ...func(*Server)) (flushes int64) {
	t.Helper()
	up := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		_, _ = io.Copy(io.Discard, r.Body)
		if r.Method != http.MethodPost {
			fmt.Fprint(w, `{"data":[],"models":[]}`)
			return
		}
		w.Header().Set("Content-Type", "text/event-stream")
		_, _ = io.WriteString(w, send(func(events string) {
			_, _ = io.WriteString(w, events)
			w.(http.Flusher).Flush()
		})) // the last events come with the end of the stream
		if client.ended != nil {
			w.(http.Flusher).Flush()
			<-r.Context().Done()
			close(client.ended)
		}
	}))
	defer up.Close()
	static := map[string]guardrails.Guardrail{}
	srv, _ := runtimePolicyServer(t, up.URL, &tenant.GuardrailConfig{}, static, func(c *config.Config) {
		if configure != nil {
			configure(c, static)
		}
	})
	defer srv.asyncWorker.Stop()
	for _, change := range setUp {
		change(srv)
	}
	srv.handlers.engine = pipeline.NewEngine(append(plugins, authplugin.New(srv.handlers.keyStore, true))...)
	gateway := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		srv.httpServer.Handler.ServeHTTP(countedFlushes{w, client}, r)
	}))
	defer gateway.Close()
	ctx, leave := context.WithCancel(context.Background())
	defer leave()
	client.leave, client.began = leave, make(chan struct{})
	r, err := http.NewRequestWithContext(ctx, http.MethodPost, gateway.URL+rt.path, strings.NewReader(rt.body))
	if err != nil {
		t.Fatal(err)
	}
	for name, value := range map[string]string{"Authorization": "Bearer sk-agentcc-runtime-a", "Content-Type": "application/json", "anthropic-version": "2023-06-01", "OpenAI-Beta": "assistants=v2"} {
		r.Header.Set(name, value)
	}
	for name, value := range headers {
		r.Header.Set(name, value)
	}
	resp, err := http.DefaultClient.Do(r)
	if err != nil {
		t.Fatal(err)
	}
	defer resp.Body.Close()
	close(client.began)
	_, _ = io.Copy(client, resp.Body)
	if resp.StatusCode != http.StatusOK {
		t.Fatalf("HTTP %d: %s", resp.StatusCode, client.text())
	}
	return client.flushes.Load()
}

type countedFlushes struct {
	http.ResponseWriter
	client *flushClient
}

func (w countedFlushes) Flush()                      { _ = w.FlushError() }
func (w countedFlushes) Unwrap() http.ResponseWriter { return w.ResponseWriter }
func (w countedFlushes) Write(p []byte) (int, error) {
	if w.client.refuses != "" && strings.Contains(string(p), w.client.refuses) {
		<-w.client.began
		w.client.leave()
		return 0, io.ErrClosedPipe
	}
	w.client.waits.Store(true)
	return w.ResponseWriter.Write(p)
}
func (w countedFlushes) FlushError() error {
	w.client.flushes.Add(1)
	w.client.waits.Store(false)
	return http.NewResponseController(w.ResponseWriter).Flush()
}

// endWaits is a plugin after the answer that needs the client to have all that is written
// by then, and word last.
type endWaits struct {
	client *flushClient
	last   int
	ran    atomic.Bool
	late   atomic.Bool
}

func (*endWaits) Name() string  { return "end-waits" }
func (*endWaits) Priority() int { return 900 }
func (*endWaits) ProcessRequest(context.Context, *models.RequestContext) pipeline.PluginResult {
	return pipeline.ResultContinue()
}
func (p *endWaits) ProcessResponse(context.Context, *models.RequestContext) pipeline.PluginResult {
	p.ran.Store(true)
	p.late.Store(p.client.waits.Load() || !p.client.gets(p.last))
	return pipeline.ResultContinue()
}

// Events that arrive together leave the gateway before it waits: for more of the provider,
// and for the work at the end of the call.
func TestEventsOfAStreamLeaveBeforeTheGatewayWaits(t *testing.T) {
	for _, rt := range flushRoutes() {
		for _, metadata := range []string{"", "true"} {
			for _, ending := range []string{"end", "error", "cut"} {
				t.Run(rt.name+"/"+ending+"/metadata="+metadata, func(t *testing.T) {
					held := 0
					if metadata != "" && strings.HasPrefix(rt.name, "generateContent") {
						held = 1 // the latest event waits to carry the metadata
					}
					client := &flushClient{}
					plugin := &endWaits{client: client, last: 5 - held}
					flushGateway(t, rt, map[string]string{"x-agentcc-include-metadata": metadata}, client, func(write func(string)) string {
						write(rt.start + rt.texts(0, 3))
						if !client.gets(2 - held) {
							t.Error("the client has not got what came before the provider paused")
						}
						return rt.texts(3, 6) + map[string]string{"end": rt.end, "error": rt.failed}[ending]
					}, []pipeline.Plugin{plugin}, nil)
					if !plugin.ran.Load() || plugin.late.Load() {
						t.Error("the client has not got the text when the work at the end starts")
					}
					if got := client.text(); !strings.Contains(got, flushWord(5)) {
						t.Errorf("the client got %s", got)
					}
				})
			}
		}
	}
}

// holdStreams makes every stream one that a blocking check reads.
type holdStreams struct{}

func (holdStreams) Name() string  { return "hold-streams" }
func (holdStreams) Priority() int { return 1 }
func (holdStreams) ProcessRequest(_ context.Context, rc *models.RequestContext) pipeline.PluginResult {
	rc.Flags.AnswerBlockers |= models.AnswerReadByRules
	return pipeline.ResultContinue()
}
func (holdStreams) ProcessResponse(context.Context, *models.RequestContext) pipeline.PluginResult {
	return pipeline.ResultContinue()
}

// heldTurns is how often a held stream went on so far.
func heldTurns() float64 { return turnsOf("held") }

func turnsOf(kinds ...string) (turns float64) {
	for _, family := range streaming.Metrics() {
		for _, sample := range family.Samples {
			if slices.Contains(kinds, sample.Labels["kind"]) {
				turns += sample.Value
			}
		}
	}
	return turns
}

// The line of the streams knows on every route that a stream is held, whatever the route
// puts around the client's writer.
func TestTheLineKnowsHeldStreamsOnEveryRoute(t *testing.T) {
	for _, rt := range flushRoutes() {
		if rt.name == "a run of an assistant" {
			continue // no check reads its answer
		}
		t.Run(rt.name, func(t *testing.T) {
			client, before := &flushClient{}, heldTurns()
			flushGateway(t, rt, nil, client, func(write func(string)) string {
				write(rt.start + rt.texts(0, 3))
				for end := time.Now().Add(3 * time.Second); heldTurns() == before && time.Now().Before(end); {
					time.Sleep(time.Millisecond)
				}
				if heldTurns() == before {
					t.Error("no held stream had a turn")
				}
				if got := client.text(); strings.Contains(got, "word-") {
					t.Errorf("the client has %q before the check", got)
				}
				return rt.texts(3, 6) + rt.end
			}, []pipeline.Plugin{holdStreams{}}, nil)
			if got := client.text(); !strings.Contains(got, flushWord(0)) || !strings.Contains(got, flushWord(5)) {
				t.Errorf("the client got %s", got)
			}
		})
	}
}

// A stream whose text waits to be redacted gives way after each of its chunks. Its client has the
// text when the work at the end starts.
func TestAStreamThatIsRedactedTakesTurns(t *testing.T) {
	const words = 20
	rt, client := flushRoutes()[0], &flushClient{}
	turns := func() float64 { return turnsOf("ended", "overdue", "open", "held") }
	plugin, before := &endWaits{client: client, last: words - 1}, turns()
	flushGateway(t, rt, nil, client, func(write func(string)) string {
		write(rt.texts(0, 1)) // the stream opens with text
		for end := time.Now().Add(3 * time.Second); turns() == before && time.Now().Before(end); {
			time.Sleep(time.Millisecond)
		}
		if turns() == before {
			t.Error("no turn after the first chunk")
		}
		return rt.texts(1, words) + rt.end
	}, []pipeline.Plugin{plugin},
		func(c *config.Config, static map[string]guardrails.Guardrail) {
			check := streamResponseRedactor{}
			static[check.Name()] = check
			c.Guardrails.Rules = []config.GuardrailRuleConfig{{Name: check.Name(), Stage: "post", Mode: "sync", Action: "redact", Threshold: 0.5}}
			c.Guardrails.Streaming = config.StreamingGuardrailConfig{Enabled: true, CheckInterval: 1 << 20, FailureAction: "redact"}
		})
	if got := turns() - before; got < words {
		t.Errorf("%v turns for %d chunks", got, words)
	}
	if !plugin.ran.Load() || plugin.late.Load() {
		t.Errorf("the client has not got the text when the work at the end starts: %s", client.text())
	}
}

// waitingCheck is a check on the text of a stream that needs the client to have the text
// before the newest.
type waitingCheck struct {
	client *flushClient
	runs   atomic.Int64
	late   atomic.Bool
}

func (*waitingCheck) Name() string            { return "waiting-check" }
func (*waitingCheck) Stage() guardrails.Stage { return guardrails.StagePost }
func (c *waitingCheck) Check(context.Context, *guardrails.CheckInput) *guardrails.CheckResult {
	if n := int(c.runs.Add(1)); n >= 2 && n <= 6 && !c.client.gets(n-2) {
		c.late.Store(true)
	}
	return &guardrails.CheckResult{Pass: true}
}

func TestEventsOfAStreamLeaveBeforeACheckOfItsText(t *testing.T) {
	rt, client := flushRoutes()[0], &flushClient{}
	check := &waitingCheck{client: client}
	flushGateway(t, rt, nil, client, func(write func(string)) string { return rt.start + rt.texts(0, 6) + rt.end }, nil,
		func(c *config.Config, static map[string]guardrails.Guardrail) {
			static[check.Name()] = check
			c.Guardrails.DefaultTimeout = 10 * time.Second
			c.Guardrails.Rules = []config.GuardrailRuleConfig{{Name: check.Name(), Stage: "post", Mode: "sync", Action: "block", Threshold: 0.5}}
			c.Guardrails.Streaming = config.StreamingGuardrailConfig{Enabled: true, CheckInterval: 1, FailureAction: "disclaimer"}
		})
	if check.runs.Load() < 6 || check.late.Load() {
		t.Errorf("%d checks; one ran before the client had the text that came before it: %v", check.runs.Load(), check.late.Load())
	}
}

// Events that arrive together leave with few flushes, and as they came one by one.
func TestEventsThatArriveTogetherLeaveTogether(t *testing.T) {
	const words = 200
	for _, rt := range flushRoutes() {
		t.Run(rt.name, func(t *testing.T) {
			together, single := &flushClient{}, &flushClient{}
			flushes := flushGateway(t, rt, nil, together, func(write func(string)) string { return rt.start + rt.texts(0, words) + rt.end }, nil, nil)
			each := flushGateway(t, rt, nil, single, func(write func(string)) string {
				write(rt.start)
				for i := range words {
					write(rt.texts(i, i+1))
					if !single.gets(i) {
						t.Errorf("the client has not got word %d", i)
						return ""
					}
				}
				return rt.end
			}, nil, nil)
			t.Logf("%d flushes together, %d one by one", flushes, each)
			if each < words {
				t.Errorf("%d flushes for %d events that came one by one", each, words)
			}
			// The other routes have a queue in between. How full it is depends on the machine.
			if queued := strings.Contains(rt.name, " over ") || strings.HasPrefix(rt.start, "data:"); !queued && flushes > words/4 {
				t.Errorf("%d flushes for %d events that came together", flushes, words)
			}
			rest := together.text()
			for i := range words {
				at := strings.Index(rest, flushWord(i))
				if at < 0 {
					t.Fatalf("word %d is missing, or not in its place", i)
				}
				rest = rest[at:]
			}
		})
	}
}

// queuedStream is a provider whose stream has arrived whole.
type queuedStream struct{ scriptedChatProvider }

func (*queuedStream) StreamChatCompletion(context.Context, *models.ChatCompletionRequest) (<-chan models.StreamChunk, <-chan error) {
	chunks := make(chan models.StreamChunk, 100)
	for i := range cap(chunks) {
		text := flushWord(i)
		chunks <- models.StreamChunk{ID: "c", Model: "queued", Choices: []models.StreamChoice{{Delta: models.Delta{Content: &text}}}}
	}
	close(chunks)
	return chunks, nil
}

func TestQueuedChunksLeaveTogether(t *testing.T) {
	for _, rt := range flushRoutes()[:2] {
		t.Run(rt.name, func(t *testing.T) {
			client := &flushClient{}
			rt.body = strings.Replace(rt.body, "gpt-5.5", "queued", 1)
			flushes := flushGateway(t, rt, nil, client, nil, nil, nil, func(srv *Server) {
				srv.handlers.registry.RegisterProvider("queued", &queuedStream{scriptedChatProvider{id: "queued"}}, []string{"queued"})
			})
			if text := client.text(); flushes > 10 || !strings.Contains(text, flushWord(99)) || !strings.Contains(text, "[DONE]") {
				t.Errorf("%d flushes for 100 chunks that were there: %s", flushes, text)
			}
		})
	}
}

// endlessStream is a provider that is always faster than the client.
type endlessStream struct{ scriptedChatProvider }

func (*endlessStream) StreamChatCompletion(ctx context.Context, _ *models.ChatCompletionRequest) (<-chan models.StreamChunk, <-chan error) {
	chunks := make(chan models.StreamChunk, 1000)
	go func() {
		defer close(chunks)
		for i := 0; ctx.Err() == nil; i++ {
			text := flushWord(i)
			select {
			case chunks <- models.StreamChunk{ID: "c", Model: "endless", Choices: []models.StreamChoice{{Delta: models.Delta{Content: &text}}}}:
			case <-ctx.Done():
			}
		}
	}()
	return chunks, nil
}

// A time limit that ends a stream in full flow does not leave the last text behind.
func TestATimeLimitSendsTheTextBeforeTheWorkAtTheEnd(t *testing.T) {
	for i, rt := range flushRoutes() {
		if i >= 4 && rt.name != "responses over messages" {
			continue // the provider's own form
		}
		t.Run(rt.name, func(t *testing.T) {
			model := strings.NewReplacer("gpt-5.5", "endless", "claude-sonnet-5-5", "endless")
			rt.path, rt.body = model.Replace(rt.path), model.Replace(rt.body)
			client := &flushClient{}
			plugin := &endWaits{client: client}
			flushGateway(t, rt, map[string]string{"x-agentcc-timeout": "500ms"}, client, nil, []pipeline.Plugin{plugin}, nil, func(srv *Server) {
				srv.handlers.registry.RegisterProvider("endless", &endlessStream{scriptedChatProvider{id: "endless"}}, []string{"endless"})
			})
			if !plugin.ran.Load() || plugin.late.Load() {
				t.Error("the client has not got the text when the work at the end starts")
			}
			if text := client.text(); !strings.Contains(text[max(0, len(text)-1000):], "timeout") {
				t.Errorf("the stream did not end with its time limit: %s", text[max(0, len(text)-1000):])
			}
		})
	}
}

// endCharge is a plugin after the answer that keeps the tokens the call is charged for.
type endCharge struct{ tokens atomic.Int64 }

func (*endCharge) Name() string  { return "end-charge" }
func (*endCharge) Priority() int { return 900 }
func (*endCharge) ProcessRequest(context.Context, *models.RequestContext) pipeline.PluginResult {
	return pipeline.ResultContinue()
}
func (p *endCharge) ProcessResponse(_ context.Context, rc *models.RequestContext) pipeline.PluginResult {
	if rc.Response != nil && rc.Response.Usage != nil {
		p.tokens.Store(int64(rc.Response.Usage.CompletionTokens))
	}
	return pipeline.ResultContinue()
}

// A client that leaves ends its stream at once, and pays for the text up to there: in a
// pause of the provider's, and in the middle of events that came together.
func TestAStreamEndsWithItsClient(t *testing.T) {
	for _, rt := range flushRoutes() {
		if rt.name == "a run of an assistant" {
			continue // it is charged from its own report
		}
		for _, burst := range []bool{false, true} {
			t.Run(fmt.Sprintf("%s/burst=%v", rt.name, burst), func(t *testing.T) {
				client := &flushClient{ended: make(chan struct{})}
				if burst {
					client.refuses = flushWord(50)
				}
				var left time.Time
				charge := &endCharge{}
				flushGateway(t, rt, nil, client, func(write func(string)) string {
					if left = time.Now(); burst {
						return rt.start + rt.texts(0, 200)
					}
					write(rt.start + rt.texts(0, 50))
					if !client.gets(49) {
						t.Error("the client has not got the text")
					}
					left = time.Now()
					client.leave()
					return ""
				}, []pipeline.Plugin{charge}, nil)
				<-client.ended
				if took := time.Since(left); took > 3*time.Second {
					t.Errorf("the provider's stream ended %v after the client had left", took)
				}
				// Four letters are a token. What fails to leave is counted too, as it came.
				got, want := charge.tokens.Load(), int64(len(rt.words(0, 50))+3)/4
				if burst {
					want = int64(len(rt.words(0, 51))+3) / 4
				}
				if queued := burst && strings.Contains(rt.name, " over "); got < want || got > want && !queued {
					t.Errorf("charged for %d tokens, want %d", got, want)
				}
			})
		}
	}
}

// What came before an error of the provider's does not wait with the error for the charge.
func TestTextBeforeAPassedOnErrorDoesNotWaitWithIt(t *testing.T) {
	w := httptest.NewRecorder()
	seen := &seenAtFlush{ResponseRecorder: w}
	errs := &passedOnErrors{ResponseWriter: w, flusher: seen}
	defer errs.ended()
	out := streaming.NewFlusher(errs, streaming.Stream{})
	for _, event := range []string{"one ", "two "} {
		fmt.Fprint(errs, event)
		out.Sent(1)
	}
	errs.failed()
	fmt.Fprint(errs, "error")
	if seen.text != "one two " {
		t.Errorf("the client has %q while the error waits", seen.text)
	}
}

type seenAtFlush struct {
	*httptest.ResponseRecorder
	text string
}

func (s *seenAtFlush) Flush() { s.text = s.Body.String() }
