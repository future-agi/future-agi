package server

import (
	"bytes"
	"context"
	"errors"
	"fmt"
	"io"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync/atomic"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/routing"
	"github.com/futureagi/agentcc-gateway/internal/translation"
)

// The one call a half-open circuit admits decides what the circuit does next.
// The routes that stream a completion from a provider, and a Messages request that
// goes out as written through a failover, report how the stream ended: a success closes the circuit, a failure or the gateway's own
// timeout opens it again, and a caller that leaves gives the place to the next
// call. A route that reported nothing would hold the place, and the circuit
// would refuse every call until a restart.
func TestStreamSettlesItsHalfOpenProbe(t *testing.T) {
	surfaces := []struct{ name, path, input string }{
		{"chat", "/v1/chat/completions", `"messages":[{"role":"user","content":"hi"}]`},
		{"completions", "/v1/completions", `"prompt":"hi"`},
		{"messages", "/v1/messages", `"max_tokens":5,"messages":[{"role":"user","content":"hi"}]`},
		{"messages as written", "/v1/messages", `"max_tokens":5,"thinking":{"type":"adaptive"},"messages":[{"role":"user","content":"hi"}]`},
	}
	for _, surface := range surfaces {
		native := surface.name == "messages as written"
		for _, routed := range []bool{false, true} {
			if native && !routed {
				continue // one pass-through call counts for no circuit
			}
			if routed && surface.name == "completions" {
				continue // a completions stream has no routed targets
			}
			for _, end := range []string{"success", "failure", "timeout", "caller left"} {
				t.Run(fmt.Sprintf("%s/routed=%t/%s", surface.name, routed, end), func(t *testing.T) {
					t.Parallel()
					var mode atomic.Value
					mode.Store(end)
					started := make(chan struct{}) // the caller has the stream's headers
					upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
						how := mode.Load()
						if how == "success" && native {
							w.Header().Set("Content-Type", "text/event-stream")
							fmt.Fprint(w, chainAnswer("m", true))
							return
						}
						if how == "success" {
							writeProbeResponse(w, true, "ok")
							return
						}
						w.Header().Set("Content-Type", "text/event-stream")
						if native {
							begun, _, _ := strings.Cut(chainAnswer("m", true), "event: message_delta")
							fmt.Fprint(w, begun)
						} else {
							fmt.Fprint(w, "data: {\"id\":\"s\",\"object\":\"chat.completion.chunk\",\"model\":\"m\",\"choices\":[{\"index\":0,\"delta\":{\"content\":\"a\"},\"finish_reason\":null}]}\n\n")
						}
						w.(http.Flusher).Flush()
						if how == "failure" {
							<-started
							panic(http.ErrAbortHandler) // the connection breaks in the middle
						}
						<-r.Context().Done()
					}))
					t.Cleanup(upstream.Close)

					cfg := config.DefaultConfig()
					format := "openai"
					if native {
						format = "anthropic"
					}
					cfg.Providers = map[string]config.ProviderConfig{"p": {BaseURL: upstream.URL, APIFormat: format, Models: []string{"m"}}}
					cfg.Routing.CircuitBreaker = config.CircuitBreakerConfig{Enabled: true, GateDirectCalls: true, HalfOpenMaxProbes: 1, FailureThreshold: 1, SuccessThreshold: 1, Cooldown: 50 * time.Millisecond}
					if routed {
						cfg.Providers["spare"] = cfg.Providers["p"]
						cfg.Routing.DefaultStrategy = "least-latency" // p, the first listed, while neither has served
						cfg.Routing.Targets = map[string][]config.RoutingTargetConfig{"m": {{Provider: "p", Weight: 1}, {Provider: "spare", Weight: 1}}}
						cfg.Routing.Failover = config.FailoverConfig{Enabled: true, MaxAttempts: 1}
					}
					if end == "timeout" {
						cfg.Server.DefaultRequestTimeout = 300 * time.Millisecond
					}
					srv, gateway := adaptiveServer(t, cfg)
					breakers := srv.handlers.healthMonitor.CircuitBreakerRegistry()
					circuit := breakers.Get("p")
					openReconciliationBreaker(t, circuit)
					if routed {
						openReconciliationBreaker(t, breakers.Get(routing.BreakerKey("p", "m", "")))
					}
					time.Sleep(60 * time.Millisecond) // the cooldown

					send := func(probe, leave bool) int {
						body := fmt.Sprintf(`{"model":"m","stream":true,%s}`, surface.input)
						req, err := http.NewRequest(http.MethodPost, gateway.URL+surface.path, strings.NewReader(body))
						if err != nil {
							t.Fatal(err)
						}
						req.Header.Set("Content-Type", "application/json")
						resp, err := gateway.Client().Do(req)
						if err != nil {
							t.Fatal(err)
						}
						defer resp.Body.Close()
						if probe {
							close(started)
						}
						if !leave {
							_, _ = io.Copy(io.Discard, resp.Body)
						}
						return resp.StatusCode
					}
					if got := send(true, end == "caller left"); got != http.StatusOK {
						t.Fatalf("probe = %d, want 200", got)
					}
					switch end {
					case "success":
						if got := circuit.State(); got != routing.StateClosed {
							t.Fatalf("circuit = %v after a good stream, want closed", got)
						}
					case "failure", "timeout":
						if got := circuit.State(); got != routing.StateOpen {
							t.Fatalf("circuit = %v after a %s, want open", got, end)
						}
					case "caller left":
						mode.Store("success")
						// The gateway sees that the caller left a moment later.
						deadline := time.Now().Add(3 * time.Second)
						for circuit.State() != routing.StateClosed {
							if time.Now().After(deadline) {
								t.Fatalf("circuit = %v, want closed: the caller that left still holds the probe", circuit.State())
							}
							send(false, false)
							time.Sleep(10 * time.Millisecond)
						}
					}
				})
			}
		}
	}
}

