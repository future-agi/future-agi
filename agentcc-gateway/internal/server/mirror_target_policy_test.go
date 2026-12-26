package server

import (
	"context"
	"io"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
	"time"

	budgettracker "github.com/futureagi/agentcc-gateway/internal/budget"
	"github.com/futureagi/agentcc-gateway/internal/cache"
	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
	authplugin "github.com/futureagi/agentcc-gateway/internal/plugins/auth"
	budgetplugin "github.com/futureagi/agentcc-gateway/internal/plugins/budget"
	cacheplugin "github.com/futureagi/agentcc-gateway/internal/plugins/cache"
	rbacplugin "github.com/futureagi/agentcc-gateway/internal/plugins/rbac"
	rbacpkg "github.com/futureagi/agentcc-gateway/internal/rbac"
	"github.com/futureagi/agentcc-gateway/internal/routing"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

// mirrorGateway answers "fallback" and mirrors to "m-shadow" at "shadow" and to
// "m-control" at "control". "judged" is a routing name of m-shadow.
type mirrorGateway struct {
	srv             *Server
	gateway         *httptest.Server
	answers         *fallbackUpstream
	tracker         *budgettracker.Tracker
	shadow, control chan struct{}
}

const (
	mirrorShadow  = `{"target_provider":"shadow","target_model":"m-shadow"}`
	mirrorJudged  = `{"target_model":"judged"}`
	mirrorControl = `{"target_provider":"control","target_model":"m-control"}`
)

// newMirrorGateway gives the key a limit for each model of perModel, a role
// with permissions (nil: no role check), and runs extra after the budgets. A
// call costs $3.
func newMirrorGateway(t *testing.T, perModel map[string]float64, permissions []string, groups config.AccessGroupsConfig, adjust func(*config.Config), extra ...pipeline.Plugin) *mirrorGateway {
	t.Helper()
	g := &mirrorGateway{shadow: make(chan struct{}, 8), control: make(chan struct{}, 8)}
	upstream := func(got chan struct{}) string {
		s := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
			if r.Method != http.MethodPost {
				return
			}
			got <- struct{}{}
			writeProbeResponse(w, false, "mirrored")
		}))
		t.Cleanup(s.Close)
		return s.URL
	}
	shadowURL, controlURL := upstream(g.shadow), upstream(g.control)
	g.srv, g.gateway, g.answers = newFallbackAdmissionServerWith(t, false, false, nil, nil, func(cfg *config.Config) {
		cfg.Providers["shadow"] = config.ProviderConfig{BaseURL: shadowURL, APIFormat: "openai", Models: []string{"m-shadow"}}
		cfg.Providers["control"] = config.ProviderConfig{BaseURL: controlURL, APIFormat: "openai", Models: []string{"m-control"}}
		cfg.Routing.Targets = map[string][]config.RoutingTargetConfig{"judged": {{Provider: "shadow", ModelOverride: "m-shadow"}}}
		cfg.Routing.AccessGroups = groups
		if adjust != nil {
			adjust(cfg)
		}
	})
	if groups != nil {
		g.srv.handlers.accessGroupChecker = routing.NewAccessGroupChecker(groups)
	}
	hard := true
	g.tracker = budgettracker.NewTracker(config.BudgetsConfig{Enabled: true, DefaultPeriod: "monthly",
		Keys: map[string]config.BudgetLevelConfig{"synthetic": {Limit: 1000, Hard: &hard, PerModel: perModel}}})
	budget := budgetplugin.New(g.tracker, budgetplugin.NewPricingLookup(nil), true, nil)
	budget.SetAdmissionEstimator(func(context.Context, *models.RequestContext, budgetplugin.Attempt) budgetplugin.CallEstimate {
		return budgetplugin.CallEstimate{State: budgetplugin.Estimated, USD: 3}
	})
	plugins := []pipeline.Plugin{authplugin.New(g.srv.keyStore, true), budget}
	if permissions != nil {
		plugins = append(plugins, rbacplugin.New(rbacpkg.NewStore(config.RBACConfig{Enabled: true, DefaultRole: "restricted",
			Roles: map[string]config.RBACRoleConfig{"restricted": {Permissions: permissions}}}), true))
	}
	g.srv.handlers.engine = pipeline.NewEngine(append(plugins, extra...)...)
	return g
}

