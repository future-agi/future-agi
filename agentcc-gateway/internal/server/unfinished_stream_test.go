package server

import (
	"context"
	"fmt"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/auth"
	"github.com/futureagi/agentcc-gateway/internal/billing"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

// finishedAttemptsProbe keeps what the post-plugins see of a finished request's attempts.
type finishedAttemptsProbe struct {
	mu       sync.Mutex
	attempts []models.Attempt
}

func (p *finishedAttemptsProbe) Name() string      { return "finished-attempts-probe" }
func (p *finishedAttemptsProbe) Priority() int     { return 0 }
func (p *finishedAttemptsProbe) PostPriority() int { return 0 }

func (p *finishedAttemptsProbe) ProcessRequest(context.Context, *models.RequestContext) pipeline.PluginResult {
	return pipeline.ResultContinue()
}

func (p *finishedAttemptsProbe) ProcessResponse(_ context.Context, rc *models.RequestContext) pipeline.PluginResult {
	p.mu.Lock()
	defer p.mu.Unlock()
	p.attempts = append(p.attempts, rc.AttemptsSnapshot()...)
	return pipeline.ResultContinue()
}

// lateCostUpstream answers with the headers of generation headerID and, unless
// chunkID is "", one text chunk of generation chunkID. Then end runs.
func lateCostUpstream(headerID, chunkID string, end func(http.ResponseWriter, *http.Request, string)) upstreamStream {
	return func(w http.ResponseWriter, r *http.Request, model string) {
		if headerID != "" {
			w.Header().Set("X-Generation-Id", headerID)
		}
		w.Header().Set("Content-Type", "text/event-stream")
		fmt.Fprint(w, ": processing\n\n")
		if chunkID != "" {
			fmt.Fprintf(w, `data: {"id":%q,"object":"chat.completion.chunk","model":%q,"choices":[{"index":0,"delta":{"role":"assistant","content":"partial answer"}}]}`+"\n\n", chunkID, model)
		}
		w.(http.Flusher).Flush()
		end(w, r, model)
	}
}

func waitForTheEnd(_ http.ResponseWriter, r *http.Request, _ string) {
	select {
	case <-r.Context().Done():
	case <-time.After(10 * time.Second):
	}
}

func TestUnfinishedStreamKnowsWhereToAskForItsCost(t *testing.T) {
	const id = "gen-1"
	drop := func(http.ResponseWriter, *http.Request, string) { panic(http.ErrAbortHandler) }
	finish := func(w http.ResponseWriter, _ *http.Request, model string) {
		fmt.Fprintf(w, `data: {"id":%q,"object":"chat.completion.chunk","model":%q,"choices":[{"index":0,"delta":{},"finish_reason":"stop"}],"usage":{"prompt_tokens":8,"completion_tokens":3,"total_tokens":11,"cost":0.0001}}`+"\n\ndata: [DONE]\n\n", id, model)
	}
	leave := func(t *testing.T, g *managedTestGateway, surface string) {
		atHoldStreamAndLeave(t, g, surface, atHoldStreamBody(surface))
	}
	toEnd := func(headers map[string]string) func(*testing.T, *managedTestGateway, string) {
		return func(t *testing.T, g *managedTestGateway, surface string) {
			atHoldStreamToEnd(t, g, surface, atHoldStreamBody(surface), headers)
		}
	}
	for name, tc := range map[string]struct {
		upstream   upstreamStream
		run        func(*testing.T, *managedTestGateway, string)
		unfinished bool
		ask        bool
	}{
		"caller stops":                {lateCostUpstream(id, id, waitForTheEnd), leave, true, true},
		"upstream drops":              {lateCostUpstream(id, id, drop), toEnd(nil), true, true},
		"deadline":                    {lateCostUpstream(id, id, waitForTheEnd), toEnd(map[string]string{"x-agentcc-request-timeout": "300"}), true, true},
		"no id":                       {lateCostUpstream("", id, waitForTheEnd), leave, true, false},
		"two ids":                     {lateCostUpstream(id, "gen-2", waitForTheEnd), leave, true, false},
		"the upstream gave its usage": {lateCostUpstream(id, id, finish), toEnd(nil), false, false},
	} {
		for _, surface := range managedSurfaces {
			t.Run(name+surface, func(t *testing.T) {
				probe := &finishedAttemptsProbe{}
				g := newManagedTestGatewayWith(t, managedOptIn(), managedGatewayOptions{extraPlugins: []pipeline.Plugin{probe}})
				g.ledger.SetMicros("org-m", auth.USDToMicros(1))
				g.managed.streamWith.Store(&tc.upstream)
				tc.run(t, g, surface)
				assertUnfinishedStream(t, probe, tc.unfinished, tc.ask)
			})
		}
	}
}

func assertUnfinishedStream(t *testing.T, probe *finishedAttemptsProbe, unfinished, ask bool) {
	t.Helper()
	probe.mu.Lock()
	defer probe.mu.Unlock()
	if len(probe.attempts) != 1 {
		t.Fatalf("%d attempts, want 1", len(probe.attempts))
	}
	a := probe.attempts[0]
	if a.UnfinishedStream != unfinished {
		t.Errorf("unfinished = %t, want %t", a.UnfinishedStream, unfinished)
	}
	var want models.CostLookup
	if ask {
		want = models.CostLookup{GenerationID: "gen-1", Credential: models.CredentialFingerprint("fagi-openrouter-key")}
	}
	if got, ok := a.LateCost(); got != want || ok != ask {
		t.Errorf("late cost at %+v (%t), want %+v", got, ok, want)
	}
}

// A stream that is stopped before its first text: after the provider's headers its
// cost can be asked for, before them it cannot. Our own shutdown is not such a stop,
// also after some text.
func TestUnfinishedStreamStart(t *testing.T) {
	for name, tc := range map[string]struct {
		headers    bool
		text       string // the id of its chunk
		cause      error
		unfinished bool
		ask        bool
	}{
		"after the headers":   {true, "", context.Canceled, true, true},
		"before the headers":  {false, "", context.Canceled, true, false},
		"shutdown":            {true, "", errServerShutdown, false, false},
		"shutdown after text": {true, "gen-1", errServerShutdown, false, false},
	} {
		for _, surface := range managedSurfaces {
			t.Run(name+surface, func(t *testing.T) {
				probe := &finishedAttemptsProbe{}
				g := newManagedTestGatewayWith(t, managedOptIn(), managedGatewayOptions{extraPlugins: []pipeline.Plugin{probe}})
				g.ledger.SetMicros("org-m", auth.USDToMicros(1))
				ctx, cancel := context.WithCancelCause(context.Background())
				defer cancel(nil)
				up := upstreamStream(func(w http.ResponseWriter, r *http.Request, model string) {
					// The gateway needs a moment to read the headers.
					time.AfterFunc(200*time.Millisecond, func() { cancel(tc.cause) })
					if tc.headers {
						lateCostUpstream("gen-1", tc.text, waitForTheEnd)(w, r, model)
						return
					}
					waitForTheEnd(w, r, model)
				})
				g.managed.streamWith.Store(&up)
				atHoldStreamStart(ctx, g, surface, nil)
				assertUnfinishedStream(t, probe, tc.unfinished, tc.ask)
			})
		}
	}
}

func TestUnfinishedStreamOnTheCallersOwnKey(t *testing.T) {
	probe := &finishedAttemptsProbe{}
	g := newManagedTestGatewayWith(t, &tenant.OrgConfig{
		Providers: map[string]*tenant.ProviderConfig{
			"operator": {APIKey: "org-operator-key", APIFormat: "openai", Models: []string{"org-model"}, Enabled: true},
		},
	}, managedGatewayOptions{extraPlugins: []pipeline.Plugin{probe}})
	up := lateCostUpstream("gen-1", "gen-1", waitForTheEnd)
	g.operator.streamWith.Store(&up)
	atHoldStreamAndLeave(t, g, "/v1/chat/completions", `{"model":"org-model","stream":true,"messages":[{"role":"user","content":"hi"}]}`)
	assertUnfinishedStream(t, probe, false, false)
	if got := probe.attempts[0].StreamCostLookup; got != (models.CostLookup{}) {
		t.Errorf("the cost of a call to another provider than OpenRouter is asked for at %+v", got)
	}
}

// A stream that its caller stops is charged on its text. Only when it waited in vain for
// its cost is it charged for its output limit, at most 4,096 tokens.
func TestStoppedStreamWithoutItsCost(t *testing.T) {
	const text, prompt = 59, 17 // 8 input and 4 output tokens at limitModel's prices, plus 5%
	for name, tc := range map[string]struct {
		headerID, chunkID string
		limit             int64
		atOnce, waited    int64
	}{
		"no id":                     {"", "gen-1", 32_000, text, text},
		"two ids":                   {"gen-1", "gen-2", 32_000, text, text},
		"an id":                     {"gen-1", "gen-1", 32_000, text, holdAt(4_096)},
		"an id and a lower limit":   {"gen-1", "gen-1", 64, text, holdAt(64)},
		"an id before any text":     {"gen-1", "", 32_000, prompt, holdAt(4_096)},
		"no id and before any text": {"", "", 32_000, prompt, prompt},
	} {
		for _, surface := range managedSurfaces {
			t.Run(name+surface, func(t *testing.T) {
				assertStoppedCharge(t, func() *managedTestGateway {
					g := newManagedTestGateway(t, managedOptIn())
					g.ledger.SetMicros("org-m", auth.USDToMicros(5))
					return g
				}, func(g *managedTestGateway) {
					stopStream(g, surface, limitModel, tc.limit, tc.headerID, tc.chunkID)
				}, tc.atOnce, tc.waited)
			})
		}
	}
}

// After a wait in vain, the charge has the fee of a search or a PDF that was sent.
func TestStoppedStreamWithAFee(t *testing.T) {
	const sonar = "perplexity/sonar-pro" // $3/$15, and $0.005 for its search
	const text = 88                      // 8 input and 4 output tokens, plus 5%
	for name, tc := range map[string]struct {
		id     string
		waited int64
	}{
		"an id": {"gen-1", billing.WithMarkup(8*3e-6+4_096*15e-6, 500) + 5_250},
		"no id": {"", text},
	} {
		for _, surface := range managedSurfaces {
			t.Run(name+surface, func(t *testing.T) {
				assertStoppedCharge(t, func() *managedTestGateway { return newFeeGateway(t, 0) }, func(g *managedTestGateway) {
					stopStream(g, surface, sonar, 32_000, tc.id, "gen-1")
				}, text, tc.waited)
			})
		}
	}
}

// assertStoppedCharge runs stop on a gateway without lookups, which charges atOnce, and
// on one whose provider tells no cost, which charges waited.
func assertStoppedCharge(t *testing.T, gateway func() *managedTestGateway, stop func(*managedTestGateway), atOnce, waited int64) {
	t.Helper()
	for want, wait := range map[string]bool{"at once": false, "after the wait": true} {
		g, charge := gateway(), atOnce
		before := g.account(t, "org-m").SpentMicros
		if wait {
			charge = waited
			l := waitForCosts(t, g, "memory")
			if stop(g); atOnce != waited && g.account(t, "org-m").HeldMicros == 0 {
				t.Error("the call does not wait")
			}
			for range 5 {
				l.after(20 * time.Second)
			}
		} else {
			stop(g)
		}
		if spent, held := settledAccount(t, g); spent-before != charge || held != 0 {
			t.Errorf("%s: spent %d, held %d; want %d and nothing held", want, spent-before, held, charge)
		}
	}
}

// stopStream sends a stream that its caller stops after the text.
func stopStream(g *managedTestGateway, surface, model string, limit int64, headerID, chunkID string) {
	stopStreamWith(g, surface, model, limit, headerID, chunkID, nil)
}

func stopStreamWith(g *managedTestGateway, surface, model string, limit int64, headerID, chunkID string, headers map[string]string) {
	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	up := lateCostUpstream(headerID, chunkID, func(w http.ResponseWriter, r *http.Request, model string) {
		// The gateway needs a moment to read what was sent.
		time.AfterFunc(200*time.Millisecond, cancel)
		waitForTheEnd(w, r, model)
	})
	g.managed.streamWith.Store(&up)
	body := fmt.Sprintf(`{"model":%q,"stream":true,"max_tokens":%d,"messages":[{"role":"user","content":"hi"}]}`, model, limit)
	req := httptest.NewRequest(http.MethodPost, surface, strings.NewReader(body)).WithContext(ctx)
	req.Header.Set("Authorization", "Bearer "+managedOrgKey)
	req.Header.Set("Content-Type", "application/json")
	req.Header.Set("anthropic-version", "2023-06-01")
	for name, value := range headers {
		req.Header.Set(name, value)
	}
	g.srv.httpServer.Handler.ServeHTTP(httptest.NewRecorder(), req)
}
