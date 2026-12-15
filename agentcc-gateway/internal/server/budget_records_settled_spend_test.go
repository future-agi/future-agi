package server

import (
	"context"
	"fmt"
	"math"
	"net/http"
	"sync"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/auth"
	budgetpkg "github.com/futureagi/agentcc-gateway/internal/budget"
	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
	budgetplugin "github.com/futureagi/agentcc-gateway/internal/plugins/budget"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

// For a managed request the budget records what credits charged: the
// settled amount, whatever the cost plugin priced before credits settled it.
// A managed stream cut before its usage chunk (a deadline, an upstream drop)
// is charged at its hold, so the budget counts the hold, never the
// visible-text estimate, and the next request's budget check sees it. Every
// other managed outcome (a completed stream, a non-stream answer, a caller's
// stop, a cut after the usage chunk) and every own-key request records what
// the cost plugin priced, as before. These run the real cost, budget and
// credits plugins through the gateway's HTTP server and router.

// budgetSpendProbe runs after every money plugin's post step and records
// the request's final cost metadata and settled micros.
type budgetSpendProbe struct {
	mu   sync.Mutex
	seen []budgetSpendObservation
}

type budgetSpendObservation struct {
	cost   string
	billed int64
	mode   string
}

func (p *budgetSpendProbe) Name() string      { return "budget-spend-probe" }
func (p *budgetSpendProbe) Priority() int     { return 950 }
func (p *budgetSpendProbe) PostPriority() int { return 950 }

func (p *budgetSpendProbe) ProcessRequest(context.Context, *models.RequestContext) pipeline.PluginResult {
	return pipeline.ResultContinue()
}

func (p *budgetSpendProbe) ProcessResponse(_ context.Context, rc *models.RequestContext) pipeline.PluginResult {
	p.mu.Lock()
	p.seen = append(p.seen, budgetSpendObservation{cost: rc.Metadata["cost"], billed: rc.Billing.BilledMicros, mode: rc.Metadata["billing_mode"]})
	p.mu.Unlock()
	return pipeline.ResultContinue()
}

func (p *budgetSpendProbe) observations() []budgetSpendObservation {
	p.mu.Lock()
	defer p.mu.Unlock()
	return append([]budgetSpendObservation(nil), p.seen...)
}

// budgetSpendGateway is the managed test gateway with the real budget
// plugin, a gateway budget whose org level has limitUSD, and the probe.
type budgetSpendGateway struct {
	*managedTestGateway
	tracker *budgetpkg.Tracker
	probe   *budgetSpendProbe
}

func newBudgetSpendGateway(t *testing.T, orgCfg *tenant.OrgConfig, limitUSD float64) *budgetSpendGateway {
	t.Helper()
	tracker := budgetpkg.NewTracker(config.BudgetsConfig{
		Enabled:       true,
		DefaultPeriod: "monthly",
		Org:           &config.BudgetLevelConfig{Limit: limitUSD},
	})
	// The budget plugin reads the org's budgets from its own store; it holds
	// the same org config the gateway serves.
	budgetTenants := tenant.NewStore()
	budgetTenants.Set("org-m", orgCfg)
	budget := budgetplugin.New(tracker, budgetplugin.NewPricingLookup(nil), true, budgetTenants)
	probe := &budgetSpendProbe{}
	g := newManagedTestGatewayWith(t, orgCfg, managedGatewayOptions{extraPlugins: []pipeline.Plugin{budget, probe}})
	g.ledger.SetMicros("org-m", auth.USDToMicros(1))
	return &budgetSpendGateway{managedTestGateway: g, tracker: tracker, probe: probe}
}

// budgetMicros is the spend the gateway budget recorded at its org level.
func (g *budgetSpendGateway) budgetMicros() int64 {
	total, _ := g.tracker.GetSpend("org", "")
	return int64(math.Round(total * 1e6))
}

// creditsMicros is what credits charged the org's managed account.
func (g *budgetSpendGateway) creditsMicros(t *testing.T) int64 {
	t.Helper()
	acct, err := g.ledger.Account(context.Background(), "org-m")
	if err != nil {
		t.Fatal(err)
	}
	if acct.HeldMicros != 0 {
		t.Fatalf("account still holds %d micros after the request", acct.HeldMicros)
	}
	return acct.SpentMicros
}

// assertBudgetEqualsSettled checks that credits charged the managed request
// and that the budget recorded exactly that charge.
func (g *budgetSpendGateway) assertBudgetEqualsSettled(t *testing.T, row string) {
	t.Helper()
	charged := g.creditsMicros(t)
	recorded := g.budgetMicros()
	t.Logf("MONEY %s: credits charged %d micros, budget recorded %d micros", row, charged, recorded)
	if charged <= 0 {
		t.Fatalf("%s: credits charged %d micros, want a managed charge", row, charged)
	}
	if recorded != charged {
		t.Errorf("%s: budget recorded %d micros, credits charged %d micros; the budget must record what credits charged", row, recorded, charged)
	}
	if obs := g.probe.observations(); len(obs) != 1 || obs[0].billed != charged {
		t.Errorf("%s: request evidence = %+v, want one request billed %d", row, obs, charged)
	}
}

// (a) A managed stream the request's deadline cuts before its usage chunk.
func TestBudgetRecordsSettledSpendManagedStreamDeadlineCut(t *testing.T) {
	for _, surface := range managedSurfaces {
		t.Run(surface, func(t *testing.T) {
			g := newBudgetSpendGateway(t, managedOptIn(), 1000)
			atHoldHangingUpstream(g.managedTestGateway, g.managed, true)

			atHoldStreamToEnd(t, g.managedTestGateway, surface, atHoldStreamBody(surface), map[string]string{"x-agentcc-request-timeout": "300"})

			g.assertBudgetEqualsSettled(t, "(a) deadline cut before usage "+surface)
		})
	}
}

// (b) A managed stream the upstream drops before its usage chunk.
func TestBudgetRecordsSettledSpendManagedStreamUpstreamDrop(t *testing.T) {
	for _, surface := range managedSurfaces {
		t.Run(surface, func(t *testing.T) {
			g := newBudgetSpendGateway(t, managedOptIn(), 1000)
			atHoldDroppingUpstream(g.managedTestGateway, g.managed)

			atHoldStreamToEnd(t, g.managedTestGateway, surface, atHoldStreamBody(surface), nil)

			g.assertBudgetEqualsSettled(t, "(b) upstream drop before usage "+surface)
		})
	}
}

// (c) A managed stream that completes with its usage.
func TestBudgetRecordsSettledSpendManagedStreamCompleted(t *testing.T) {
	for _, surface := range managedSurfaces {
		t.Run(surface, func(t *testing.T) {
			g := newBudgetSpendGateway(t, managedOptIn(), 1000)

			atHoldStreamToEnd(t, g.managedTestGateway, surface, atHoldStreamBody(surface), nil)

			g.assertBudgetEqualsSettled(t, "(c) completed stream "+surface)
		})
	}
}

// (d) A managed non-stream request that is answered.
func TestBudgetRecordsSettledSpendManagedNonStream(t *testing.T) {
	g := newBudgetSpendGateway(t, managedOptIn(), 1000)

	if w := g.chat(t, chatBody("anthropic/claude-sonnet-5.5"), nil); w.Code != http.StatusOK {
		t.Fatalf("status = %d body %s", w.Code, w.Body)
	}

	g.assertBudgetEqualsSettled(t, "(d) non-stream")
}

// (d') A managed non-stream request the request's deadline cuts after the
// upstream has it is charged at its hold; the budget records that charge.
func TestBudgetRecordsSettledSpendManagedNonStreamDeadlineCut(t *testing.T) {
	g := newBudgetSpendGateway(t, managedOptIn(), 1000)
	atHoldHangingUpstream(g.managedTestGateway, g.managed, false)

	if w := g.chat(t, chatBody("anthropic/claude-sonnet-5.5"), map[string]string{"x-agentcc-request-timeout": "300"}); w.Code == http.StatusOK {
		t.Fatalf("a cut call answered 200: %s", w.Body)
	}

	g.assertBudgetEqualsSettled(t, "(d') non-stream deadline cut")
}

// (e) A managed stream its caller stops before the usage chunk is charged
// on the visible-text estimate; the budget records the same estimate.
func TestBudgetRecordsSettledSpendManagedStreamCallerStop(t *testing.T) {
	for _, surface := range managedSurfaces {
		t.Run(surface, func(t *testing.T) {
			g := newBudgetSpendGateway(t, managedOptIn(), 1000)
			atHoldHangingUpstream(g.managedTestGateway, g.managed, true)

			atHoldStreamAndLeave(t, g.managedTestGateway, surface, atHoldStreamBody(surface))

			g.assertBudgetEqualsSettled(t, "(e) caller stop "+surface)
		})
	}
}

// (f) A managed stream the upstream drops after its usage chunk is charged
// on the reported usage; the budget records the same.
func TestBudgetRecordsSettledSpendManagedStreamCutAfterUsage(t *testing.T) {
	for _, surface := range managedSurfaces {
		t.Run(surface, func(t *testing.T) {
			g := newBudgetSpendGateway(t, managedOptIn(), 1000)
			answer := upstreamStream(func(w http.ResponseWriter, _ *http.Request, model string) {
				w.Header().Set("Content-Type", "text/event-stream")
				fmt.Fprintf(w, "data: {\"id\":\"c1\",\"object\":\"chat.completion.chunk\",\"model\":%q,\"choices\":[{\"index\":0,\"delta\":{\"role\":\"assistant\",\"content\":\"partial answer\"}}]}\n\n", model)
				fmt.Fprintf(w, "data: {\"id\":\"c1\",\"object\":\"chat.completion.chunk\",\"model\":%q,\"choices\":[],\"usage\":{\"prompt_tokens\":1000,\"completion_tokens\":500,\"total_tokens\":1500,\"cost\":%g}}\n\n", model, upstreamCost)
				if f, ok := w.(http.Flusher); ok {
					f.Flush()
				}
				panic(http.ErrAbortHandler)
			})
			g.managed.streamWith.Store(&answer)

			atHoldStreamToEnd(t, g.managedTestGateway, surface, atHoldStreamBody(surface), nil)

			g.assertBudgetEqualsSettled(t, "(f) cut after usage "+surface)
		})
	}
}

// (g) A stream on the org's own key, cut or completed, never reaches the
// managed ledger, and the budget records what the cost plugin priced, as it
// always has.
func TestBudgetRecordsOwnKeyStreamUnchanged(t *testing.T) {
	ownKey := func() *tenant.OrgConfig {
		return &tenant.OrgConfig{
			Providers: map[string]*tenant.ProviderConfig{
				"operator": {APIKey: "org-operator-key", APIFormat: "openai", Models: []string{"org-model"}, Enabled: true},
			},
		}
	}
	for _, cut := range []bool{true, false} {
		t.Run(fmt.Sprintf("cut=%v", cut), func(t *testing.T) {
			g := newBudgetSpendGateway(t, ownKey(), 1000)
			if cut {
				atHoldDroppingUpstream(g.managedTestGateway, g.operator)
			}

			atHoldStreamToEnd(t, g.managedTestGateway, "/v1/chat/completions", `{"model":"org-model","stream":true,"messages":[{"role":"user","content":"hi"}]}`, nil)

			if g.operator.calls() != 1 || g.managed.calls() != 0 {
				t.Fatalf("operator calls = %d, managed calls = %d; want one own-key call", g.operator.calls(), g.managed.calls())
			}
			if charged := g.creditsMicros(t); charged != 0 {
				t.Fatalf("an own-key stream charged the managed account %d micros", charged)
			}
			obs := g.probe.observations()
			if len(obs) != 1 || obs[0].mode == "managed" || obs[0].billed != 0 {
				t.Fatalf("own-key request evidence = %+v, want one request, not managed, nothing billed", obs)
			}
			var priced int64
			if obs[0].cost != "" {
				var usd float64
				if _, err := fmt.Sscan(obs[0].cost, &usd); err != nil {
					t.Fatalf("cost metadata %q: %v", obs[0].cost, err)
				}
				priced = models.SpendMicros(usd)
			}
			recorded := g.budgetMicros()
			t.Logf("MONEY (g) own key cut=%v: credits charged 0 micros, cost priced %d micros, budget recorded %d micros", cut, priced, recorded)
			if recorded != priced {
				t.Errorf("own key cut=%v: budget recorded %d micros, the cost plugin priced %d", cut, recorded, priced)
			}
		})
	}
}

// (h) After a managed stream is cut before its usage and charged at its
// hold, the next request's budget check sees that charge: with a limit above
// the visible-text estimate and below the hold, the org's gateway budget and
// its own org budget each refuse the next request.
func TestBudgetLimitOnNextRequestSeesSettledSpend(t *testing.T) {
	const limit = 0.001 // above the estimate (~111 micros), below the hold (~43025 micros)
	cases := map[string]func() (*tenant.OrgConfig, float64){
		"gateway budget": func() (*tenant.OrgConfig, float64) { return managedOptIn(), limit },
		"org budget": func() (*tenant.OrgConfig, float64) {
			cfg := managedOptIn()
			cfg.Budgets = &tenant.BudgetsConfig{Enabled: true, OrgLimit: limit, HardLimit: true, DefaultPeriod: "monthly"}
			return cfg, 1000
		},
	}
	for name, build := range cases {
		t.Run(name, func(t *testing.T) {
			cfg, gatewayLimit := build()
			g := newBudgetSpendGateway(t, cfg, gatewayLimit)
			atHoldHangingUpstream(g.managedTestGateway, g.managed, true)

			atHoldStreamToEnd(t, g.managedTestGateway, "/v1/chat/completions", atHoldStreamBody("/v1/chat/completions"), map[string]string{"x-agentcc-request-timeout": "300"})

			charged := g.creditsMicros(t)
			if charged <= int64(limit*1e6) {
				t.Fatalf("credits charged %d micros, want the hold, above the %v limit", charged, limit)
			}
			g.managed.streamWith.Store(nil)

			w := g.chat(t, chatBody("anthropic/claude-sonnet-5.5"), nil)
			t.Logf("MONEY (h) %s: credits charged %d micros, budget recorded %d micros, next request status %d", name, charged, g.budgetMicros(), w.Code)
			if w.Code == http.StatusOK {
				t.Errorf("%s: the next request was admitted after a %d micro charge against a %v limit; the budget did not see the settled charge", name, charged, limit)
			}
			if g.managed.calls() != 1 {
				t.Errorf("upstream calls = %d, want 1 (the next request refused before dispatch)", g.managed.calls())
			}
		})
	}
}