// chat sends a chat for model with the mirror rules given.
func (g *mirrorGateway) chat(t *testing.T, model string, rules ...string) (int, string) {
	t.Helper()
	req, err := http.NewRequest(http.MethodPost, g.gateway.URL+"/v1/chat/completions",
		strings.NewReader(`{"model":"`+model+`","messages":[{"role":"user","content":"probe"}]}`))
	if err != nil {
		t.Fatal(err)
	}
	req.Header.Set("Content-Type", "application/json")
	req.Header.Set("Authorization", "Bearer "+fallbackAdmissionKey)
	if len(rules) > 0 {
		req.Header.Set("x-agentcc-config", `{"mirror":{"rules":[`+strings.Join(rules, ",")+`]}}`)
	}
	resp, err := (&http.Client{Timeout: 5 * time.Second}).Do(req)
	if err != nil {
		t.Error(err)
		return 0, ""
	}
	defer resp.Body.Close()
	body, _ := io.ReadAll(resp.Body)
	return resp.StatusCode, string(body)
}

// wantMirrored waits for the call to the control, whose rule is the last one,
// and tells whether the shadow was called before or soon after, as wanted.
func (g *mirrorGateway) wantMirrored(t *testing.T, want bool) {
	t.Helper()
	select {
	case <-g.control: // the last rule was sent, so the others were judged
	case <-time.After(3 * time.Second):
		t.Fatal("the control was not mirrored")
	}
	mirrored := false
	wait := 100 * time.Millisecond
	if want {
		wait = 3 * time.Second
	}
	select {
	case <-g.shadow:
		mirrored = true
	case <-time.After(wait):
	}
	if mirrored != want {
		t.Errorf("mirrored = %t, want %t", mirrored, want)
	}
}

// refusedEarlier marks provider as refused before the call is sent.
type refusedEarlier struct {
	refusingPlugin
	provider string
}

func (p *refusedEarlier) ProcessRequest(_ context.Context, rc *models.RequestContext) pipeline.PluginResult {
	rc.RefusedFallbackProvider = p.provider
	return pipeline.ResultContinue()
}

// A mirror's target is held to the access rules of the key and to what is spent
// and held of its models, not to what the mirrored call would cost.
func TestMirrorTargetIsHeldToAccessAndSpend(t *testing.T) {
	key := func(edit func(*config.AuthKeyConfig)) func(*config.Config) {
		return func(cfg *config.Config) { edit(&cfg.Auth.Keys[0]) }
	}
	inGroup := key(func(k *config.AuthKeyConfig) { k.Metadata["access_groups"] = "tier" })
	group := func(models ...string) config.AccessGroupsConfig {
		return config.AccessGroupsConfig{"tier": {Models: append(models, "fallback", "m-control")}}
	}
	allModels := []string{"models:*"}
	limit := func(model string, usd float64) map[string]float64 { return map[string]float64{model: usd} }
	for _, tc := range []struct {
		name        string
		adjust      func(*config.Config)
		groups      config.AccessGroupsConfig
		permissions []string
		perModel    map[string]float64
		spent, held map[string]float64
		extra       []pipeline.Plugin
		rules       []string
		mirrored    bool
	}{
		{name: "no rule against it", mirrored: true},
		{name: "in the key's access group", adjust: inGroup, groups: group("m-shadow"), mirrored: true},
		{name: "not in the key's access group", adjust: inGroup, groups: group()},
		{name: "among the key's models", adjust: key(func(k *config.AuthKeyConfig) { k.Models = []string{"fallback", "m-control", "m-shadow"} }), mirrored: true},
		{name: "not among the key's models", adjust: key(func(k *config.AuthKeyConfig) { k.Models = []string{"fallback", "m-control"} })},
		{name: "among the key's providers", adjust: key(func(k *config.AuthKeyConfig) { k.Providers = []string{"shared", "control", "shadow"} }), mirrored: true},
		{name: "not among the key's providers", adjust: key(func(k *config.AuthKeyConfig) { k.Providers = []string{"shared", "control"} })},
		{name: "a provider of the role", permissions: append([]string{"providers:*"}, allModels...), mirrored: true},
		{name: "not a provider of the role", permissions: append([]string{"providers:shared", "providers:control"}, allModels...)},
		{name: "not a model of the role", permissions: []string{"providers:*", "models:fallback", "models:m-control"}},
		{name: "a provider refused earlier in the call", extra: []pipeline.Plugin{&refusedEarlier{provider: "shadow"}}},
		{name: "a provider refused for the rule before", extra: []pipeline.Plugin{&firstCallProviderRefusal{provider: "shadow"}}, rules: []string{mirrorShadow, mirrorShadow}},
		{name: "its limit is spent", perModel: limit("m-shadow", 5), spent: limit("m-shadow", 5)},
		{name: "less is left than a call costs", perModel: limit("m-shadow", 5), spent: limit("m-shadow", 4), mirrored: true},
		{name: "other calls hold a part of its limit", perModel: limit("m-shadow", 5), held: limit("m-shadow", 4), mirrored: true},
		{name: "other calls hold all of its limit", perModel: limit("m-shadow", 5), held: limit("m-shadow", 5)},
		{name: "under a routing name", perModel: limit("judged", 5), rules: []string{mirrorJudged}, mirrored: true},
		{name: "the limit of its routing name is spent", perModel: limit("judged", 5), spent: limit("judged", 5), rules: []string{mirrorJudged}},
		{name: "less is left of its routing name than a call costs", perModel: limit("judged", 2), rules: []string{mirrorJudged}, mirrored: true},
		{name: "its own limit is spent, under a routing name", perModel: map[string]float64{"judged": 5, "m-shadow": 5}, spent: limit("m-shadow", 5), rules: []string{mirrorJudged}},
	} {
		t.Run(tc.name, func(t *testing.T) {
			g := newMirrorGateway(t, tc.perModel, tc.permissions, tc.groups, tc.adjust, tc.extra...)
			for model, usd := range tc.spent {
				g.tracker.RecordSpend("", "", "synthetic", model, nil, usd)
			}
			for model, usd := range tc.held {
				_, hold := g.tracker.ReserveBudget("", "", "synthetic", model, nil, usd)
				defer hold.Release()
			}
			rules := tc.rules
			if rules == nil {
				rules = []string{mirrorShadow}
			}
			if status, body := g.chat(t, "fallback", append(rules, mirrorControl)...); status != http.StatusOK {
				t.Fatalf("the call itself ended with %d: %s", status, body)
			}
			g.wantMirrored(t, tc.mirrored)
		})
	}
}

