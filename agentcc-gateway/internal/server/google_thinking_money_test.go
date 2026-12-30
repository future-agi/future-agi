package server

import (
	"context"
	"fmt"
	"net/http"
	"strings"
	"sync/atomic"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/auth"
	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
)

// newGoogleMoneyGateway is a managed gateway whose managed provider is Google's
// OpenAI-compatible API.
func newGoogleMoneyGateway(t *testing.T, plugins ...pipeline.Plugin) *managedTestGateway {
	t.Helper()
	org := managedOptIn()
	org.ManagedModels.AllowDataCollection = true
	g := newManagedTestGatewayWith(t, org, managedGatewayOptions{
		extraPlugins: plugins,
		configure: func(cfg *config.Config) {
			provider := cfg.Providers["openrouter"]
			provider.Type = "google"
			cfg.Providers["openrouter"] = provider
		},
	})
	g.ledger.SetMicros("org-m", auth.USDToMicros(1))
	return g
}

// 14 tokens in at $2 and 21 + 78 thinking out at $10 per million, plus 5%: $0.001069.
func TestGoogleThinkingTokensAreCharged(t *testing.T) {
	const usage = `{"prompt_tokens":14,"completion_tokens":21,"total_tokens":113,"completion_tokens_details":{"reasoning_tokens":78}}`
	for _, stream := range []bool{false, true} {
		t.Run(fmt.Sprintf("stream %v", stream), func(t *testing.T) {
			g := newGoogleMoneyGateway(t)
			answer := upstreamStream(func(w http.ResponseWriter, _ *http.Request, model string) {
				if stream {
					w.Header().Set("Content-Type", "text/event-stream")
					fmt.Fprintf(w, `data: {"id":"c1","object":"chat.completion.chunk","model":%q,"choices":[{"index":0,"delta":{"content":"hi"},"finish_reason":"stop"}],"usage":%s}`+"\n\ndata: [DONE]\n\n", model, usage)
					return
				}
				w.Header().Set("Content-Type", "application/json")
				fmt.Fprintf(w, `{"id":"c1","object":"chat.completion","model":%q,"choices":[{"index":0,"message":{"role":"assistant","content":"hi"},"finish_reason":"stop"}],"usage":%s}`, model, usage)
			})
			g.managed.streamWith.Store(&answer)
			g.managed.responseWith.Store(&answer)

			w := g.chat(t, fmt.Sprintf(`{"model":"anthropic/claude-sonnet-5.5","stream":%v,"max_tokens":4096,"messages":[{"role":"user","content":"hi"}]}`, stream), nil)

			if w.Code != http.StatusOK {
				t.Fatalf("status %d: %s", w.Code, w.Body)
			}
			if account := g.account(t, "org-m"); account.SpentMicros != 1069 || account.HeldMicros != 0 {
				t.Errorf("spent %d, held %d micros; want 1069 and nothing held", account.SpentMicros, account.HeldMicros)
			}
		})
	}
}

// A stream that is cut after an early usage without an output count is charged as one
// that is cut before any usage: that count is not all of its output.
func TestGoogleStreamCutAfterAnEarlyUsageIsChargedAtItsEstimate(t *testing.T) {
	for name, usage := range map[string]string{
		"thinking in the total only": `{"prompt_tokens":25,"total_tokens":106}`,
		"stated thinking":            `{"prompt_tokens":25,"total_tokens":106,"completion_tokens_details":{"reasoning_tokens":81}}`,
	} {
		t.Run(name, func(t *testing.T) {
			probe := &atHoldWindowProbe{}
			g := newGoogleMoneyGateway(t, probe)
			var held atomic.Int64
			answer := upstreamStream(func(w http.ResponseWriter, _ *http.Request, model string) {
				if account, err := g.ledger.Account(context.Background(), "org-m"); err == nil {
					held.Store(account.HeldMicros)
				}
				w.Header().Set("Content-Type", "text/event-stream")
				chunk := `data: {"id":"c1","object":"chat.completion.chunk","model":"` + model + `","choices":[{"index":0,"delta":{"content":%q}}],"usage":%s}` + "\n\n"
				fmt.Fprintf(w, chunk, "partial answer", usage)
				fmt.Fprintf(w, chunk, strings.Repeat("more text ", 100), "null")
				w.(http.Flusher).Flush()
				panic(http.ErrAbortHandler)
			})
			g.managed.streamWith.Store(&answer)

			atHoldStreamToEnd(t, g, "/v1/chat/completions", atHoldStreamBody("/v1/chat/completions"), nil)

			assertUnansweredCharge(t, g, probe, held.Load(), unansweredCharge("/v1/chat/completions"))
		})
	}
}
