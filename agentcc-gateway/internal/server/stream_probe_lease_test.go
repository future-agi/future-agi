package server

import (
	"fmt"
	"io"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync/atomic"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/routing"
)

// The one call a half-open circuit admits decides what the circuit does next.
// Every route that streams from a provider reports how its stream ended: a
// success closes the circuit, a failure opens it again, and a caller that
// leaves gives the place to the next call. A route that reported nothing would
// hold the place, and the circuit would refuse every call until a restart.
func TestStreamSettlesItsHalfOpenProbe(t *testing.T) {
	surfaces := []struct{ name, path, input string }{
		{"chat", "/v1/chat/completions", `"messages":[{"role":"user","content":"hi"}]`},
		{"completions", "/v1/completions", `"prompt":"hi"`},
		{"messages", "/v1/messages", `"max_tokens":5,"messages":[{"role":"user","content":"hi"}]`},
	}
	for _, surface := range surfaces {
		for _, failover := range []bool{false, true} {
			if failover && surface.name == "completions" {
				continue // a completions stream has no failover
			}
			for _, end := range []string{"success", "failure", "caller left"} {
				t.Run(fmt.Sprintf("%s/failover=%t/%s", surface.name, failover, end), func(t *testing.T) {
					t.Parallel()
					var mode atomic.Value
					mode.Store(end)
					started := make(chan struct{}) // the caller has the stream's headers
					upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
						how := mode.Load()
						if how == "success" {
							writeProbeResponse(w, true, "ok")
							return
						}
						w.Header().Set("Content-Type", "text/event-stream")
						fmt.Fprint(w, "data: {\"id\":\"s\",\"object\":\"chat.completion.chunk\",\"model\":\"m\",\"choices\":[{\"index\":0,\"delta\":{\"content\":\"a\"},\"finish_reason\":null}]}\n\n")
						w.(http.Flusher).Flush()
						if how == "failure" {
							<-started
							panic(http.ErrAbortHandler) // the connection breaks in the middle
						}
						<-r.Context().Done()
					}))
					t.Cleanup(upstream.Close)

					cfg := config.DefaultConfig()
					cfg.Providers = map[string]config.ProviderConfig{"p": {BaseURL: upstream.URL, APIFormat: "openai", Models: []string{"m"}}}
					cfg.Routing.CircuitBreaker = config.CircuitBreakerConfig{Enabled: true, GateDirectCalls: true, HalfOpenMaxProbes: 1, FailureThreshold: 1, SuccessThreshold: 1, Cooldown: 50 * time.Millisecond}
					if failover {
						cfg.Providers["spare"] = cfg.Providers["p"]
						cfg.Routing.DefaultStrategy = "least-latency" // p, the first listed, while neither has served
						cfg.Routing.Targets = map[string][]config.RoutingTargetConfig{"m": {{Provider: "p", Weight: 1}, {Provider: "spare", Weight: 1}}}
						cfg.Routing.Failover = config.FailoverConfig{Enabled: true, MaxAttempts: 1}
					}
					srv, gateway := adaptiveServer(t, cfg)
					breakers := srv.handlers.healthMonitor.CircuitBreakerRegistry()
					circuit := breakers.Get("p")
					openReconciliationBreaker(t, circuit)
					if failover {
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
					case "failure":
						if got := circuit.State(); got != routing.StateOpen {
							t.Fatalf("circuit = %v after a broken stream, want open", got)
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
