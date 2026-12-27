package server

import (
	"context"
	"fmt"
	"io"
	"net/http"
	"net/http/httptest"
	"strconv"
	"strings"
	"sync/atomic"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/routing"
)

// slowProvider is a provider that, while stall names how, never finishes a
// call: it holds its "answer", its "stream start" or its "stream middle", or
// answers a 503 ("refusal").
type slowProvider struct {
	*httptest.Server
	stall atomic.Value // string; "" serves
	calls atomic.Int64
}

func newSlowProvider(t *testing.T) *slowProvider {
	p := &slowProvider{}
	p.stall.Store("")
	p.Server = httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Method == http.MethodGet {
			fmt.Fprint(w, `{"object":"list","data":[]}`)
			return
		}
		body, _ := io.ReadAll(r.Body)
		p.calls.Add(1)
		switch p.stall.Load() {
		case "":
			writeProbeResponse(w, strings.Contains(string(body), `"stream":true`), "ok")
			return
		case "refusal":
			w.Header().Set("Content-Type", "application/json")
			w.WriteHeader(http.StatusServiceUnavailable)
			fmt.Fprint(w, `{"error":{"message":"overloaded","type":"server_error"}}`)
			return
		case "stream middle":
			w.Header().Set("Content-Type", "text/event-stream")
			fmt.Fprint(w, "data: {\"id\":\"s\",\"object\":\"chat.completion.chunk\",\"model\":\"m\",\"choices\":[{\"index\":0,\"delta\":{\"content\":\"a\"},\"finish_reason\":null}]}\n\n")
			w.(http.Flusher).Flush()
		}
		<-r.Context().Done()
	}))
	t.Cleanup(p.Close)
	return p
}

// cutAfterDispatch sends a request with a growing time limit until one is cut
// after the provider got the call, and returns its status. A limit that passes
// sooner, on a busy machine, is another case (408).
func (p *slowProvider) cutAfterDispatch(t *testing.T, send func(limit time.Duration) int) int {
	t.Helper()
	for limit := 80 * time.Millisecond; limit < 10*time.Second; limit *= 2 {
		before := p.calls.Load()
		if status := send(limit); p.calls.Load() > before {
			return status
		}
	}
	t.Fatal("no request reached the provider")
	return 0
}

const timeLimitThreshold = 2

func timeLimitConfig(p *slowProvider) *config.Config {
	cfg := config.DefaultConfig()
	cfg.Providers = map[string]config.ProviderConfig{"p": {BaseURL: p.URL, APIFormat: "openai", Models: []string{"m", "other"}}}
	cfg.Routing.Retry = config.RetryConfig{Enabled: true, MaxRetries: 2, InitialDelay: time.Millisecond}
	cfg.Routing.CircuitBreaker = config.CircuitBreakerConfig{Enabled: true, GateDirectCalls: true, FailureThreshold: timeLimitThreshold, Cooldown: time.Hour}
	return cfg
}

func timeLimitSend(t *testing.T, gateway *httptest.Server, path, body, header, value string) int {
	t.Helper()
	req, err := http.NewRequest(http.MethodPost, gateway.URL+path, strings.NewReader(body))
	if err != nil {
		t.Fatal(err)
	}
	req.Header.Set("Content-Type", "application/json")
	if header != "" {
		req.Header.Set(header, value)
	}
	resp, err := gateway.Client().Do(req)
	if err != nil {
		t.Fatal(err)
	}
	defer resp.Body.Close()
	_, _ = io.Copy(io.Discard, resp.Body)
	return resp.StatusCode
}

