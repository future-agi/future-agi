package server

import (
	"context"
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
)

// A time limit the caller set says nothing about the provider: requests it
// cuts leave the circuit closed for everyone else, record no health sample and
// start no second attempt. The gateway's own timeout for the same slow
// provider still opens the circuit.
func TestCallerTimeLimitIsNotAProviderFailure(t *testing.T) {
	const threshold = 2
	surfaces := []struct{ name, path, input string }{
		{"chat", "/v1/chat/completions", `"messages":[{"role":"user","content":"hi"}]`},
		{"completions", "/v1/completions", `"prompt":"hi"`},
	}
	limits := []struct {
		name, header, value string
		caller              bool
	}{
		{"request-timeout", "x-agentcc-request-timeout", "80", true},
		{"timeout", "x-agentcc-timeout", "80ms", true},
		{"deadline-ms", "x-agentcc-deadline-ms", "80", true},
		{"gateway", "", "", false},
	}
	for _, surface := range surfaces {
		for _, stall := range []string{"answer", "stream start", "stream middle"} {
			for _, limit := range limits {
				if surface.name == "completions" && limit.name == "deadline-ms" {
					continue // deadline-ms bounds chat attempts only
				}
				t.Run(surface.name+"/"+stall+"/"+limit.name, func(t *testing.T) {
					stream := stall != "answer"
					var slow atomic.Bool
					var calls atomic.Int64
					upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
						if r.Method == http.MethodGet {
							fmt.Fprint(w, `{"object":"list","data":[]}`)
							return
						}
						_, _ = io.Copy(io.Discard, r.Body)
						calls.Add(1)
						if !slow.Load() {
							writeProbeResponse(w, stream, "ok")
							return
						}
						if stall == "stream middle" {
							w.Header().Set("Content-Type", "text/event-stream")
							fmt.Fprint(w, "data: {\"id\":\"s\",\"object\":\"chat.completion.chunk\",\"model\":\"m\",\"choices\":[{\"index\":0,\"delta\":{\"content\":\"a\"},\"finish_reason\":null}]}\n\n")
							w.(http.Flusher).Flush()
						}
						<-r.Context().Done()
					}))
					t.Cleanup(upstream.Close)

					cfg := config.DefaultConfig()
					cfg.Providers = map[string]config.ProviderConfig{"p": {BaseURL: upstream.URL, APIFormat: "openai", Models: []string{"m", "other"}}}
					cfg.Routing.Retry = config.RetryConfig{Enabled: true, MaxRetries: 2, InitialDelay: time.Millisecond, OnTimeout: limit.caller}
					cfg.Routing.ModelFallbacks = map[string][]string{"m": {"other"}}
					cfg.Routing.CircuitBreaker = config.CircuitBreakerConfig{Enabled: true, GateDirectCalls: true, FailureThreshold: threshold, Cooldown: time.Hour}
					if !limit.caller {
						cfg.Server.DefaultRequestTimeout = 80 * time.Millisecond
						cfg.Routing.ModelFallbacks = nil
					}
					srv, gateway := adaptiveServer(t, cfg)
					send := func(header, value string) int {
						req, err := http.NewRequest(http.MethodPost, gateway.URL+surface.path, strings.NewReader(fmt.Sprintf(`{"model":"m","stream":%t,%s}`, stream, surface.input)))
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

					slow.Store(true)
					cut := http.StatusGatewayTimeout
					if stall == "stream middle" {
						cut = http.StatusOK // its headers were sent; the stream ends with an error event
					}
					for i := 0; i < threshold; i++ {
						if got := send(limit.header, limit.value); got != cut {
							t.Fatalf("request %d cut by its time limit = %d, want %d", i+1, got, cut)
						}
					}
					sent := calls.Load()
					health := srv.handlers.healthMonitor.GetHealth("p")
					slow.Store(false)
					next := send("", "")

					if !limit.caller {
						if next != http.StatusServiceUnavailable || health.ErrorCount == 0 {
							t.Fatalf("after the gateway's timeouts: status=%d errors=%d, want 503 and errors counted", next, health.ErrorCount)
						}
						return
					}
					if next != http.StatusOK {
						t.Fatalf("the next caller got %d, want 200: the time limits opened the circuit", next)
					}
					if sent != threshold {
						t.Fatalf("upstream calls = %d, want %d: a request past its time limit was sent again", sent, threshold)
					}
					if health.RequestCount != 0 || health.ErrorCount != 0 {
						t.Fatalf("health samples = %d, errors = %d, want none", health.RequestCount, health.ErrorCount)
					}
				})
			}
		}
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
