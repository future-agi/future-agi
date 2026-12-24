package server

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
	loggingplugin "github.com/futureagi/agentcc-gateway/internal/plugins/logging"
	"github.com/futureagi/agentcc-gateway/internal/providers"
)

// shutdownWith starts a gateway on upstream, sends body with send, shuts the
// gateway down once started is closed, and returns the request logs it wrote.
func shutdownWith(t *testing.T, upstream http.HandlerFunc, started <-chan struct{}, send func(addr string), checks ...pipeline.Plugin) []map[string]any {
	t.Helper()
	up := httptest.NewServer(upstream)
	t.Cleanup(up.Close)
	var mu sync.Mutex
	var logged []map[string]any
	hook := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		var body struct {
			Logs []map[string]any `json:"logs"`
		}
		_ = json.NewDecoder(r.Body).Decode(&body)
		mu.Lock()
		logged = append(logged, body.Logs...)
		mu.Unlock()
	}))
	t.Cleanup(hook.Close)

	cfg := config.DefaultConfig()
	cfg.Providers["openai"] = config.ProviderConfig{APIFormat: "openai", APIKey: "sk-test", BaseURL: up.URL + "/v1", Models: []string{"gpt-4o-mini"}}
	reg, err := providers.NewRegistry(cfg)
	if err != nil {
		t.Fatal(err)
	}
	flusher := loggingplugin.NewLogFlusher(hook.URL, "", time.Hour, 100)
	lp := loggingplugin.New(config.RequestLoggingConfig{Enabled: true}, nil)
	lp.SetFlusher(flusher)
	srv := New(cfg, "", reg, pipeline.NewEngine(append(checks, lp)...), nil, nil, nil, nil, nil, nil, nil)
	releaseTestServer(t, srv)
	srv.shutdownCancelGrace = 200 * time.Millisecond
	ln, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		t.Fatal(err)
	}
	go func() { _ = srv.httpServer.Serve(ln) }()
	send(ln.Addr().String())
	select {
	case <-started:
	case <-time.After(5 * time.Second):
		t.Fatal("the upstream never got the call")
	}
	ctx, cancel := context.WithTimeout(context.Background(), 100*time.Millisecond)
	defer cancel()
	_ = srv.shutdownListeners(ctx)
	// The drains that follow would miss the log of a request still running.
	srv.inFlightMu.Lock()
	if srv.inFlight != 0 {
		t.Errorf("%d requests still running after the listeners were closed", srv.inFlight)
	}
	srv.inFlightMu.Unlock()
	drain, cancelDrain := context.WithTimeout(context.Background(), 5*time.Second)
	defer cancelDrain()
	flusher.Close(drain)
	mu.Lock()
	defer mu.Unlock()
	return logged
}

// A call with no answer yet is answered 503 server_shutdown and logged as
// that, not as the client's cancel or a provider failure.
func TestUnansweredCallCutByShutdownIsTheGatewaysOwn503(t *testing.T) {
	for _, tc := range []struct{ name, path, body string }{
		{"chat", "/v1/chat/completions", `{"model":"gpt-4o-mini","messages":[{"role":"user","content":"hi"}]}`},
		{"chat stream", "/v1/chat/completions", `{"model":"gpt-4o-mini","stream":true,"messages":[{"role":"user","content":"hi"}]}`},
		{"messages stream", "/v1/messages", `{"model":"gpt-4o-mini","stream":true,"max_tokens":100,"messages":[{"role":"user","content":"hi"}]}`},
		{"responses stream", "/v1/responses", `{"model":"gpt-4o-mini","stream":true,"input":"hi"}`},
		{"completions stream", "/v1/completions", `{"model":"gpt-4o-mini","stream":true,"prompt":"hi"}`},
		{"genai stream", "/v1beta/models/gpt-4o-mini:streamGenerateContent?alt=sse", `{"contents":[{"role":"user","parts":[{"text":"hi"}]}]}`},
		{"messages", "/v1/messages", `{"model":"gpt-4o-mini","max_tokens":100,"messages":[{"role":"user","content":"hi"}]}`},
		{"responses", "/v1/responses", `{"model":"gpt-4o-mini","input":"hi"}`},
		{"completions", "/v1/completions", `{"model":"gpt-4o-mini","prompt":"hi"}`},
		{"genai", "/v1beta/models/gpt-4o-mini:generateContent", `{"contents":[{"role":"user","parts":[{"text":"hi"}]}]}`},
	} {
		t.Run(tc.name, func(t *testing.T) {
			started, answer := make(chan struct{}), make(chan string, 1)
			var once sync.Once
			logs := shutdownWith(t, func(w http.ResponseWriter, r *http.Request) {
				if r.Method != http.MethodPost {
					return
				}
				_, _ = io.Copy(io.Discard, r.Body)
				once.Do(func() { close(started) })
				<-r.Context().Done()
			}, started, func(addr string) {
				go func() {
					resp, err := http.Post("http://"+addr+tc.path, "application/json", strings.NewReader(tc.body))
					if err != nil {
						answer <- err.Error()
						return
					}
					defer resp.Body.Close()
					b, _ := io.ReadAll(resp.Body)
					answer <- fmt.Sprintf("%d %s", resp.StatusCode, b)
				}()
			})
			if got := <-answer; !strings.HasPrefix(got, "503 ") || !strings.Contains(got, "server_shutdown") {
				t.Errorf("answer = %s, want 503 server_shutdown", got)
			}
			if len(logs) != 1 || logs[0]["status_code"] != float64(503) || logs[0]["error_code"] != "server_shutdown" {
				t.Errorf("logs = %v, want one 503 server_shutdown", logs)
			}
		})
	}
}

