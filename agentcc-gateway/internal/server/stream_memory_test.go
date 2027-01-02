package server

import (
	"context"
	"fmt"
	"go/ast"
	"go/parser"
	"go/token"
	"io"
	"io/fs"
	"net/http"
	"net/http/httptest"
	"path/filepath"
	"strings"
	"sync/atomic"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/answer"
	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
	"github.com/futureagi/agentcc-gateway/internal/providers"
	"github.com/futureagi/agentcc-gateway/internal/routing"
)

// A large event waits for memory, longer than a provider may be silent, and then its stream
// goes on. That says nothing about the provider. A provider that is silent opens its circuit.
func TestAStreamThatWaitsForMemoryIsNoFailureOfTheProvider(t *testing.T) {
	// It also bounds the time to the first words, which a busy machine needs some of.
	const timeLimit = time.Second
	var hangs atomic.Bool
	chunk := func(text string) string {
		return fmt.Sprintf(`data: {"id":"c","object":"chat.completion.chunk","model":"primary","choices":[{"index":0,"delta":{"content":%q}}]}`+"\n\n", text)
	}
	upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		_, _ = io.Copy(io.Discard, r.Body)
		w.Header().Set("Content-Type", "text/event-stream")
		_, _ = io.WriteString(w, chunk("first"))
		w.(http.Flusher).Flush()
		if hangs.Load() {
			<-r.Context().Done()
			return
		}
		_, _ = io.WriteString(w, chunk(largeAnswer)+chunk("last")+`data: {"id":"c","object":"chat.completion.chunk","model":"primary","choices":[{"index":0,"delta":{},"finish_reason":"stop"}]}`+"\n\ndata: [DONE]\n\n")
	}))
	t.Cleanup(upstream.Close)
	cfg := probeConfig(upstream.URL)
	cfg.Routing.CircuitBreaker.FailureThreshold = 2
	cfg.Server.DefaultRequestTimeout = timeLimit
	srv, _ := newProbeServer(t, cfg, nil)
	memory := answer.NewMemory(1)
	gateway := httptest.NewServer(answersTakeMemory(memory)(srv.httpServer.Handler))
	t.Cleanup(gateway.Close)
	circuit := srv.handlers.healthMonitor.CircuitBreakerRegistry().Get("probe")
	// The client of probeRequest gives up after 3 s, which is short for these waits.
	client := &http.Client{Timeout: 30 * time.Second}
	stream := func(whole bool) {
		t.Helper()
		resp, err := client.Post(gateway.URL+"/v1/chat/completions", "application/json",
			strings.NewReader(`{"model":"primary","stream":true,"messages":[{"role":"user","content":"probe"}]}`))
		if err != nil {
			t.Fatal(err)
		}
		defer resp.Body.Close()
		text, err := io.ReadAll(resp.Body)
		if err != nil {
			t.Fatal(err)
		}
		status, body := resp.StatusCode, string(text)
		if status != http.StatusOK || !strings.Contains(body, "first") || strings.Contains(body, "last") != whole || strings.Contains(body, "gateway_timeout") == whole {
			t.Fatalf("whole %t: status %d and %.200s … %s", whole, status, body, body[max(len(body)-200, 0):])
		}
	}
	for range 2 {
		free, start := fillTexts(t, memory), time.Now()
		time.AfterFunc(3*timeLimit, free)
		if stream(true); time.Since(start) < 3*timeLimit {
			t.Fatal("the stream did not wait")
		}
	}
	if got := srv.handlers.healthMonitor.GetHealth("probe"); circuit.State() != routing.StateClosed || got.ErrorCount != 0 {
		t.Errorf("the circuit is %v after %d errors of the provider", circuit.State(), got.ErrorCount)
	} else if got.LatencyEWMAMs >= timeLimit.Milliseconds() {
		t.Errorf("the wait counts as time of the provider: %d ms", got.LatencyEWMAMs)
	}
	fillTexts(t, memory)() // nothing is held
	fillWork(t, memory)()
	hangs.Store(true)
	for range 2 {
		stream(false)
	}
	waitProbeState(t, circuit, routing.StateOpen)
}

