package budget

import (
	"context"
	"strings"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

const holdRulesOrg, holdRulesKey = "org-holds", "key_holds"

func keyBudget(level *tenant.BudgetLevelConfig) *tenant.BudgetsConfig {
	level.Action = tenant.BudgetActionBlock
	return &tenant.BudgetsConfig{Enabled: true, DefaultPeriod: "daily",
		Keys: map[string]*tenant.BudgetLevelConfig{holdRulesKey: level}}
}

func holdRulesRC(model string) *models.RequestContext {
	return makeRC(model, "acme", map[string]string{"key_org_id": holdRulesOrg, "auth_key_id": holdRulesKey})
}

// admit sends one call and fails the test unless it is admitted.
func admit(t *testing.T, p *Plugin, rc *models.RequestContext) *models.RequestContext {
	t.Helper()
	if res := p.ProcessRequest(context.Background(), rc); res.Error != nil {
		t.Fatalf("refused: %d %s: %s", res.Error.Status, res.Error.Code, res.Error.Message)
	}
	return rc
}

func refuse(t *testing.T, p *Plugin, rc *models.RequestContext) *models.APIError {
	t.Helper()
	res := p.ProcessRequest(context.Background(), rc)
	if res.Error == nil {
		t.Fatal("admitted, want a refusal")
	}
	return res.Error
}

// wantRetry checks that a refusal says the budget is busy, not exhausted.
func wantRetry(t *testing.T, err *models.APIError) {
	t.Helper()
	if err.Status != 429 || err.Code != "budget_throttled" || err.Type != models.ErrTypeRateLimit || err.RetryAfterSec < 1 {
		t.Fatalf("got %d %s/%s Retry-After %d, want 429 budget_throttled with Retry-After", err.Status, err.Type, err.Code, err.RetryAfterSec)
	}
	if strings.Contains(err.Message, "exhausted") {
		t.Errorf("a refusal that clears on its own says the budget is exhausted: %s", err.Message)
	}
}

// settle ends rc as the gateway does: the response is recorded, then the
// request's finalizers run. An empty cost is a call the cost plugin found no
// price for.
func settle(p *Plugin, rc *models.RequestContext, cost string) {
	rc.Response = &models.ChatCompletionResponse{Usage: &models.Usage{PromptTokens: 100, CompletionTokens: 50}}
	if cost == "" {
		rc.Metadata["cost_source"] = string(models.CostSourceUnpriced)
	} else {
		rc.Metadata["cost"] = cost
	}
	p.ProcessResponse(context.Background(), rc)
	rc.RunFinalizers()
}

func keySpend(p *Plugin) float64 {
	total, _ := p.getCounterSpend(p.getOrgHierarchy(holdRulesOrg).getOrCreateCounter("key", holdRulesKey), "daily", p.clock())
	return total
}

// A model priced at 0, by the catalogue or by the org, is not unpriced.
func TestFreeModelIsNotMarkedUnpriced(t *testing.T) {
	for _, source := range []string{"catalogue", string(models.CostSourceOrgCustom)} {
		p := New(nil, testPricing(), false, testTenantStore(holdRulesOrg, keyBudget(&tenant.BudgetLevelConfig{Limit: 5})))
		p.SetAdmissionEstimator(fixedEstimate(0))
		first := admit(t, p, holdRulesRC("free"))
		rc := admit(t, p, holdRulesRC("free"))
		rc.Response = &models.ChatCompletionResponse{Usage: &models.Usage{PromptTokens: 100, CompletionTokens: 50}}
		rc.Metadata["cost_source"] = source
		p.ProcessResponse(context.Background(), rc)
		first.RunFinalizers()
		if rc.Metadata["budget_unpriced_warning"] != "" || keySpend(p) != 0 {
			t.Errorf("%s: marked %q, spend %v; want unmarked and $0", source, rc.Metadata["budget_unpriced_warning"], keySpend(p))
		}
	}
}

// One call larger than what is left passes; a second next to it waits.
func TestLoneCallLargerThanWhatIsLeft(t *testing.T) {
	p := New(nil, testPricing(), false, testTenantStore(holdRulesOrg, keyBudget(&tenant.BudgetLevelConfig{Limit: 0.02})))
	p.SetAdmissionEstimator(fixedEstimate(1.28))
	first := admit(t, p, holdRulesRC("m"))
	wantRetry(t, refuse(t, p, holdRulesRC("m")))
	settle(p, first, "0.01")
	settle(p, admit(t, p, holdRulesRC("m")), "0.01")
	if err := refuse(t, p, holdRulesRC("m")); err.Code != "org_budget_exceeded" {
		t.Errorf("a spent budget answered %s, want org_budget_exceeded", err.Code)
	}
}

// budgets.admission_estimate keeps its own rule: the lone call is refused,
// and so is a chat call with no price. An org price makes the same model pass.
func TestAdmissionEstimateStaysStrict(t *testing.T) {
	cfg := keyBudget(&tenant.BudgetLevelConfig{Limit: 0.02})
	cfg.AdmissionEstimate = true
	p := New(nil, testPricing(), false, testTenantStore(holdRulesOrg, cfg))
	chat := func() *models.RequestContext {
		rc := holdRulesRC("in-house")
		rc.EndpointType, rc.Request = "chat", &models.ChatCompletionRequest{Model: "in-house"}
		return rc
	}

	p.SetAdmissionEstimator(fixedEstimate(1.28))
	if err := refuse(t, p, chat()); err.Code != "org_budget_exceeded" {
		t.Errorf("code = %s, want org_budget_exceeded", err.Code)
	}
	p.SetAdmissionEstimator(stateEstimate(Unpriced))
	if err := refuse(t, p, chat()); err.Status != 400 || err.Code != "budget_unenforceable" {
		t.Errorf("unpriced: %d %s, want 400 budget_unenforceable", err.Status, err.Code)
	}
	p.SetAdmissionEstimator(fixedEstimate(0.01))
	settle(p, admit(t, p, chat()), "0.01")
}

// An estimate below the real cost lets the spend pass the limit by at most
// what the calls in flight were under-estimated by.
func TestUnderestimatedCallsOvershootIsBounded(t *testing.T) {
	p := New(nil, testPricing(), false, testTenantStore(holdRulesOrg, keyBudget(&tenant.BudgetLevelConfig{Limit: 1})))
	p.SetAdmissionEstimator(fixedEstimate(0.10))
	var open []*models.RequestContext
	for range 40 {
		rc := holdRulesRC("m")
		if res := p.ProcessRequest(context.Background(), rc); res.Error == nil {
			open = append(open, rc)
		}
	}
	if len(open) != 10 && len(open) != 9 { // ten holds of 0.10 may add up to just over 1 in floating point
		t.Fatalf("admitted %d at $0.10 under $1, want 10", len(open))
	}
	for _, rc := range open {
		settle(p, rc, "0.24")
	}
	if got, bound := keySpend(p), float64(len(open))*0.24+0.0001; got > bound {
		t.Errorf("spent $%v, want at most $%v", got, bound)
	}
	refuse(t, p, holdRulesRC("m"))
}

// Per-model limits of a level with no limit of its own hold no call, as in v1.68, until
// the budget says that they hold alone. Its spend is counted all the time.
func TestPerModelLimitsHoldAloneOnceTheBudgetSaysSo(t *testing.T) {
	f := false
	for name, tc := range map[string]struct {
		level   tenant.BudgetLevelConfig
		refused bool
	}{
		"saved before":             {tenant.BudgetLevelConfig{}, false},
		"saved before, throttle":   {tenant.BudgetLevelConfig{Action: tenant.BudgetActionThrottle}, false},
		"beside a limit":           {tenant.BudgetLevelConfig{Limit: 100}, true},
		"alone":                    {tenant.BudgetLevelConfig{PerModelAlone: true}, true},
		"alone, only warns":        {tenant.BudgetLevelConfig{PerModelAlone: true, Hard: &f}, false},
		"a tag budget saved since": {tenant.BudgetLevelConfig{RequestTags: true}, true},
	} {
		for group, put := range map[string]func(*tenant.BudgetsConfig, map[string]*tenant.BudgetLevelConfig){
			"teams": func(b *tenant.BudgetsConfig, l map[string]*tenant.BudgetLevelConfig) { b.Teams = l },
			"users": func(b *tenant.BudgetsConfig, l map[string]*tenant.BudgetLevelConfig) { b.Users = l },
			"keys":  func(b *tenant.BudgetsConfig, l map[string]*tenant.BudgetLevelConfig) { b.Keys = l },
			"tags":  func(b *tenant.BudgetsConfig, l map[string]*tenant.BudgetLevelConfig) { b.Tags = l },
		} {
			if tc.level.RequestTags && group != "tags" {
				continue
			}
			t.Run(name+", "+group, func(t *testing.T) {
				level := tc.level
				level.PerModel = map[string]float64{"dear": 0.5}
				cfg := &tenant.BudgetsConfig{Enabled: true, DefaultPeriod: "daily"}
				put(cfg, map[string]*tenant.BudgetLevelConfig{"one": &level, "season:winter": &level})
				p := New(nil, testPricing(), false, testTenantStore(holdRulesOrg, cfg))
				call := func() *models.RequestContext {
					return makeRC("dear", "acme", map[string]string{
						"key_org_id": holdRulesOrg, "key_team": "one", "auth_key_owner": "one", "auth_key_name": "one", "tag:season": "winter",
					})
				}
				settle(p, admit(t, p, call()), "0.35")
				settle(p, admit(t, p, call()), "0.35")
				if tc.refused {
					if err := refuse(t, p, call()); err.Code != "org_budget_exceeded" {
						t.Errorf("code = %s, want org_budget_exceeded", err.Code)
					}
				} else {
					for range 3 {
						settle(p, admit(t, p, call()), "0.35")
					}
				}
				other := call()
				other.Model = "cheap"
				if err := p.CheckHop(t.Context(), other, "", "dear"); (err != nil) != tc.refused {
					t.Errorf("a fallback to the model: %v, want refused=%v", err, tc.refused)
				}
			})
		}
	}
}

// A level with per-model limits that hold alone enforces them, at
// admission and on a fallback hop, and says nothing about a total.
func TestPerModelLimitsWithoutATotalLimit(t *testing.T) {
	p := New(nil, testPricing(), false, testTenantStore(holdRulesOrg, keyBudget(&tenant.BudgetLevelConfig{PerModelAlone: true, PerModel: map[string]float64{"dear": 1}})))
	p.SetAdmissionEstimator(fixedEstimate(0.6))

	first := admit(t, p, holdRulesRC("dear"))
	if first.Metadata["org_budget_warning"] != "" {
		t.Error("a level with no total limit warned about it")
	}
	wantRetry(t, refuse(t, p, holdRulesRC("dear")))
	settle(p, first, "1")
	if err := refuse(t, p, holdRulesRC("dear")); err.Code != "org_budget_exceeded" {
		t.Errorf("code = %s, want org_budget_exceeded", err.Code)
	}
	other := admit(t, p, holdRulesRC("cheap"))
	if other.Metadata["org_budget_warning"] != "" || other.Metadata["org_budget_remaining"] != "" {
		t.Errorf("a model with no limit carries %q/%q", other.Metadata["org_budget_warning"], other.Metadata["org_budget_remaining"])
	}
	if err := p.CheckHop(context.Background(), other, "", "dear"); err == nil {
		t.Error("a fallback reached a model whose limit is spent")
	}
	if err := p.CheckHop(context.Background(), other, "", "cheap"); err != nil {
		t.Errorf("a fallback to a model with no limit was refused: %s", err.Message)
	}
}

// A call with a price and no estimate holds budgets.default_hold_usd, with
// nothing spent yet and after a call that cost more than that.
func TestUnestimatedCallHoldsTheDefault(t *testing.T) {
	p := New(nil, testPricing(), false, testTenantStore(holdRulesOrg, keyBudget(&tenant.BudgetLevelConfig{Limit: 1})))
	p.SetAdmissionEstimator(stateEstimate(Unestimated))
	p.SetDefaultHold(0.125)
	var running []*models.RequestContext
	for range 8 {
		running = append(running, admit(t, p, holdRulesRC("scan")))
	}
	wantRetry(t, refuse(t, p, holdRulesRC("scan")))
	settle(p, running[0], "0.5")
	for _, rc := range running[1:] {
		rc.RunFinalizers()
	}
	for range 4 {
		admit(t, p, holdRulesRC("scan"))
	}
	wantRetry(t, refuse(t, p, holdRulesRC("scan")))
}

// A new period clears the spend. A call still in flight keeps its hold in the
// local counter, and giving it back leaves the holds of the new period.
func TestNewPeriodKeepsTheLocalHoldsInFlight(t *testing.T) {
	p := New(nil, testPricing(), false, testTenantStore(holdRulesOrg, keyBudget(&tenant.BudgetLevelConfig{Limit: 1})))
	now := time.Date(2026, 11, 29, 23, 59, 0, 0, time.UTC)
	p.now = func() time.Time { return now }
	p.SetAdmissionEstimator(fixedEstimate(0.4))
	settle(p, admit(t, p, holdRulesRC("m")), "0.5")
	old := admit(t, p, holdRulesRC("m"))

	now = now.Add(2 * time.Minute)
	bc := p.getOrgHierarchy(holdRulesOrg).getOrCreateCounter("key", holdRulesKey)
	if held, _ := bc.currentHeld("daily", now); held != 400_000 {
		t.Fatalf("after the roll-over held %d micros, want 400000", held)
	}
	admit(t, p, holdRulesRC("m")) // 0.4 + 0.4
	wantRetry(t, refuse(t, p, holdRulesRC("m")))
	old.RunFinalizers()
	if held, _ := bc.currentHeld("daily", now); held != 400_000 {
		t.Fatalf("held %d micros after the old call ended, want the new call's 400000", held)
	}
}

// A call whose answer a policy removed after the provider wrote it is booked at
// the tokens the provider counted, like one whose answer is delivered, and its
// hold ends.
func TestRemovedAnswerIsBookedAtItsUsage(t *testing.T) {
	usage := func() *models.Usage { return &models.Usage{PromptTokens: 1_000_000, CompletionTokens: 1_000_000} }
	spend := func(finish func(rc *models.RequestContext)) float64 {
		p := New(nil, testPricing(), false, testTenantStore(holdRulesOrg, keyBudget(&tenant.BudgetLevelConfig{Limit: 1000})))
		p.SetAdmissionEstimator(fixedEstimate(900))
		rc := admit(t, p, holdRulesRC("gpt-4o"))
		finish(rc)
		p.ProcessResponse(context.Background(), rc)
		rc.RunFinalizers()
		wantHeld(t, p, 0, nil)
		return keySpend(p)
	}
	want := spend(func(rc *models.RequestContext) { rc.Response = &models.ChatCompletionResponse{Usage: usage()} })
	if want <= 0 {
		t.Fatalf("a delivered answer booked $%v", want)
	}
	for name, finish := range map[string]func(rc *models.RequestContext){
		"withheld by a guardrail": func(rc *models.RequestContext) { rc.WithheldUsage = usage() },
		"removed after the usage was read": func(rc *models.RequestContext) {
			rc.Response = &models.ChatCompletionResponse{Usage: usage()}
			rc.CaptureProviderUsage()
			rc.Response = nil
		},
	} {
		if got := spend(finish); got != want {
			t.Errorf("%s: booked $%v, want $%v", name, got, want)
		}
	}
}

// Holds of many sizes that overlap leave nothing behind once all have ended,
// however they were ordered: a rest above 0 would refuse a call that runs
// alone.
func TestOverlappingHoldsLeaveNothingBehind(t *testing.T) {
	const calls = 200
	n := 0
	p := New(nil, testPricing(), false, testTenantStore(holdRulesOrg, keyBudget(&tenant.BudgetLevelConfig{Limit: 1e6, PerModel: map[string]float64{"m": 1e6}})))
	p.SetAdmissionEstimator(func(context.Context, *models.RequestContext, Attempt) CallEstimate {
		n++
		return CallEstimate{State: Estimated, USD: 0.01 + float64(n%37)/7}
	})
	var running []*models.RequestContext
	for range calls {
		running = append(running, admit(t, p, holdRulesRC("m")))
	}
	for i := range calls {
		running[i*89%calls].RunFinalizers()
	}
	held, byModel := p.getOrgHierarchy(holdRulesOrg).getOrCreateCounter("key", holdRulesKey).currentHeld("daily", p.clock())
	if held != 0 || byModel["m"] != 0 {
		t.Errorf("held %v in all and %v for the model with no call in flight", held, byModel["m"])
	}
}

// The estimate reads the whole request. While one call's is read, the org's
// other calls go on.
func TestAnEstimateDoesNotHoldUpTheOrgsOtherCalls(t *testing.T) {
	reading, read := make(chan struct{}), make(chan struct{})
	p := New(nil, testPricing(), false, testTenantStore(holdRulesOrg, keyBudget(&tenant.BudgetLevelConfig{Limit: 5})))
	p.SetAdmissionEstimator(func(_ context.Context, rc *models.RequestContext, _ Attempt) CallEstimate {
		if rc.Model == "large" {
			close(reading)
			<-read
		}
		return CallEstimate{State: Estimated, USD: 0.1}
	})
	send := func(model string) <-chan pipeline.PluginResult {
		done := make(chan pipeline.PluginResult, 1)
		go func() { done <- p.ProcessRequest(context.Background(), holdRulesRC(model)) }()
		return done
	}
	large := send("large")
	<-reading
	select {
	case res := <-send("small"):
		if res.Error != nil {
			t.Errorf("refused: %s", res.Error.Message)
		}
	case <-time.After(5 * time.Second):
		t.Error("a call waited for another one's estimate")
	}
	close(read)
	if res := <-large; res.Error != nil {
		t.Errorf("the large call was refused: %s", res.Error.Message)
	}
}