// halfOpenServer is a gateway whose targets for model m are the servers in
// order, with every circuit of theirs half-open.
func halfOpenServer(t *testing.T, servers ...*httptest.Server) (*httptest.Server, func(provider string) routing.CircuitState) {
	t.Helper()
	cfg := config.DefaultConfig()
	cfg.Providers = map[string]config.ProviderConfig{}
	cfg.Routing.DefaultStrategy = "least-latency" // the first listed, while none has served
	cfg.Routing.Failover = config.FailoverConfig{Enabled: true, MaxAttempts: len(servers), OnStatusCodes: []int{500}}
	cfg.Routing.CircuitBreaker = config.CircuitBreakerConfig{Enabled: true, GateDirectCalls: true, HalfOpenMaxProbes: 1, FailureThreshold: 1, SuccessThreshold: 1, Cooldown: 50 * time.Millisecond}
	targets := make([]config.RoutingTargetConfig, len(servers))
	for i, server := range servers {
		name := fmt.Sprintf("p%d", i)
		cfg.Providers[name] = config.ProviderConfig{BaseURL: server.URL, APIFormat: "openai", Models: []string{"m"}}
		targets[i] = config.RoutingTargetConfig{Provider: name, Weight: 1}
	}
	cfg.Routing.Targets = map[string][]config.RoutingTargetConfig{"m": targets}
	srv, gateway := adaptiveServer(t, cfg)
	breakers := srv.handlers.healthMonitor.CircuitBreakerRegistry()
	for name := range cfg.Providers {
		openReconciliationBreaker(t, breakers.Get(name))
		openReconciliationBreaker(t, breakers.Get(routing.BreakerKey(name, "m", "")))
	}
	time.Sleep(60 * time.Millisecond) // the cooldown
	return gateway, func(provider string) routing.CircuitState { return breakers.Get(provider).State() }
}

func messagesStreamRequest(ctx context.Context) *http.Request {
	req := httptest.NewRequestWithContext(ctx, http.MethodPost, "/v1/messages",
		strings.NewReader(`{"model":"m","stream":true,"max_tokens":5,"messages":[{"role":"user","content":"hi"}]}`))
	req.Header.Set("Content-Type", "application/json")
	return req
}