// An answer whose first words are in a large event waits for memory before it has begun. It
// goes on then: no limit for its begin counts that time, and no other call is made. When the
// time for the whole call ends first, the provider has not failed.
func TestAnAnswerThatBeginsWithALargeEventWaitsForMemory(t *testing.T) {
	const timeLimit = 300 * time.Millisecond
	chunk := func(delta string) string {
		return `data: {"id":"c","object":"chat.completion.chunk","model":"primary","choices":[{"index":0,"delta":` + delta + `}]}` + "\n\n"
	}
	for name, tc := range map[string]struct {
		set   func(cfg *config.Config)
		cut   bool
		path  string
		short bool // the wait ends before the limit, and the event arrives after it
	}{
		"limit of the request": {set: func(cfg *config.Config) { cfg.Server.DefaultRequestTimeout = timeLimit }},
		"limit of the model": {set: func(cfg *config.Config) {
			cfg.Routing.ModelTimeouts = map[string]time.Duration{"primary": timeLimit}
		}},
		"limit of the model, after a short wait": {short: true, set: func(cfg *config.Config) {
			cfg.Routing.ModelTimeouts = map[string]time.Duration{"primary": timeLimit}
		}},
		"limit of the provider": {set: func(cfg *config.Config) {
			p := cfg.Providers["probe"]
			p.DefaultTimeout = timeLimit
			cfg.Providers["probe"] = p
		}},
		"limit of the whole call":                  {cut: true, set: func(cfg *config.Config) { cfg.Server.MaxRequestTimeout = timeLimit }},
		"limit of the request, on /v1/completions": {path: "/v1/completions", set: func(cfg *config.Config) { cfg.Server.DefaultRequestTimeout = timeLimit }},
		"limit of the model, on /v1/completions": {path: "/v1/completions", set: func(cfg *config.Config) {
			cfg.Routing.ModelTimeouts = map[string]time.Duration{"primary": timeLimit}
		}},
		"limit of the whole call, on /v1/completions": {cut: true, path: "/v1/completions", set: func(cfg *config.Config) { cfg.Server.MaxRequestTimeout = timeLimit }},
		"limit of the whole call, in Google's format": {cut: true, path: "/v1beta/models/primary:streamGenerateContent?alt=sse", set: func(cfg *config.Config) { cfg.Server.MaxRequestTimeout = timeLimit }},
	} {
		t.Run(name, func(t *testing.T) {
			var calls atomic.Int32
			upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				_, _ = io.Copy(io.Discard, r.Body)
				if r.Method != http.MethodPost {
					return
				}
				calls.Add(1)
				w.Header().Set("Content-Type", "text/event-stream")
				_, _ = io.WriteString(w, chunk(`{"role":"assistant"}`))
				w.(http.Flusher).Flush()
				large := chunk(fmt.Sprintf(`{"content":%q}`, largeAnswer))
				_, _ = io.WriteString(w, large[:len(large)-100])
				w.(http.Flusher).Flush()
				if tc.short {
					time.Sleep(timeLimit * 4 / 3)
				}
				_, _ = io.WriteString(w, large[len(large)-100:]+chunk(`{"content":"last"}`)+
					`data: {"id":"c","object":"chat.completion.chunk","model":"primary","choices":[{"index":0,"delta":{},"finish_reason":"stop"}]}`+"\n\ndata: [DONE]\n\n")
			}))
			t.Cleanup(upstream.Close)
			cfg := probeConfig(upstream.URL)
			p := cfg.Providers["probe"]
			p.Models = []string{"primary", "other"}
			cfg.Providers["probe"] = p
			cfg.Routing.ModelFallbacks = map[string][]string{"primary": {"other"}}
			tc.set(cfg)
			srv, _ := newProbeServer(t, cfg, nil)
			health := routing.NewModelHealth()
			srv.handlers.SetInjectedDeps(InjectedDeps{ModelHealth: health})
			memory := answer.NewMemory(1)
			gateway := httptest.NewServer(answersTakeMemory(memory)(srv.httpServer.Handler))
			t.Cleanup(gateway.Close)
			free := fillTexts(t, memory)
			wait := 3 * timeLimit
			if tc.short {
				wait = timeLimit * 9 / 10
			}
			time.AfterFunc(wait, free)
			path, call := "/v1/chat/completions", `{"model":"primary","stream":true,"messages":[{"role":"user","content":"hi"}]}`
			begin := "assistant"
			switch tc.path {
			case "":
			case "/v1/completions":
				path, call, begin = tc.path, `{"model":"primary","stream":true,"prompt":"hi"}`, "text_completion"
			default:
				path, call = tc.path, `{"contents":[{"role":"user","parts":[{"text":"hi"}]}]}`
			}
			req, _ := http.NewRequest(http.MethodPost, gateway.URL+path, strings.NewReader(call))
			req.Header.Set("Content-Type", "application/json")
			start := time.Now()
			resp, err := http.DefaultClient.Do(req)
			if err != nil {
				t.Fatal(err)
			}
			defer resp.Body.Close()
			body, _ := io.ReadAll(resp.Body)
			took := time.Since(start)
			if tc.cut {
				if resp.StatusCode != http.StatusGatewayTimeout || took >= wait {
					t.Errorf("status %d after %v: %.300s", resp.StatusCode, took, body)
				}
			} else if resp.StatusCode != http.StatusOK || !strings.Contains(string(body), "last") || !strings.Contains(string(body), begin) || took < wait {
				t.Errorf("status %d after %v: %.300s", resp.StatusCode, took, body)
			}
			if n := calls.Load(); n != 1 {
				t.Errorf("%d calls of the provider", n)
			}
			got := srv.handlers.healthMonitor.GetHealth("probe")
			if state := srv.handlers.healthMonitor.CircuitBreakerRegistry().Get("probe").State(); state != routing.StateClosed || got.ErrorCount != 0 {
				t.Errorf("the circuit is %v after %d errors of the provider", state, got.ErrorCount)
			}
			if snap := health.Snapshot("probe", "primary"); tc.cut && snap.N != 0 {
				t.Errorf("the model has %+v", snap)
			}
			if got.LatencyEWMAMs >= timeLimit.Milliseconds() {
				t.Errorf("the wait counts as time of the provider: %d ms", got.LatencyEWMAMs)
			}
			free()
			fillTexts(t, memory)()
			fillWork(t, memory)()
		})
	}
}