// slowCheck holds a request before its provider call until its context ends.
type slowCheck struct{ started chan struct{} }

func (slowCheck) Name() string  { return "slow-check" }
func (slowCheck) Priority() int { return 60 }
func (p slowCheck) ProcessRequest(ctx context.Context, _ *models.RequestContext) pipeline.PluginResult {
	close(p.started)
	<-ctx.Done()
	return pipeline.ResultContinue()
}
func (slowCheck) ProcessResponse(context.Context, *models.RequestContext) pipeline.PluginResult {
	return pipeline.ResultContinue()
}

func TestRequestCutByShutdownBeforeItsCallIsA503(t *testing.T) {
	started, answer := make(chan struct{}), make(chan string, 1)
	logs := shutdownWith(t, func(_ http.ResponseWriter, r *http.Request) {
		if r.Method == http.MethodPost {
			t.Error("the provider was called")
		}
	}, started, func(addr string) {
		go func() {
			resp, err := http.Post("http://"+addr+"/v1/chat/completions", "application/json", strings.NewReader(`{"model":"gpt-4o-mini","messages":[{"role":"user","content":"hi"}]}`))
			if err != nil {
				answer <- err.Error()
				return
			}
			defer resp.Body.Close()
			b, _ := io.ReadAll(resp.Body)
			answer <- fmt.Sprintf("%d %s", resp.StatusCode, b)
		}()
	}, slowCheck{started})
	if got := <-answer; !strings.HasPrefix(got, "503 ") || !strings.Contains(got, "server_shutdown") {
		t.Errorf("answer = %s, want 503 server_shutdown", got)
	}
	if len(logs) != 1 || logs[0]["status_code"] != float64(503) || logs[0]["error_code"] != "server_shutdown" {
		t.Errorf("logs = %v, want one 503 server_shutdown", logs)
	}
}

// A failure that the provider had already answered stays the provider's.
func TestShutdownKeepsTheProvidersOwnFailure(t *testing.T) {
	g := newManagedTestGateway(t, managedOptIn())
	rc := models.AcquireRequestContext()
	defer rc.Release()
	rc.Provider = "openai"
	ctx, cancel := context.WithCancelCause(context.Background())
	err := g.srv.handlers.callProvider(ctx, g.srv.handlers.healthMonitor.CircuitBreakerRegistry(), rc, nil, func() error {
		cancel(errServerShutdown)
		return &models.APIError{Status: http.StatusTooManyRequests, ProviderStatus: http.StatusTooManyRequests}
	})
	var apiErr *models.APIError
	if !errors.As(err, &apiErr) || apiErr.Status != http.StatusTooManyRequests {
		t.Errorf("error = %v, want the provider's 429", err)
	}
}

// A handler blocked on a client that stopped reading ends only when its
// connection is closed. Its request is still logged, as the 503 it is.
func TestShutdownLogsStreamsWhoseClientsStoppedReading(t *testing.T) {
	for _, path := range []string{"/v1/chat/completions", "/v1/messages"} {
		t.Run(path, func(t *testing.T) { testShutdownLogsBlockedStreams(t, path) })
	}
}

func testShutdownLogsBlockedStreams(t *testing.T, path string) {
	const clients = 8
	started := make(chan struct{})
	var once sync.Once
	chunk := []byte(`data: {"id":"c","object":"chat.completion.chunk","model":"gpt-4o-mini","choices":[{"index":0,"delta":{"content":"` + strings.Repeat("x", 32<<10) + `"}}]}` + "\n\n")
	logs := shutdownWith(t, func(w http.ResponseWriter, r *http.Request) {
		if r.Method != http.MethodPost {
			return
		}
		w.Header().Set("Content-Type", "text/event-stream")
		blocked := time.AfterFunc(time.Second, func() { once.Do(func() { close(started) }) })
		defer blocked.Stop()
		for r.Context().Err() == nil {
			if _, err := w.Write(chunk); err != nil {
				return
			}
		}
	}, started, func(addr string) {
		for range clients {
			conn, err := net.Dial("tcp", addr)
			if err != nil {
				t.Fatal(err)
			}
			t.Cleanup(func() { conn.Close() })
			_ = conn.(*net.TCPConn).SetReadBuffer(4096)
			body := `{"model":"gpt-4o-mini","stream":true,"max_tokens":100,"messages":[{"role":"user","content":"hi"}]}`
			fmt.Fprintf(conn, "POST %s HTTP/1.1\r\nHost: x\r\nContent-Type: application/json\r\nContent-Length: %d\r\n\r\n%s", path, len(body), body)
		}
	})
	if len(logs) != clients {
		t.Fatalf("request logs = %d, want %d", len(logs), clients)
	}
	for _, l := range logs {
		if l["status_code"] != float64(503) || l["error_code"] != "server_shutdown" {
			t.Errorf("logged %v %v, want 503 server_shutdown", l["status_code"], l["error_code"])
		}
	}
}
