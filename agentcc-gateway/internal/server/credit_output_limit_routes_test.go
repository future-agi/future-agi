package server

import (
	"context"
	"fmt"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
)

// creditHoldProbe records what each request holds when the credits plugin is done.
type creditHoldProbe struct {
	mu    sync.Mutex
	holds []int64
}

func (p *creditHoldProbe) Name() string  { return "credit-hold-probe" }
func (p *creditHoldProbe) Priority() int { return 511 }
func (p *creditHoldProbe) ProcessRequest(_ context.Context, rc *models.RequestContext) pipeline.PluginResult {
	p.mu.Lock()
	defer p.mu.Unlock()
	p.holds = append(p.holds, rc.Billing.HoldMicros)
	return pipeline.ResultContinue()
}
func (p *creditHoldProbe) ProcessResponse(context.Context, *models.RequestContext) pipeline.PluginResult {
	return pipeline.ResultContinue()
}

// Every token-generating route that takes Future AGI credits must send the
// output limit its credit hold is for (chat sends max_tokens/max_completion_tokens,
// Responses sends max_output_tokens, and Messages carries the caller's max_tokens).
// Routes that do not take credits refuse the call before taking a hold.
func TestEveryRouteSendsTheLimitItsCreditHoldIsFor(t *testing.T) {
	gemini := `{"contents":[{"role":"user","parts":[{"text":"hi"}]}]}`
	for _, tc := range []struct {
		name, path, body string
		async, refused   bool
	}{
		{name: "chat", path: "/v1/chat/completions", body: limitBody(limitModel, "", false)},
		{name: "chat stream", path: "/v1/chat/completions", body: limitBody(limitModel, "", true)},
		{name: "async chat", path: "/v1/chat/completions", body: limitBody(limitModel, "", false), async: true, refused: true},
		{name: "completions", path: "/v1/completions", body: fmt.Sprintf(`{"model":%q,"prompt":"hi"}`, limitModel), refused: true},
		{name: "completions stream", path: "/v1/completions", body: fmt.Sprintf(`{"model":%q,"prompt":"hi","stream":true}`, limitModel), refused: true},
		{name: "gemini", path: "/v1beta/models/" + limitModel + ":generateContent", body: gemini, refused: true},
		{name: "gemini stream", path: "/v1beta/models/" + limitModel + ":streamGenerateContent", body: gemini, refused: true},
		{name: "responses", path: "/v1/responses", body: fmt.Sprintf(`{"model":%q,"input":"hi"}`, limitModel)},
		{name: "responses stream", path: "/v1/responses", body: fmt.Sprintf(`{"model":%q,"input":"hi","stream":true}`, limitModel)},
	} {
		t.Run(tc.name, func(t *testing.T) {
			probe := &creditHoldProbe{}
			g := newLimitGateway(t, managedOptIn(), probe)
			g.grant(t, "org-m", plentyMicros)
			r := httptest.NewRequest(http.MethodPost, tc.path, strings.NewReader(tc.body))
			r.Header.Set("Content-Type", "application/json")
			r.Header.Set("Authorization", "Bearer "+managedOrgKey)
			if tc.async {
				r.Header.Set("x-agentcc-async", "true")
			}
			w := httptest.NewRecorder()
			g.srv.httpServer.Handler.ServeHTTP(w, r)
			probe.mu.Lock()
			defer probe.mu.Unlock()
			sent := g.managed.limits()
			if tc.refused {
				if w.Code < 400 || len(probe.holds) != 0 || len(sent) != 0 {
					t.Fatalf("HTTP %d, held %v, sent %v; this route takes credits now: it must send the limit it holds", w.Code, probe.holds, sent)
				}
				return
			}
			if len(sent) != 1 || len(probe.holds) != 1 || sent[0] == 0 || !holdsFor(probe.holds[0], int64(sent[0])) {
				t.Fatalf("held %v for the limits %v; want one hold, for the limit that was sent", probe.holds, sent)
			}
		})
	}
}

// A try that the provider rejected costs nothing, so its retry keeps the hold,
// and is sent with the limit that the hold is for.
func TestRetryCarriesTheLimitItIsHeldFor(t *testing.T) {
	g := newLimitGateway(t, retryOn504())
	g.grant(t, "org-m", plentyMicros)
	var held []int64
	answer := upstreamStream(func(w http.ResponseWriter, _ *http.Request, model string) {
		held = append(held, g.account(t, "org-m").HeldMicros)
		if len(held) == 1 {
			w.WriteHeader(http.StatusGatewayTimeout)
			return
		}
		w.Header().Set("Content-Type", "application/json")
		fmt.Fprintf(w, `{"id":"c1","object":"chat.completion","model":%q,"choices":[{"index":0,"message":{"role":"assistant","content":"hi"},"finish_reason":"stop"}],"usage":{"prompt_tokens":10,"completion_tokens":5,"total_tokens":15,"cost":0.001}}`, model)
	})
	g.managed.responseWith.Store(&answer)
	if w := g.chat(t, chatBody(limitModel), nil); w.Code != http.StatusOK {
		t.Fatalf("HTTP %d: %s", w.Code, w.Body)
	}
	wantLimits(t, g.managed, 64_000, 64_000)
	if len(held) != 2 || !holdsFor(held[0], 64_000) || held[1] != held[0] {
		t.Errorf("held %v at the two calls, want one hold for 64,000 tokens at both", held)
	}
}