// endsWithoutAWord sends the role of an answer and then nothing, also no error when its call
// ends: whoever waits for it hears of the end first. With paused, the gateway lets it wait.
type endsWithoutAWord struct {
	providers.Provider
	paused bool
}

func (p *endsWithoutAWord) StreamChatCompletion(ctx context.Context, _ *models.ChatCompletionRequest) (<-chan models.StreamChunk, <-chan error) {
	chunks, errs := make(chan models.StreamChunk, 1), make(chan error, 1)
	chunks <- models.StreamChunk{Choices: []models.StreamChoice{{Delta: models.Delta{Role: "assistant"}}}}
	if p.paused {
		context.AfterFunc(ctx, models.StreamPaused(ctx))
	}
	return chunks, errs
}

// errorProbe keeps the error of the last request.
type errorProbe struct {
	runIDProbe
	last atomic.Value
}

func (p *errorProbe) ProcessResponse(_ context.Context, rc *models.RequestContext) pipeline.PluginResult {
	if n := len(rc.Errors); n > 0 {
		p.last.Store(rc.Errors[n-1])
	}
	return pipeline.ResultContinue()
}

// A call on /v1/completions whose time ends before the model's first word is a failure of a
// provider that is silent, and none of one whose stream the gateway lets wait for memory.
// Its error says so to every reader that asks whose failure it was.
func TestACompletionThatEndsWhileItWaitsForMemoryIsNoFailureOfTheProvider(t *testing.T) {
	for _, paused := range []bool{true, false} {
		t.Run(fmt.Sprintf("paused %t", paused), func(t *testing.T) {
			cfg := probeConfig("http://127.0.0.1:1")
			cfg.Server.MaxRequestTimeout = 100 * time.Millisecond
			registry, err := providers.NewRegistry(cfg)
			if err != nil {
				t.Fatal(err)
			}
			t.Cleanup(func() { registry.Close() })
			p, ok := registry.GetProvider("probe")
			if !ok {
				t.Fatal("no provider")
			}
			registry.RegisterProvider("probe", &endsWithoutAWord{p, paused}, []string{"primary"})
			probe := &errorProbe{}
			srv := New(cfg, "", registry, pipeline.NewEngine(probe), nil, nil, nil, nil, testModelDBPtr(), nil, nil)
			releaseTestServer(t, srv)
			srv.ready.Store(true)
			r := httptest.NewRequest(http.MethodPost, "/v1/completions", strings.NewReader(`{"model":"primary","stream":true,"prompt":"hi"}`))
			r.Header.Set("Content-Type", "application/json")
			w := httptest.NewRecorder()
			if srv.httpServer.Handler.ServeHTTP(w, r); w.Code != http.StatusGatewayTimeout {
				t.Errorf("status %d, want 504", w.Code)
			}
			if err, _ := probe.last.Load().(error); err == nil || models.NotTheProviders(err) != paused {
				t.Errorf("the error of the call: %+v", err)
			}
			want := routing.StateOpen
			if paused {
				want = routing.StateClosed
			}
			if got := srv.handlers.healthMonitor.CircuitBreakerRegistry().Get("probe").State(); got != want {
				t.Errorf("the circuit of the provider is %v, want %v", got, want)
			}
		})
	}
}

