package agentbudget

import (
	"fmt"
	"net/http"
	"os"
	"strconv"
	"strings"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/auth"
	"github.com/futureagi/agentcc-gateway/internal/billing"
	"github.com/futureagi/agentcc-gateway/internal/models"
	capbudget "github.com/futureagi/agentcc-gateway/internal/plugins/budget"
	"github.com/futureagi/agentcc-gateway/internal/redisstate"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

// A call over its cap is clamped to fit when that leaves at least 256 output
// tokens, and refused below that: agent_call_cap_exceeded when a per-call cap
// binds, agent_budget_exhausted when the run's budget does.
func TestCallCapClampAt256Boundary(t *testing.T) {
	store, _, _ := testStore(t)
	p := testPlugin(store, cardTokens, nil)
	// "hi" is 8 input tokens: 8 × $1/M + n × $10/M, so 256 tokens cost
	// 2,568 micros and 255 tokens 2,558.
	for _, c := range []struct {
		name               string
		maxCost, budget    float64
		completionOnly     bool
		wantClamp          int
		wantCode, wantFrom string
	}{
		{name: "per-call cap fits 256", maxCost: 0.002568, budget: -1, wantClamp: 256},
		{name: "per-call cap fits 255", maxCost: 0.002567, budget: -1, wantCode: CodeCallCapExceeded, wantFrom: models.LimitSourceCallCap},
		{name: "run budget fits 256", maxCost: -1, budget: 0.002568, wantClamp: 256},
		{name: "run budget fits 255", maxCost: -1, budget: 0.002567, wantCode: CodeBudgetExhausted, wantFrom: models.LimitSourceAgentBudget},
		{name: "max_completion_tokens clamped", maxCost: 0.005, budget: -1, completionOnly: true, wantClamp: 499},
		{name: "fits as sent", maxCost: 0.02, budget: -1},
	} {
		t.Run(c.name, func(t *testing.T) {
			rc := inRun(call(t, 1000), "run-"+t.Name(), c.budget)
			if c.completionOnly {
				rc.Request.MaxCompletionTokens, rc.Request.MaxTokens = rc.Request.MaxTokens, nil
			}
			if c.maxCost >= 0 {
				rc.Agent.MaxCostUSD = &c.maxCost
			}
			apiErr := admit(p, rc, nil)
			if c.wantCode != "" {
				meta := wantRefusal(t, apiErr, http.StatusPaymentRequired, c.wantCode, c.wantFrom)
				if meta["required_usd"] != 0.010008 {
					t.Fatalf("required_usd %v, want the unclamped worst case 0.010008", meta["required_usd"])
				}
				if *rc.Request.MaxTokens != 1000 {
					t.Fatalf("a refused call's max_tokens changed to %d", *rc.Request.MaxTokens)
				}
				return
			}
			if apiErr != nil {
				t.Fatalf("refused: %v", apiErr)
			}
			got := rc.Request.MaxTokens
			if c.completionOnly {
				if got != nil {
					t.Fatalf("max_tokens set to %d on a max_completion_tokens call", *got)
				}
				got = rc.Request.MaxCompletionTokens
			}
			if c.wantClamp == 0 {
				if *got != 1000 || header(rc, HeaderMaxTokensClamped) != "" {
					t.Fatalf("a call within its cap was clamped to %d", *got)
				}
				return
			}
			if *got != c.wantClamp || header(rc, HeaderMaxTokensClamped) != fmt.Sprint(c.wantClamp) {
				t.Fatalf("clamped to %d (header %q), want %d", *got, header(rc, HeaderMaxTokensClamped), c.wantClamp)
			}
		})
	}
}

// The hook sets rc.Billing.CallCapUSD to the lowest present term:
// max-cost-usd, budget-remaining-usd, the scope's room and the org's
// managed_models.max_call_cost_usd.
func TestCallCapIsTheLowestTerm(t *testing.T) {
	store, _, _ := testStore(t)
	p := testPlugin(store, cardFee10k, nil)
	f := func(v float64) *float64 { return &v }
	maxCall := &tenant.OrgConfig{ManagedModels: &tenant.ManagedModelsConfig{MaxCallCostUSD: f(0.03)}}
	for _, c := range []struct {
		name                       string
		maxCost, remaining, budget *float64
		cfg                        *tenant.OrgConfig
		want                       *float64
	}{
		{name: "no term", want: nil},
		{name: "max-cost-usd", maxCost: f(0.04), want: f(0.04)},
		{name: "budget-remaining-usd", maxCost: f(0.04), remaining: f(0.035), want: f(0.035)},
		{name: "org max_call_cost_usd", maxCost: f(0.04), cfg: maxCall, want: f(0.03)},
		{name: "scope room", maxCost: f(0.04), budget: f(0.02), cfg: maxCall, want: f(0.02)},
	} {
		t.Run(c.name, func(t *testing.T) {
			rc := inRun(call(t, 0), "run-"+t.Name(), -1)
			rc.Agent.MaxCostUSD, rc.Agent.BudgetRemainingUSD, rc.Agent.BudgetUSD = c.maxCost, c.remaining, c.budget
			if apiErr := p.CallCap(rc, c.cfg); apiErr != nil {
				t.Fatal(apiErr)
			}
			got := rc.Billing.CallCapUSD
			if (got == nil) != (c.want == nil) || (got != nil && *got != *c.want) {
				t.Fatalf("CallCapUSD %v, want %v", deref(got), deref(c.want))
			}
		})
	}
}

func deref(p *float64) any {
	if p == nil {
		return nil
	}
	return *p
}

// An unpriced model under a cap is refused with call_cap_unenforceable unless
// routing.agents.unpriced_under_cap=allow; with no cap it is held at 0.
func TestCallCapUnpricedUnderCap(t *testing.T) {
	store, _, _ := testStore(t)
	allow := &tenant.OrgConfig{Routing: &tenant.RoutingConfig{Agents: &tenant.AgentsConfig{UnpricedUnderCap: "allow"}}}
	for _, c := range []struct {
		name   string
		budget float64
		cfg    *tenant.OrgConfig
		want   string
	}{{"capped", 0.05, nil, CodeCallCapUnenforceable}, {"capped allowed", 0.05, allow, ""}, {"no cap", -1, nil, ""}} {
		t.Run(c.name, func(t *testing.T) {
			p := testPlugin(store, cardTokens, c.cfg)
			rc := inRun(call(t, 0), "run-"+t.Name(), c.budget)
			rc.Request.Model = "unpriced"
			apiErr := admit(p, rc, c.cfg)
			if c.want != "" {
				wantRefusal(t, apiErr, http.StatusPaymentRequired, c.want, models.LimitSourceCallCap)
				return
			}
			if apiErr != nil {
				t.Fatal(apiErr)
			}
			if st := peek(t, store, "run-"+t.Name()); st.HeldMicros != 0 {
				t.Fatalf("an unpriced call held %d", st.HeldMicros)
			}
		})
	}
}

// A call on an own key that omits max_tokens and fits its cost cap, its run budget and
// the org's limit goes out without one, as it came. The default output is only what it
// counts for. When that does not fit, the call gets the largest limit that does.
func TestCallCapLeavesAnOmittedMaxTokensOut(t *testing.T) {
	perCall, low := 0.10, 0.01
	orgCap := func(usd *float64) *tenant.OrgConfig {
		return &tenant.OrgConfig{ManagedModels: &tenant.ManagedModelsConfig{MaxCallCostUSD: usd}}
	}
	for _, c := range []struct {
		name      string
		card      models.PriceCard
		maxCost   *float64
		budget    float64
		cfg       *tenant.OrgConfig
		maxTokens int
		wantMax   int
		clamped   bool
	}{
		{name: "per-call cap", card: cardTokens, maxCost: &perCall, budget: -1},
		{name: "run budget", card: cardTokens, budget: 0.10},
		{name: "the org's limit", card: cardTokens, budget: -1, cfg: orgCap(&perCall)},
		{name: "uncapped", card: cardTokens, budget: -1},
		{name: "request-fee-only card", card: cardFee10k, maxCost: &perCall, budget: -1},
		{name: "explicit max_tokens within cap preserved", card: cardTokens, maxCost: &perCall, budget: -1, maxTokens: 1000, wantMax: 1000},
		{name: "per-call cap below the default", card: cardTokens, maxCost: &low, budget: -1, wantMax: 999, clamped: true},
		{name: "the org's limit below the default", card: cardTokens, budget: -1, cfg: orgCap(&low), wantMax: 999, clamped: true},
	} {
		t.Run(c.name, func(t *testing.T) {
			p := testPlugin(nil, c.card, c.cfg)
			rc := call(t, c.maxTokens)
			if c.budget >= 0 {
				inRun(rc, "run-"+t.Name(), c.budget)
			}
			rc.Agent.MaxCostUSD = c.maxCost
			if apiErr := admit(p, rc, c.cfg); apiErr != nil {
				t.Fatalf("admit refused: %v", apiErr)
			}
			if got := header(rc, HeaderMaxTokensClamped); (got != "") != c.clamped {
				t.Fatalf("clamped header %q, want one: %v", got, c.clamped)
			}
			if c.wantMax == 0 {
				if rc.Request.MaxTokens != nil {
					t.Fatalf("max_tokens = %d, want nil", *rc.Request.MaxTokens)
				}
				return
			}
			if rc.Request.MaxTokens == nil || *rc.Request.MaxTokens != c.wantMax {
				var got any
				if rc.Request.MaxTokens != nil {
					got = *rc.Request.MaxTokens
				}
				t.Fatalf("max_tokens = %v, want %d", got, c.wantMax)
			}
		})
	}
	t.Run("nil request under cap does not panic", func(t *testing.T) {
		p := testPlugin(nil, cardTokens, nil)
		rc := call(t, 0)
		rc.Request = nil
		rc.Agent.MaxCostUSD = &perCall
		if apiErr := admit(p, rc, nil); apiErr != nil {
			t.Fatalf("admit refused: %v", apiErr)
		}
		// Also cover direct fit with nil Request and populated token card.
		st := &runState{pol: policy{maxCallMicros: 100_000}}
		e := &estimate{micros: 1_000, card: cardTokens, priced: true, maxOut: 4096}
		if apiErr := p.fit(rc, st, e); apiErr != nil {
			t.Fatalf("fit refused: %v", apiErr)
		}
		setMaxTokens(nil, 4096)
	})
}

// A prompt that reaches a dearer price step is clamped by that step's rates.
func TestCallCapClampOnAPriceStep(t *testing.T) {
	store, _, _ := testStore(t)
	card := cardTokens
	step := cardTokens
	step.Completion *= 4
	card.Steps = &models.PriceSteps{List: []models.PriceStep{{UTCStart: 100, UTCEnd: 200, Card: step}}}
	rc := inRun(call(t, 1000), "run-step", -1)
	maxCost := 0.020008
	rc.Agent.MaxCostUSD = &maxCost
	if apiErr := admit(testPlugin(store, card, nil), rc, nil); apiErr != nil {
		t.Fatalf("refused: %v", apiErr)
	}
	// 8 input tokens at $1/M leave $0.02 for output at $40/M.
	if got := *rc.Request.MaxTokens; got != 500 {
		t.Fatalf("clamped to %d, want 500", got)
	}
	// On an own key the gateway's estimate of 8 tokens decides whether the prompt
	// reaches the step, and not the most that it can count as.
	card.OwnKey = true
	card.Steps = &models.PriceSteps{List: []models.PriceStep{{MinPromptTokens: 20, Card: step}}}
	rc, maxCost = inRun(call(t, 1000), "run-own-key", -1), 0.020008
	rc.Agent.MaxCostUSD = &maxCost
	if apiErr := admit(testPlugin(store, card, nil), rc, nil); apiErr != nil {
		t.Fatalf("refused: %v", apiErr)
	}
	if got := *rc.Request.MaxTokens; got != 1000 {
		t.Fatalf("own key clamped to %d, want the caller's 1000", got)
	}
}

// A call over its own budget is told to lower max_tokens when one output token
// fits, also where the gateway does not lower it: below 256 tokens, on an
// inclusive card and under a strict daily cap.
func TestCallBudgetSaysWhenALowerMaxTokensFits(t *testing.T) {
	card := cardTokens
	card.Source = models.PriceSourceCatalog
	image := models.PriceCard{Completion: 1e-5, Inclusive: &models.InclusivePrice{Model: "m",
		Prompt: "0.000001", Completion: "0.00001", ContextLimit: 100000, OutputLimit: 65536, TextOutput: true}}
	for _, tc := range []struct {
		name      string
		card      models.PriceCard
		maxTokens int
		strict    bool
	}{
		{"fewer than 256 tokens", card, 200, false},
		{"an inclusive card", image, 1000, false},
		{"a strict daily cap", card, 1000, true},
	} {
		for _, fits := range []bool{true, false} {
			t.Run(fmt.Sprintf("%s/one token fits %t", tc.name, fits), func(t *testing.T) {
				rc := call(t, tc.maxTokens)
				rc.EndpointType = "chat"
				rc.Billing.EndpointSet = []models.EndpointRef{{Price: tc.card}}
				if tc.strict {
					strictDailyCap(t, rc)
				}
				p := testPlugin(nil, tc.card, nil)
				budget := 0.000001
				if one := call(t, 1); fits {
					one.Billing.EndpointSet = rc.Billing.EndpointSet
					budget = billing.MicrosToUSD(p.estimate(one, &runState{}).micros + 1)
				}
				rc.Agent.BudgetUSD = &budget
				refusal := admit(p, rc, nil)
				wantRefusal(t, refusal, http.StatusPaymentRequired, CodeBudgetExhausted, models.LimitSourceAgentBudget)
				want := "Raise the budget or choose a cheaper model."
				if fits {
					want = "Raise the budget, lower max_tokens or choose a cheaper model."
				}
				if !strings.HasSuffix(refusal.Message, "). "+want) {
					t.Errorf("message %q, want it to end with %q", refusal.Message, want)
				}
			})
		}
	}
}

// strictDailyCap holds rc on a strict daily cap of $1 for its key.
func strictDailyCap(t *testing.T, rc *models.RequestContext) {
	t.Helper()
	_, _, prefix := testStore(t) // skips without Redis, and deletes the keys
	db, _ := strconv.Atoi(os.Getenv("TEST_REDIS_DB"))
	client, err := redisstate.NewClient(redisstate.Config{Address: os.Getenv("TEST_REDIS_ADDR"), DB: db, Timeout: time.Second})
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { client.Close() })
	limit := 1.0
	cfg := &tenant.OrgConfig{Budgets: &tenant.BudgetsConfig{Enabled: true, AdmissionCapsEnabled: true, PolicyRevision: 1, NoMaxTokens: "clamp",
		KeyIDs: map[string]*tenant.AdmissionCapConfig{"key-a": {Limit: &limit, ActivatedAt: "2026-10-27T00:00:00Z"}}}}
	a, refusal := capbudget.ResolveAdmission(auth.Identity{OrgID: testOrg, KeyID: "key-a"}, cfg, time.Now().Add(time.Minute))
	if refusal != nil {
		t.Fatal(refusal)
	}
	capbudget.BindAdmission(rc, a)
	rc.Metadata["auth_key_id"] = "key-a"
	if refusal := capbudget.QualifyCapChat(rc, nil, 0, 4096); refusal != nil {
		t.Fatal(refusal)
	}
	daily := capbudget.New(nil, nil, false, nil)
	daily.SetCapStore(redisstate.NewCapHoldStore(client, prefix))
	if refusal := daily.ProcessRequest(bg, rc).Error; refusal != nil {
		t.Fatal(refusal)
	}
}