// A time limit the caller set says nothing about the provider: requests it
// cuts leave the circuit closed for everyone else, record no health sample and
// start no second attempt. The gateway's own timeout for the same slow
// provider still opens the circuit, and so does a caller's limit that is
// longer than it: that provider was silent past the gateway's own timeout.
func TestCallerTimeLimitIsNotAProviderFailure(t *testing.T) {
	millis := func(d time.Duration) string { return strconv.FormatInt(d.Milliseconds(), 10) }
	surfaces := []struct{ name, path, input string }{
		{"chat", "/v1/chat/completions", `"messages":[{"role":"user","content":"hi"}]`},
		{"completions", "/v1/completions", `"prompt":"hi"`},
		{"messages", "/v1/messages", `"max_tokens":5,"messages":[{"role":"user","content":"hi"}]`},
	}
	limits := []struct {
		name, header string
		value        func(time.Duration) string
		own          time.Duration // the gateway's own timeout; 0 keeps its default, far longer
		caller       bool
	}{
		{"request-timeout", "x-agentcc-request-timeout", millis, 0, true},
		{"timeout", "x-agentcc-timeout", time.Duration.String, 0, true},
		{"deadline-ms", "x-agentcc-deadline-ms", millis, 0, true},
		{"gateway", "", nil, 80 * time.Millisecond, false},
		{"timeout longer than the gateway's", "x-agentcc-timeout", time.Duration.String, 20 * time.Millisecond, false},
	}
	for _, surface := range surfaces {
		for _, stall := range []string{"answer", "stream start", "stream middle"} {
			for _, limit := range limits {
				if surface.name != "chat" && limit.header == "x-agentcc-deadline-ms" {
					continue // only chat attempts are bounded by deadline-ms
				}
				if surface.name == "messages" && (stall != "stream middle" || !limit.caller) {
					continue // the rest of the route shares chat's stream start
				}
				t.Run(surface.name+"/"+stall+"/"+limit.name, func(t *testing.T) {
					t.Parallel()
					provider := newSlowProvider(t)
					cfg := timeLimitConfig(provider)
					cfg.Routing.Retry.OnTimeout = limit.caller
					if limit.caller {
						cfg.Routing.ModelFallbacks = map[string][]string{"m": {"other"}}
					}
					if limit.own > 0 {
						cfg.Server.DefaultRequestTimeout = limit.own
					}
					srv, gateway := adaptiveServer(t, cfg)
					body := fmt.Sprintf(`{"model":"m","stream":%t,%s}`, stall != "answer", surface.input)
					send := func(d time.Duration) int {
						value := ""
						if limit.value != nil {
							value = limit.value(d)
						}
						return timeLimitSend(t, gateway, surface.path, body, limit.header, value)
					}

					provider.stall.Store(stall)
					for i := 0; i < timeLimitThreshold; i++ {
						got := provider.cutAfterDispatch(t, send)
						// A stream whose headers were sent ends with an error event.
						if got != http.StatusGatewayTimeout && (stall != "stream middle" || got != http.StatusOK) {
							t.Fatalf("request %d cut by its time limit = %d", i+1, got)
						}
					}
					sent := provider.calls.Load()
					if !limit.caller {
						deadline := time.Now().Add(2 * time.Second)
						for srv.handlers.healthMonitor.GetHealth("p").ErrorCount == 0 && time.Now().Before(deadline) {
							time.Sleep(5 * time.Millisecond)
						}
					}
					health := srv.handlers.healthMonitor.GetHealth("p")
					provider.stall.Store("")
					next := timeLimitSend(t, gateway, surface.path, body, "", "")

					if !limit.caller {
						if next != http.StatusServiceUnavailable || health.ErrorCount == 0 {
							t.Fatalf("after the gateway's timeouts: status=%d errors=%d, want 503 and errors counted", next, health.ErrorCount)
						}
						return
					}
					if next != http.StatusOK {
						t.Fatalf("the next caller got %d, want 200: the time limits opened the circuit", next)
					}
					if sent != timeLimitThreshold {
						t.Fatalf("upstream calls = %d, want %d: a request past its time limit was sent again", sent, timeLimitThreshold)
					}
					if health.RequestCount != 0 || health.ErrorCount != 0 {
						t.Fatalf("health samples = %d, errors = %d, want none", health.RequestCount, health.ErrorCount)
					}
				})
			}
		}
	}
}

// A 503 the provider answered is its failure even when the caller's time runs
// out in the wait before the retry.
func TestProviderRefusalCountsWhenTheCallerLeavesTheBackoff(t *testing.T) {
	for _, stream := range []bool{false, true} {
		t.Run(fmt.Sprintf("stream=%t", stream), func(t *testing.T) {
			t.Parallel()
			provider := newSlowProvider(t)
			cfg := timeLimitConfig(provider)
			cfg.Routing.Retry = config.RetryConfig{Enabled: true, MaxRetries: 2, InitialDelay: time.Minute, MaxDelay: time.Minute, Multiplier: 1,
				OnStatusCodes: []int{http.StatusServiceUnavailable}}
			cfg.Routing.CircuitBreaker.FailureThreshold = 1 // the next request would go to the spare
			// A failover target keeps its admission through its retries.
			cfg.Routing.Failover = config.FailoverConfig{Enabled: true, MaxAttempts: 1}
			cfg.Providers["spare"] = cfg.Providers["p"]
			cfg.Routing.DefaultStrategy = "least-latency" // p, the first listed, while neither has served
			cfg.Routing.Targets = map[string][]config.RoutingTargetConfig{"m": {{Provider: "p", Weight: 1}, {Provider: "spare", Weight: 1}}}
			srv, gateway := adaptiveServer(t, cfg)
			body := fmt.Sprintf(`{"model":"m","stream":%t,"messages":[{"role":"user","content":"hi"}]}`, stream)
			provider.stall.Store("refusal")
			provider.cutAfterDispatch(t, func(d time.Duration) int {
				before := provider.calls.Load()
				started := time.Now()
				status := timeLimitSend(t, gateway, "/v1/chat/completions", body, "x-agentcc-timeout", d.String())
				if provider.calls.Load() > before {
					// A 503 followed by a 1-minute retry backoff must be cut by
					// the caller's time limit rather than failing immediately.
					if waited := time.Since(started); waited+10*time.Millisecond < d {
						t.Fatalf("answered after %v, before the time limit of %v: there was no backoff to cut", waited, d)
					}
				}
				return status
			})
			circuit := srv.handlers.healthMonitor.CircuitBreakerRegistry().Get(routing.BreakerKey("p", "m", ""))
			deadline := time.Now().Add(2 * time.Second)
			for circuit.State() != routing.StateOpen && time.Now().Before(deadline) {
				time.Sleep(5 * time.Millisecond)
			}
			if got := circuit.State(); got != routing.StateOpen {
				t.Fatalf("circuit = %v, want open: the provider answered with a 503", got)
			}
		})
	}
}