// A stream whose time ends while it waits for memory says nothing about the schema that the
// gateway added to its request: the next one goes out with it.
func TestAWaitForMemoryBeforeTheFirstWordsKeepsTheSchema(t *testing.T) {
	for _, client := range []string{"Messages", "GenAI"} {
		t.Run(client, func(t *testing.T) {
			event := `data: {"id":"c","object":"chat.completion.chunk","model":"m","choices":[{"index":0,"delta":{"role":"assistant","content":%q}}]}` + "\n\n"
			upstream := newSchemaServer(t, chatAnswer, chatStream, func(w http.ResponseWriter, _ bool) bool {
				w.Header().Set("Content-Type", "text/event-stream")
				_, _ = fmt.Fprintf(w, event, "")
				w.(http.Flusher).Flush()
				_, _ = fmt.Fprintf(w, event, largeAnswer)
				_, _ = io.WriteString(w, chatStream)
				return true
			})
			memory := answer.NewMemory(1)
			gateway := answersTakeMemory(memory)(gatewayTo(t, upstream, "gpt-4o", nil).httpServer.Handler)
			path, body := citiesFor(client, "gpt-4o", "where?", true)
			ask := func(want int) {
				t.Helper()
				req, w := bridgeRequest(path, body), httptest.NewRecorder()
				req.Header.Set("x-agentcc-timeout", "300ms")
				if gateway.ServeHTTP(w, req); w.Code != want {
					t.Fatalf("status %d: %.300s", w.Code, w.Body)
				}
				upstream.wantCalls(t, true)
			}
			free := fillTexts(t, memory)
			ask(http.StatusGatewayTimeout)
			free()
			ask(http.StatusOK)
		})
	}
}