// An answer from the cache is mirrored like the provider's answer before it,
// though the budget plugin does not run for it.
func TestCachedAnswerIsMirroredLikeTheFirst(t *testing.T) {
	for spent, mirrored := range map[float64]bool{4: true, 5: false} {
		g := newMirrorGateway(t, map[string]float64{"m-shadow": 5}, nil, nil, nil, cacheplugin.NewFromStore(cache.NewStore(10), time.Minute))
		g.srv.handlers.tenantStore.Set("fallback-org", &tenant.OrgConfig{Cache: &tenant.CacheConfig{Enabled: true}})
		g.tracker.RecordSpend("", "", "synthetic", "m-shadow", nil, spent)
		for range 2 {
			if status, body := g.chat(t, "fallback", mirrorShadow, mirrorControl); status != http.StatusOK || !strings.Contains(body, "fallback-served") {
				t.Fatalf("the call itself ended with %d: %s", status, body)
			}
			g.wantMirrored(t, mirrored)
		}
		g.answers.mu.Lock()
		if n := len(g.answers.models); n != 1 {
			t.Errorf("the provider answered %d calls, want the second answer from the cache", n)
		}
		g.answers.mu.Unlock()
		wantNothingHeld(t, g.tracker, "m-shadow", 5-spent)
	}
}

// whileJudged runs do when a fallback or a mirror's target was judged by the
// plugins before it.
type whileJudged struct {
	refusingPlugin
	do func()
}

func (p *whileJudged) CheckHop(context.Context, *models.RequestContext, string, string) *models.APIError {
	p.do()
	return nil
}

// A call to a mirror's target is served while another call judges the target:
// the mirrored call is not billed, so it holds nothing of the target's limit.
func TestMirrorHoldsNoModelLimit(t *testing.T) {
	status, body, asked := 0, "", 0
	during := &whileJudged{}
	g := newMirrorGateway(t, map[string]float64{"m-shadow": 5}, nil, nil, nil, during)
	during.do = func() {
		asked++
		status, body = g.chat(t, "m-shadow")
	}
	if got, answer := g.chat(t, "fallback", mirrorShadow); got != http.StatusOK {
		t.Fatalf("the call itself ended with %d: %s", got, answer)
	}
	for range 2 { // the call to the target, then the mirrored one
		select {
		case <-g.shadow:
		case <-time.After(3 * time.Second):
			t.Fatalf("a call of $3 to a mirror's target = %d with a limit of $5: %s", status, body)
		}
	}
	if status != http.StatusOK || asked != 1 {
		t.Errorf("the call to the target = %d after %d checks, want 200 after 1: %s", status, asked, body)
	}
	wantNothingHeld(t, g.tracker, "m-shadow", 5)
}