// An async job keeps the rule of the request that queued it.
func TestAsyncJobCallerTimeLimit(t *testing.T) {
	for _, tc := range []struct {
		name string
		own  time.Duration
		next int
	}{
		{"shorter than the gateway's", 0, http.StatusOK},
		{"longer than the gateway's", 20 * time.Millisecond, http.StatusServiceUnavailable},
	} {
		t.Run(tc.name, func(t *testing.T) {
			provider := newSlowProvider(t)
			srv := newShareServer(t, provider.URL, func(cfg *config.Config) {
				cfg.Routing.CircuitBreaker = timeLimitConfig(provider).Routing.CircuitBreaker
				if tc.own > 0 {
					cfg.Server.DefaultRequestTimeout = tc.own
				}
			})
			provider.stall.Store("answer")
			for i := 0; i < timeLimitThreshold; i++ {
				provider.cutAfterDispatch(t, func(d time.Duration) int {
					w := submitAsync(t, srv, shareKeyOps, map[string]string{"x-agentcc-timeout": d.String()})
					if w.Code == http.StatusAccepted {
						if job := waitAsyncJob(t, srv, shareKeyOps, mediaDecode(t, w)["job_id"].(string)); job["status"] != "failed" {
							t.Fatalf("job = %v, want failed", job)
						}
					}
					return w.Code
				})
			}
			provider.stall.Store("")
			next := objCall(t, srv, "POST", "/v1/chat/completions", shareKeyOps, chatBody("gpt-4o"), map[string]string{"x-agentcc-timeout": "10s"})
			if next.Code != tc.next {
				t.Fatalf("the next caller got %d, want %d: %s", next.Code, tc.next, next.Body.String())
			}
		})
	}
}

// A request whose time limit passed before the gateway reached the provider is
// a timeout on every route, in the route's own error format.
func TestCallerTimeLimitPassedBeforeTheProviderCall(t *testing.T) {
	cfg := config.DefaultConfig()
	cfg.Providers = map[string]config.ProviderConfig{"p": {BaseURL: "http://synthetic.invalid", APIFormat: "openai", Models: []string{"m"}}}
	srv, _ := adaptiveServer(t, cfg)
	expired, cancel := context.WithDeadlineCause(context.Background(), time.Now().Add(-time.Second), models.ErrRequestTimeLimit)
	defer cancel()
	for _, tc := range []struct{ path, input, format string }{
		{"/v1/chat/completions", `"messages":[{"role":"user","content":"hi"}]`, `{"error":{`},
		{"/v1/messages", `"max_tokens":5,"messages":[{"role":"user","content":"hi"}]`, `{"type":"error","error":{`},
		{"/v1/responses", `"input":"hi"`, `{"error":{`},
		{"/v1/embeddings", `"input":"hi"`, `{"error":{`},
	} {
		t.Run(tc.path, func(t *testing.T) {
			req := httptest.NewRequest(http.MethodPost, tc.path, strings.NewReader(`{"model":"m",`+tc.input+`}`)).WithContext(expired)
			req.Header.Set("Content-Type", "application/json")
			w := httptest.NewRecorder()
			srv.httpServer.Handler.ServeHTTP(w, req)
			body := strings.TrimSpace(w.Body.String())
			if w.Code != http.StatusRequestTimeout || !strings.HasPrefix(body, tc.format) || !strings.Contains(body, `"code":"request_timeout"`) {
				t.Fatalf("status=%d body=%s, want 408 request_timeout", w.Code, body)
			}
		})
	}
}