// The error of a stream that a limit cuts says whether it waited for memory then, for every
// reader that asks whose failure it was, like the account of a pool.
func TestAStreamCutWhileItWaitsForMemoryIsNoFailureOfTheProvider(t *testing.T) {
	for _, waits := range []bool{true, false} {
		hard, end := context.WithTimeout(t.Context(), 20*time.Millisecond)
		ctx, cancel := models.WithStreamLimit(hard, time.Minute)
		if waits {
			goOn := models.StreamPaused(ctx)
			time.AfterFunc(40*time.Millisecond, goOn)
		}
		<-ctx.Done()
		time.Sleep(40 * time.Millisecond)
		if cut := streamCutError(ctx, &models.RequestContext{}); models.NotTheProviders(cut) != waits {
			t.Errorf("waits %t: %+v", waits, cut)
		}
		cancel()
		end()
	}
}

// A caller that leaves while its stream waits for memory pays what it pays when the
// provider sends nothing at that point, and the stream ends then.
func TestAStreamThatWaitsForMemoryEndsWithItsCaller(t *testing.T) {
	for _, route := range []streamRoute{chatRoute, translatedRoute, nativeRoute, responsesRoute, claudeChatRoute, geminiChatRoute, geminiMessagesRoute, completionsRoute} {
		t.Run(route.name, func(t *testing.T) {
			charge := func(end upstreamEnd) *models.Usage {
				memory := answer.NewMemory(1)
				free := fillTexts(t, memory)
				capture := &capturePlugin{}
				upstream, _ := streamingUpstream(t, end)
				srv := streamingServer(t, upstream.URL, capture)
				gateway := httptest.NewServer(answersTakeMemory(memory)(srv.httpServer.Handler))
				defer gateway.Close()
				ctx, leave := context.WithCancel(t.Context())
				defer leave()
				resp, err := http.DefaultClient.Do(streamRequest(t, gateway.URL, route, nil).WithContext(ctx))
				if err != nil {
					t.Fatal(err)
				}
				defer resp.Body.Close()
				var got strings.Builder
				for buf := make([]byte, 4096); !strings.Contains(got.String(), "hi") && !strings.Contains(got.String(), "hello there"); {
					n, err := resp.Body.Read(buf)
					got.Write(buf[:n])
					if err != nil {
						t.Fatalf("the stream ended before its first words: %v\n%s", err, got.String())
					}
				}
				time.Sleep(50 * time.Millisecond) // the large event begins to wait
				leave()
				for end := time.Now().Add(5 * time.Second); capture.runs.Load() == 0; time.Sleep(5 * time.Millisecond) {
					if time.Now().After(end) {
						t.Fatal("the request did not end after its caller had left")
					}
				}
				free()
				fillTexts(t, memory)()
				fillWork(t, memory)()
				return capture.usage.Load()
			}
			silent, waits := charge(upstreamStalls), charge(upstreamSendsALargeEvent)
			if silent == nil || waits == nil || silent.PromptTokens != waits.PromptTokens || silent.CompletionTokens != waits.CompletionTokens {
				t.Errorf("a stream that waits is charged %+v, one that is silent %+v", waits, silent)
			}
		})
	}
}

// A guardrail that stops a stream ends it at once, also while its next event waits for
// memory. The call's own time goes on.
func TestAStoppedStreamDoesNotWaitForMemory(t *testing.T) {
	memory := answer.NewMemory(1)
	free := fillTexts(t, memory)
	g := newPostBlockGateway(t, postBlockSetup{staticRule: leakageCheck,
		streaming: &config.StreamingGuardrailConfig{Enabled: true, CheckInterval: 30, FailureAction: "stop"},
		upstream: func(w http.ResponseWriter, r *http.Request) {
			if body, _ := io.ReadAll(r.Body); !strings.Contains(string(body), `"stream":true`) {
				return
			}
			writeStreamedAnswer(w, r.URL.Path, "gpt-4o", []string{strings.Join(heldLeakDeltas, ""), ""}, func() {
				_, _ = io.WriteString(w, "data: "+largeAnswer)
				w.(http.Flusher).Flush()
				<-r.Context().Done()
			})
		}})
	r := httptest.NewRequest(http.MethodPost, "/v1/chat/completions", strings.NewReader(answerChatBody(true)))
	r.Header.Set("Content-Type", "application/json")
	r.Header.Set("Authorization", "Bearer "+postBlockKey)
	w, start := httptest.NewRecorder(), time.Now()
	answersTakeMemory(memory)(g.srv.httpServer.Handler).ServeHTTP(w, r)
	if took := time.Since(start); took > 2*time.Second {
		t.Errorf("the request ended after %v", took)
	}
	assertStreamEndsWithGuardrailError(t, w.Body.String(), "stream_blocked")
	free()
	fillTexts(t, memory)()
	fillWork(t, memory)()
}

