package server

import (
	"bytes"
	"context"
	"errors"
	"fmt"
	"io"
	"net/http"
	"net/http/httptest"
	"net/http/httptrace"
	"strings"
	"sync"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/auth"
	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/providers"
)

// Azure refuses the first request of a call with tools, which runs nothing, and the
// gateway sends the call again over the Responses API. An organization on credits pays
// for what ran, and not for the refused request.
func TestCreditsAfterAzureRefusedTheFirstRequest(t *testing.T) {
	const refusal = `{"error":{"message":"Function tools with reasoning_effort are not supported for x in /v1/chat/completions. To use function tools, use /v1/responses or set reasoning_effort to 'none'.","type":"invalid_request_error"}}`
	const answer = `{"id":"r","status":"completed","model":"m","output":[{"id":"m","type":"message","content":[{"type":"output_text","text":"hello"}]}],"usage":{"input_tokens":1200,"output_tokens":400,"total_tokens":1600}}`
	for _, tc := range []struct {
		name  string
		calls string
		code  int
		cost  int64 // of 1200 tokens in and 400 out, or nothing
	}{
		// The call keeps the one place it waited for.
		{"another call waits for the only place", "chat responses", http.StatusOK, 6720},
		{"the second request finds no connection", "chat", http.StatusBadGateway, 0},
	} {
		for _, stream := range []bool{false, true} {
			t.Run(fmt.Sprintf("%s/stream=%t", tc.name, stream), func(t *testing.T) {
				var mu sync.Mutex
				var calls []string
				var g *managedTestGateway
				var azure *httptest.Server
				azure = httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
					raw, _ := io.ReadAll(r.Body)
					if r.Method != http.MethodPost {
						_, _ = io.WriteString(w, `{"object":"list","data":[]}`)
						return
					}
					mu.Lock()
					defer mu.Unlock()
					if strings.HasSuffix(r.URL.Path, "/responses") {
						calls = append(calls, "responses")
						if strings.Contains(string(raw), `"stream":true`) {
							w.Header().Set("Content-Type", "text/event-stream")
							fmt.Fprintf(w, "data: {\"type\":\"response.output_text.delta\",\"delta\":\"hello\"}\n\ndata: {\"type\":\"response.completed\",\"response\":%s}\n\n", answer)
							return
						}
						_, _ = io.WriteString(w, answer)
						return
					}
					calls = append(calls, "chat")
					if tc.cost > 0 {
						p, _ := g.srv.handlers.registry.GetProvider("openrouter")
						slots := p.(providers.SlotHolder).Admission()
						go func() {
							if slots.Acquire(context.Background()) == nil {
								time.Sleep(time.Second)
								slots.Release(context.Background())
							}
						}()
						for slots.Queued() == 0 {
							time.Sleep(time.Millisecond)
						}
					} else {
						w.Header().Set("Connection", "close")
						azure.Listener.Close()
					}
					w.WriteHeader(http.StatusBadRequest)
					_, _ = io.WriteString(w, refusal)
				}))
				defer azure.Close()
				off := false
				org := managedOptIn()
				org.ManagedModels.AllowDataCollection = true
				g = newManagedTestGatewayWith(t, org, managedGatewayOptions{configure: func(cfg *config.Config) {
					cfg.Providers["openrouter"] = config.ProviderConfig{BaseURL: azure.URL, APIKey: "k", APIFormat: "azure", Type: "azure",
						Managed: true, AutoDiscover: &off, MaxConcurrent: 1}
				}})
				g.ledger.SetMicros("org-m", auth.USDToMicros(1))
				body := fmt.Sprintf(`{"model":"anthropic/claude-sonnet-5.5","stream":%t,"max_tokens":500,"messages":[{"role":"user","content":"hi"}],"tools":[{"type":"function","function":{"name":"f"}}]}`, stream)
				req := httptest.NewRequest(http.MethodPost, "/v1/chat/completions", bytes.NewBufferString(body))
				req.Header.Set("Authorization", "Bearer "+managedOrgKey)
				req.Header.Set("Content-Type", "application/json")
				req.Header.Set("x-agentcc-request-timeout", "800")
				w := httptest.NewRecorder()
				g.srv.httpServer.Handler.ServeHTTP(w, req)
				spent, held := settledAccount(t, g)
				mu.Lock()
				defer mu.Unlock()
				if got := strings.Join(calls, " "); got != tc.calls || w.Code != tc.code {
					t.Fatalf("calls %q and status %d, want %q and %d: %s", got, w.Code, tc.calls, tc.code, w.Body)
				}
				if spent != tc.cost || held != 0 {
					t.Fatalf("spent %d, held %d, want %d and nothing held", spent, held, tc.cost)
				}
			})
		}
	}
}

// Whether an attempt was sent is what its last request says. The marks of the refused
// one can come late: its body can still be on the way when the refusal is there.
func TestOnlyTheLastRequestSaysThatAnAttemptWasSent(t *testing.T) {
	written := func(ctx context.Context) {
		httptrace.ContextClientTrace(ctx).WroteRequest(httptrace.WroteRequestInfo{})
	}
	ended, cancel := context.WithDeadline(context.Background(), time.Now())
	defer cancel()
	timeout := models.ErrGatewayTimeout("provider request timed out")
	var d dispatchTrace
	first := d.trace(context.Background())
	written(first)
	if !d.unanswered(ended, timeout) {
		t.Fatal("a request that was written and got no answer does not count as sent")
	}
	second := models.NextRequest(first)
	written(first)
	if d.unanswered(ended, timeout) {
		t.Fatal("the attempt counts as sent, although its second request was not written")
	}
	if d.unanswered(ended, errors.New("no connection")) {
		t.Fatal("a second request without a connection counts as sent")
	}
	written(second)
	if !d.unanswered(ended, timeout) {
		t.Fatal("the second request was written and does not count as sent")
	}
}

// A send that was lost on its way, before the one that the provider refused, can have
// run. The second request does not take that back.
func TestASendThatWasLostBeforeTheRefusalCounts(t *testing.T) {
	var d dispatchTrace
	first := d.trace(context.Background())
	hooks := httptrace.ContextClientTrace(first)
	for range 2 { // the lost one, and the refused one
		hooks.GetConn("host:443")
		hooks.GotConn(httptrace.GotConnInfo{})
		hooks.WroteRequest(httptrace.WroteRequestInfo{})
	}
	hooks.GotFirstResponseByte()
	httptrace.ContextClientTrace(models.NextRequest(first)).GetConn("host:443")
	if !d.sent() || !d.unanswered(context.Background(), errors.New("no connection")) {
		t.Fatal("the lost send does not count")
	}
}