// Each target the stream tried settles its own place: the first one failed
// before the stream started, the second one served it.
func TestStreamFailoverSettlesBothProbes(t *testing.T) {
	var badCalls atomic.Int32
	bad := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Method == http.MethodPost { // not the model list the gateway reads at its start
			badCalls.Add(1)
		}
		w.WriteHeader(http.StatusInternalServerError)
	}))
	t.Cleanup(bad.Close)
	good := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) { writeProbeResponse(w, true, "ok") }))
	t.Cleanup(good.Close)
	gateway, state := halfOpenServer(t, bad, good)
	answer := httptest.NewRecorder()
	gateway.Config.Handler.ServeHTTP(answer, messagesStreamRequest(context.Background()))
	if answer.Code != http.StatusOK || badCalls.Load() != 1 {
		t.Fatalf("status = %d after %d calls to the first target, want 200 after 1", answer.Code, badCalls.Load())
	}
	if first, second := state("p0"), state("p1"); first != routing.StateOpen || second != routing.StateClosed {
		t.Fatalf("circuits = %v, %v; want open for the target that failed and closed for the one that served", first, second)
	}
}

// leavesOnMessageStop is a caller that has gone by the time the gateway's write
// of message_stop returns.
type leavesOnMessageStop struct {
	*httptest.ResponseRecorder
	leave context.CancelFunc
	left  bool
}

func (w *leavesOnMessageStop) Write(b []byte) (int, error) {
	if bytes.Contains(b, []byte("event: message_stop")) {
		w.left = true
		w.leave()
	}
	return w.ResponseRecorder.Write(b)
}

// A caller that closes on message_stop has a whole answer, so the stream is the
// provider's success, although the gateway is still finishing the request.
func TestMessagesStreamCountsWhenTheCallerClosesOnMessageStop(t *testing.T) {
	good := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) { writeProbeResponse(w, true, "ok") }))
	t.Cleanup(good.Close)
	gateway, state := halfOpenServer(t, good, good)
	ctx, leave := context.WithCancel(context.Background())
	defer leave()
	caller := &leavesOnMessageStop{ResponseRecorder: httptest.NewRecorder(), leave: leave}
	gateway.Config.Handler.ServeHTTP(caller, messagesStreamRequest(ctx))
	if !caller.left {
		t.Fatalf("fixture: no message_stop in %d %s", caller.Code, caller.Body)
	}
	if got := state("p0"); got != routing.StateClosed {
		t.Fatalf("circuit = %v, want closed", got)
	}
}

type brokenStreamTranslator struct{ translation.InboundTranslator }

func (brokenStreamTranslator) StreamEventsFromCanonical(context.Context, *models.RequestContext, <-chan models.StreamChunk) (<-chan []byte, <-chan error) {
	events, errs := make(chan []byte), make(chan error, 1)
	errs <- errors.New("cannot translate")
	close(events)
	close(errs)
	return events, errs
}

// The provider failed and the gateway's translation failed too: the provider's
// error, still queued, is the call's outcome. The handler reads the two in any
// order, so the case runs many times.
func TestMessagesStreamCountsAProviderErrorBehindATranslatorFailure(t *testing.T) {
	anthropic, _ := translation.InboundFor("anthropic")
	for range 100 {
		h, p := reconciliationHandler(t)
		text := "a"
		p.stream = func(context.Context) (<-chan models.StreamChunk, <-chan error) {
			chunks, errs := make(chan models.StreamChunk, 1), make(chan error, 1)
			chunks <- models.StreamChunk{ID: "s", Model: "m", Choices: []models.StreamChoice{{Delta: models.Delta{Content: &text}}}}
			errs <- &models.APIError{Status: http.StatusInternalServerError, Type: models.ErrTypeUpstream, Message: "broken"}
			close(chunks)
			return chunks, errs
		}
		h.handleAnthropicStreamViaCanonical(context.Background(), httptest.NewRecorder(), reconciliationRC(t), p,
			brokenStreamTranslator{anthropic}, &models.ChatCompletionRequest{Model: "m", Stream: true})
		if got := h.healthMonitor.CircuitBreakerRegistry().Get("p").State(); got == routing.StateClosed {
			t.Fatal("circuit = closed, want the provider's error counted")
		}
	}
}