// What the last event of a stream holds is free again when the request has ended.
func TestAStreamGivesBackItsLastEvent(t *testing.T) {
	upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		_, _ = io.Copy(io.Discard, r.Body)
		w.Header().Set("Content-Type", "text/event-stream")
		_, _ = io.WriteString(w, `data: {"id":"c","object":"chat.completion.chunk","model":"primary","choices":[{"index":0,"delta":{"content":"`+largeAnswer+`"},"finish_reason":"stop"}]}`+"\n\n")
	}))
	t.Cleanup(upstream.Close)
	srv, _ := newProbeServer(t, probeConfig(upstream.URL), nil)
	memory := answer.NewMemory(1)
	gateway := httptest.NewServer(answersTakeMemory(memory)(srv.httpServer.Handler))
	t.Cleanup(gateway.Close)
	for range 200 { // more than there is room for at once
		if status, body := probeRequest(t, gateway, "primary", "", true); status != http.StatusOK || len(body) < len(largeAnswer) {
			t.Fatalf("status %d, %d bytes", status, len(body))
		}
	}
	fillTexts(t, memory)()
	fillWork(t, memory)()
}

// A channel of a stream that holds more than two events needs answer.Taken, so that one
// large event at most waits there.
func TestEveryChannelOfAStreamHoldsOneLargeEvent(t *testing.T) {
	seen := 0
	for _, dir := range []string{"a2a", "accountpool", "providers", "server", "translation"} {
		err := filepath.WalkDir(filepath.Join("..", dir), func(path string, d fs.DirEntry, err error) error {
			if err != nil || d.IsDir() || !strings.HasSuffix(path, ".go") || strings.HasSuffix(path, "_test.go") {
				return err
			}
			file, err := parser.ParseFile(token.NewFileSet(), path, nil, 0)
			if err != nil {
				return err
			}
			buffered, taken := false, false
			ast.Inspect(file, func(n ast.Node) bool {
				call, ok := n.(*ast.CallExpr)
				if !ok {
					return true
				}
				if fn, ok := call.Fun.(*ast.SelectorExpr); ok && fn.Sel.Name == "Taken" {
					taken = true
				}
				if fn, ok := call.Fun.(*ast.Ident); !ok || fn.Name != "make" || len(call.Args) != 2 {
					return true
				}
				of, ok := call.Args[0].(*ast.ChanType)
				if !ok {
					return true
				}
				bytes, isBytes := of.Value.(*ast.ArrayType)
				chunk, isChunk := of.Value.(*ast.SelectorExpr)
				if isBytes && fmt.Sprint(bytes.Elt) == "byte" || isChunk && chunk.Sel.Name == "StreamChunk" {
					if size, ok := call.Args[1].(*ast.BasicLit); !ok || len(size.Value) > 1 || size.Value > "2" {
						buffered = true
					}
				}
				return true
			})
			if buffered {
				seen++
				if !taken && !strings.HasSuffix(path, "azure/over_responses.go") { // OverResponses.Stream does it
					t.Errorf("%s has a channel for many events of a stream without answer.Taken", path)
				}
			}
			return nil
		})
		if err != nil {
			t.Fatal(err)
		}
	}
	if seen < 12 {
		t.Errorf("only %d files have such a channel", seen)
	}
}
