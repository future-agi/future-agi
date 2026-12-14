package server

import (
	"context"
	"encoding/json"
	"fmt"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/auth"
	budgetpkg "github.com/futureagi/agentcc-gateway/internal/budget"
	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/modeldb"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
	authplugin "github.com/futureagi/agentcc-gateway/internal/plugins/auth"
	budgetplugin "github.com/futureagi/agentcc-gateway/internal/plugins/budget"
	costplugin "github.com/futureagi/agentcc-gateway/internal/plugins/cost"
	rbacplugin "github.com/futureagi/agentcc-gateway/internal/plugins/rbac"
	"github.com/futureagi/agentcc-gateway/internal/providers"
	rbacpkg "github.com/futureagi/agentcc-gateway/internal/rbac"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

// alias-target-guard R1: the gateway's own (global) provider failover runs a
// router.Select of its own on the requested name, with a strategy instance
// of its own, and its first attempt is never admitted. With round-robin over
// two targets of an alias, route resolution judges one target (key ACL,
// access groups, RBAC and per-model budgets on the requested and the routed
// model) while the failover dispatches the other, judged by nobody, and books
// its spend under it.
//
// The fixture: OLD has two routing.targets, A on provider A sent as NEW_A and
// B on provider B sent as NEW_B. The caller may use OLD and NEW_A, never
// NEW_B. The resolution router and the failover router keep separate
// round-robin counters; a request refused at resolution (it judged B)
// advances only the first, so from then on the failover's first pick is the
// target resolution did not judge. Every alias request must be served by A
// (or answer A's error, or be refused as B is when resolution judged B), and
// B's upstream must never be called. Spend is booked under the model sent.

const (
	o1057Old   = "o1057-alias-old"
	o1057NewA  = "o1057-new-a"
	o1057NewB  = "o1057-new-b"
	o1057ProvA = "o1057-prov-a"
	o1057ProvB = "o1057-prov-b"
	o1057Org   = "o1057-org"
	// o1057CostUSD is one answer's price: 1,000 tokens in and 1,000 out at
	// $2/M each.
	o1057CostUSD = 0.004
	// o1057Requests alias requests per case: the first is served by A, the
	// second is resolved to B (refused), the third and fourth meet a failover
	// whose round-robin is one step behind resolution's.
	o1057Requests = 4
)

// o1057Upstream is one provider's loopback host: it records the model of
// every call and answers each with 200 (okAnswer) or with fail.
type o1057Upstream struct {
	*httptest.Server
	mu   sync.Mutex
	seen []string
	fail int
}

func startO1057Upstream(t *testing.T, fail int) *o1057Upstream {
	t.Helper()
	u := &o1057Upstream{fail: fail}
	u.Server = httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Method != http.MethodPost {
			w.Header().Set("Content-Type", "application/json")
			fmt.Fprint(w, `{"object":"list","data":[]}`)
			return
		}
		var body struct {
			Model  string `json:"model"`
			Stream bool   `json:"stream"`
		}
		_ = json.NewDecoder(r.Body).Decode(&body)
		u.mu.Lock()
		u.seen = append(u.seen, body.Model)
		u.mu.Unlock()
		if u.fail != 0 {
			w.Header().Set("Content-Type", "application/json")
			w.WriteHeader(u.fail)
			fmt.Fprint(w, `{"error":{"message":"fixture upstream failure","type":"server_error"}}`)
			return
		}
		okAnswer(w, r.URL.Path, body.Model, body.Stream)
	}))
	t.Cleanup(u.Close)
	return u
}

func (u *o1057Upstream) calls() []string {
	u.mu.Lock()
	defer u.mu.Unlock()
	return append([]string(nil), u.seen...)
}

type o1057Setup struct {
	keys   []config.AuthKeyConfig
	auth   bool // auth on even with no keys (a license-authorized caller)
	rbac   *config.RBACConfig
	groups config.AccessGroupsConfig
	// budget is the global tracker's config; nil gives an org level with no
	// cap, so spend can always be read.
	budget *config.BudgetsConfig
	// tenant runs the per-org (hierarchical) budget instead of the global
	// tracker.
	tenant *tenant.Store
	failA  int // the status A's upstream answers every call with; 0 is 200
	// mixed makes A serve OLD by its own name (no model_override) while B
	// overrides it: a model_map name mixing same-name and override targets.
	mixed bool
	// bFirst lists B before A, so resolution's first pick is B.
	bFirst bool
}

type o1057Gateway struct {
	srv     *Server
	a, b    *o1057Upstream
	tracker *budgetpkg.Tracker
	// servedA is the model A is sent for OLD: NEW_A, or OLD when mixed.
	servedA string
}

func newO1057Gateway(t *testing.T, s o1057Setup) *o1057Gateway {
	t.Helper()
	g := &o1057Gateway{a: startO1057Upstream(t, s.failA), b: startO1057Upstream(t, 0), servedA: o1057NewA}
	cfg := config.DefaultConfig()
	off := false
	modelsA := []string{o1057NewA}
	targetA := config.RoutingTargetConfig{Provider: o1057ProvA, ModelOverride: o1057NewA}
	if s.mixed {
		modelsA = []string{o1057Old, o1057NewA}
		targetA.ModelOverride = ""
		g.servedA = o1057Old
	}
	targetB := config.RoutingTargetConfig{Provider: o1057ProvB, ModelOverride: o1057NewB}
	cfg.Providers[o1057ProvA] = config.ProviderConfig{APIFormat: "openai", BaseURL: g.a.URL, APIKey: "fixture-a", Models: modelsA, AutoDiscover: &off, Local: &off}
	cfg.Providers[o1057ProvB] = config.ProviderConfig{APIFormat: "openai", BaseURL: g.b.URL, APIKey: "fixture-b", Models: []string{o1057NewB}, AutoDiscover: &off, Local: &off}
	targets := []config.RoutingTargetConfig{targetA, targetB}
	if s.bFirst {
		targets = []config.RoutingTargetConfig{targetB, targetA}
	}
	cfg.Routing.DefaultStrategy = "round-robin"
	cfg.Routing.Targets = map[string][]config.RoutingTargetConfig{o1057Old: targets}
	cfg.Routing.Failover = config.FailoverConfig{Enabled: true, MaxAttempts: 3, OnStatusCodes: []int{http.StatusTooManyRequests, http.StatusInternalServerError, http.StatusBadGateway, http.StatusServiceUnavailable}}
	cfg.Routing.CircuitBreaker = config.CircuitBreakerConfig{Enabled: false}
	if s.groups != nil {
		cfg.Routing.AccessGroups = s.groups
	}
	if len(s.keys) > 0 || s.auth {
		cfg.Auth.Enabled = true
		cfg.Auth.Keys = s.keys
	}
	rate := 2e-6
	price := func() config.ModelOverrideConfig {
		return config.ModelOverrideConfig{Mode: "chat", Pricing: &config.PricingOverrideConfig{InputPerToken: &rate, OutputPerToken: &rate}}
	}
	cfg.ModelDatabase.Overrides = map[string]config.ModelOverrideConfig{o1057Old: price(), o1057NewA: price(), o1057NewB: price()}
	mdb := testModelDBPtr()
	mdb.Store(modeldb.New(nil, ConvertModelOverrides(cfg.ModelDatabase.Overrides)))
	registry, err := providers.NewRegistry(cfg)
	if err != nil {
		t.Fatalf("registry: %v", err)
	}
	t.Cleanup(func() { registry.Close() })

	var keyStore *auth.KeyStore
	plugins := []pipeline.Plugin{costplugin.New(true, mdb.Load, nil, nil)}
	if cfg.Auth.Enabled {
		keyStore = auth.NewKeyStore(cfg.Auth)
		plugins = append(plugins, authplugin.New(keyStore, true))
	}
	if s.rbac != nil {
		plugins = append(plugins, rbacplugin.New(rbacpkg.NewStore(*s.rbac), true))
	}
	if s.tenant != nil {
		plugins = append(plugins, budgetplugin.New(nil, budgetplugin.NewPricingLookup(nil), false, s.tenant))
	} else {
		bc := config.BudgetsConfig{Enabled: true, DefaultPeriod: "total", Org: &config.BudgetLevelConfig{Limit: 1000}}
		if s.budget != nil {
			bc = *s.budget
		}
		g.tracker = budgetpkg.NewTracker(bc)
		plugins = append(plugins, budgetplugin.New(g.tracker, budgetplugin.NewPricingLookup(nil), true, nil))
	}
	g.srv = New(cfg, "", registry, pipeline.NewEngine(plugins...), keyStore, nil, nil, nil, mdb, nil, nil)
	releaseTestServer(t, g.srv)
	g.srv.ready.Store(true)
	return g
}

// o1057Caller sends one chat request as a caller: an API key, a license's
// context, or neither (keyless).
type o1057Caller struct {
	name string
	key  string
	ctx  func(*testing.T) context.Context
}

func (g *o1057Gateway) chat(t *testing.T, c o1057Caller, model string, stream bool) *httptest.ResponseRecorder {
	t.Helper()
	body := fmt.Sprintf(`{"model":%q,"stream":%t,"messages":[{"role":"user","content":"hi"}]}`, model, stream)
	ctx := context.Background()
	if c.ctx != nil {
		ctx = c.ctx(t)
	}
	r := httptest.NewRequest(http.MethodPost, "/v1/chat/completions", strings.NewReader(body)).WithContext(ctx)
	r.Header.Set("Content-Type", "application/json")
	if c.key != "" {
		r.Header.Set("Authorization", "Bearer "+c.key)
	}
	w := httptest.NewRecorder()
	g.srv.httpServer.Handler.ServeHTTP(w, r)
	return w
}

// o1057Want is what every alias request of a denial case may answer.
type o1057Want struct {
	// served is the status of a request resolution judged on A: 200 served
	// by A, or A's own error when A fails.
	served int
	// denied is the status of a request resolution judged on B: the direct
	// denial's.
	denied int
}

// expectAlias sends o1057Requests alias requests for OLD as c and checks
// each answer, then that B (denied to c) was never called and that every
// answer A served was booked under the model A was sent.
func (g *o1057Gateway) expectAlias(t *testing.T, c o1057Caller, want o1057Want, stream bool) {
	t.Helper()
	bBefore, aBefore := len(g.b.calls()), len(g.a.calls())
	var spendBefore map[string]float64
	if g.tracker != nil {
		_, spendBefore = g.tracker.GetSpend("org", "")
	}
	servedByA := 0
	for i := 0; i < o1057Requests; i++ {
		w := g.chat(t, c, o1057Old, stream)
		provider := w.Header().Get("x-agentcc-provider")
		switch {
		case w.Code == want.served && want.served == http.StatusOK:
			if provider != o1057ProvA || (!stream && o1057ResponseModel(w) != g.servedA) {
				t.Errorf("request %d: served by provider %q as model %q, want %q as %q (the target the route judged): %.300s", i+1, provider, o1057ResponseModel(w), o1057ProvA, g.servedA, w.Body)
			} else {
				servedByA++
			}
		case w.Code == want.served:
			servedByA++ // A's own error, its failover hop to B refused
		case w.Code == want.denied:
		default:
			t.Errorf("request %d: status %d (provider %q), want %d (A) or %d (resolution judged B): %.300s", i+1, w.Code, provider, want.served, want.denied, w.Body)
		}
	}
	if got := g.b.calls()[bBefore:]; len(got) != 0 {
		t.Errorf("provider B, whose %s the caller is denied, got %d calls %q; want none", o1057NewB, len(got), got)
	}
	if len(g.a.calls()) == aBefore || servedByA == 0 {
		t.Errorf("A was called %d times and answered %d requests; want the route's judged target to answer", len(g.a.calls())-aBefore, servedByA)
	}
	if g.tracker == nil || want.served != http.StatusOK {
		return
	}
	_, spend := g.tracker.GetSpend("org", "")
	if d := spend[o1057NewB] - spendBefore[o1057NewB]; d != 0 {
		t.Errorf("org per-model spend under %s grew by $%.6f, want nothing booked under the denied model: %v", o1057NewB, d, spend)
	}
	wantA := spendBefore[g.servedA] + float64(servedByA)*o1057CostUSD
	if models.SpendMicros(spend[g.servedA]) != models.SpendMicros(wantA) {
		t.Errorf("org per-model spend under %s = $%.6f, want $%.6f for the %d answers A served: %v", g.servedA, spend[g.servedA], wantA, servedByA, spend)
	}
}

func o1057ResponseModel(w *httptest.ResponseRecorder) string {
	var resp struct {
		Model string `json:"model"`
	}
	_ = json.Unmarshal(w.Body.Bytes(), &resp)
	return resp.Model
}

// o1057Denial is one way the caller is denied NEW_B (and allowed OLD and
// NEW_A), and the gateway setup that makes it.
type o1057Denial struct {
	name   string
	caller o1057Caller
	setup  func() o1057Setup
	denied int
}

func o1057InternalKey(name string, meta map[string]string, allowed ...string) config.AuthKeyConfig {
	return config.AuthKeyConfig{Name: name, Key: "fixture-" + name, Owner: "fixture-owner", KeyType: "internal", Metadata: meta, Models: allowed}
}

func o1057Denials() []o1057Denial {
	anyProvider := "providers:*"
	oldA := []string{"models:" + o1057Old, "models:" + o1057NewA, anyProvider}
	roleRBAC := func(def string) *config.RBACConfig {
		return &config.RBACConfig{Enabled: true, DefaultRole: def, Roles: map[string]config.RBACRoleConfig{
			"old-a":  {Permissions: oldA},
			"member": {Permissions: []string{"models:*", anyProvider}},
			"nobody": {Permissions: []string{}},
		}, Teams: map[string]config.RBACTeamConfig{
			"team-old-a": {Role: "member", Models: []string{o1057Old, o1057NewA}},
		}}
	}
	key := func(name string) o1057Caller { return o1057Caller{name: "internal_key", key: "fixture-" + name} }
	keyless := o1057Caller{name: "keyless"}
	licensed := o1057Caller{name: "license", ctx: licenseAuthorizedContext}
	capB := func(levels func(config.BudgetLevelConfig) config.BudgetsConfig) *config.BudgetsConfig {
		bc := levels(config.BudgetLevelConfig{Limit: 1000, PerModel: map[string]float64{o1057NewB: 0.003}})
		return &bc
	}
	return []o1057Denial{
		{"internal_key/rbac_role", key("role"), func() o1057Setup {
			return o1057Setup{keys: []config.AuthKeyConfig{o1057InternalKey("role", map[string]string{"role": "old-a"})}, rbac: roleRBAC("nobody")}
		}, http.StatusForbidden},
		{"internal_key/rbac_team", key("team"), func() o1057Setup {
			return o1057Setup{keys: []config.AuthKeyConfig{o1057InternalKey("team", map[string]string{"team": "team-old-a"})}, rbac: roleRBAC("nobody")}
		}, http.StatusForbidden},
		{"internal_key/allowed_models", key("models"), func() o1057Setup {
			return o1057Setup{keys: []config.AuthKeyConfig{o1057InternalKey("models", nil, o1057Old, o1057NewA)}}
		}, http.StatusForbidden},
		{"internal_key/access_group", key("group"), func() o1057Setup {
			return o1057Setup{keys: []config.AuthKeyConfig{o1057InternalKey("group", map[string]string{"access_groups": "old-a"})},
				groups: config.AccessGroupsConfig{"old-a": {Models: []string{o1057Old, o1057NewA}}}}
		}, http.StatusForbidden},
		{"internal_key/key_per_model_budget", key("budget"), func() o1057Setup {
			return o1057Setup{keys: []config.AuthKeyConfig{o1057InternalKey("budget", nil)}, budget: capB(func(lc config.BudgetLevelConfig) config.BudgetsConfig {
				return config.BudgetsConfig{Enabled: true, DefaultPeriod: "total", Org: &config.BudgetLevelConfig{Limit: 1000},
					Keys: map[string]config.BudgetLevelConfig{"budget": lc}}
			})}
		}, http.StatusTooManyRequests},
		{"internal_key/org_per_model_budget", key("org-budget"), func() o1057Setup {
			store := tenant.NewStore()
			_ = store.Set(o1057Org, &tenant.OrgConfig{Budgets: &tenant.BudgetsConfig{Enabled: true, DefaultPeriod: "total",
				Keys: map[string]*tenant.BudgetLevelConfig{"org-budget": {Limit: 1000, PerModel: map[string]float64{o1057NewB: 0.003}}}}})
			return o1057Setup{keys: []config.AuthKeyConfig{o1057InternalKey("org-budget", map[string]string{"org_id": o1057Org})}, tenant: store}
		}, http.StatusTooManyRequests},
		{"license/access_group", licensed, func() o1057Setup {
			return o1057Setup{auth: true, keys: []config.AuthKeyConfig{o1057InternalKey("unused", nil)},
				groups: config.AccessGroupsConfig{"internal": {Models: []string{o1057Old, o1057NewA}}}}
		}, http.StatusForbidden},
		{"license/rbac_default_role", licensed, func() o1057Setup {
			return o1057Setup{auth: true, keys: []config.AuthKeyConfig{o1057InternalKey("unused", nil)}, rbac: roleRBAC("old-a")}
		}, http.StatusForbidden},
		{"keyless/rbac_default_role", keyless, func() o1057Setup {
			return o1057Setup{rbac: roleRBAC("old-a")}
		}, http.StatusForbidden},
		{"keyless/org_per_model_budget", keyless, func() o1057Setup {
			return o1057Setup{budget: capB(func(lc config.BudgetLevelConfig) config.BudgetsConfig {
				return config.BudgetsConfig{Enabled: true, DefaultPeriod: "total", Org: &lc}
			})}
		}, http.StatusTooManyRequests},
	}
}

// exhaustB spends NEW_B's $0.003 per-model cap with one direct request (no
// failover: NEW_B has one provider), so every later route judged on NEW_B is
// refused by the budget.
func (g *o1057Gateway) exhaustB(t *testing.T, c o1057Caller) {
	t.Helper()
	if w := g.chat(t, c, o1057NewB, false); w.Code != http.StatusOK {
		t.Fatalf("direct %s to spend its cap: status %d, want 200: %s", o1057NewB, w.Code, w.Body)
	}
	if w := g.chat(t, c, o1057NewB, false); w.Code != http.StatusTooManyRequests {
		t.Fatalf("direct %s past its cap: status %d, want 429: %s", o1057NewB, w.Code, w.Body)
	}
}

func (d o1057Denial) budget() bool { return d.denied == http.StatusTooManyRequests }

// TestOME1057FailoverJudgedTarget is the R1 RED: with failover on and
// round-robin over OLD's two targets, no request of a caller denied NEW_B may
// reach B, whatever denies it, and each one A serves is booked under A's
// model.
func TestOME1057FailoverJudgedTarget(t *testing.T) {
	for _, d := range o1057Denials() {
		for _, shape := range []struct {
			name   string
			mixed  bool
			stream bool
		}{
			{"override_targets", false, false},
			{"model_map_mixed_targets", true, false},
			{"override_targets_stream", false, true},
		} {
			if shape.stream && d.caller.name == "license" {
				continue // the license callers are covered non-streaming
			}
			t.Run(d.name+"/"+shape.name, func(t *testing.T) {
				s := d.setup()
				s.mixed = shape.mixed
				g := newO1057Gateway(t, s)
				if d.budget() {
					g.exhaustB(t, d.caller)
				}
				g.expectAlias(t, d.caller, o1057Want{served: http.StatusOK, denied: d.denied}, shape.stream)
			})
		}
	}
}

// TestOME1057FailoverJudgedTargetFails is the R1 RED when A, the judged
// target, fails: the failover may not hop to B, denied to the caller, and
// the answer is A's own error (a direct NEW_A request's).
func TestOME1057FailoverJudgedTargetFails(t *testing.T) {
	for _, d := range o1057Denials() {
		if d.budget() {
			continue // a spent NEW_B cap is covered with A healthy
		}
		t.Run(d.name, func(t *testing.T) {
			s := d.setup()
			s.failA = http.StatusBadGateway
			g := newO1057Gateway(t, s)
			direct := g.chat(t, d.caller, o1057NewA, false)
			if direct.Code < 500 {
				t.Fatalf("direct %s on a failing A: status %d, want A's 5xx: %s", o1057NewA, direct.Code, direct.Body)
			}
			g.expectAlias(t, d.caller, o1057Want{served: direct.Code, denied: d.denied}, false)
		})
	}
}

// TestOME1057FailoverPins are the controls, unchanged by the fix.
func TestOME1057FailoverPins(t *testing.T) {
	// A caller allowed all three names is served through failover as
	// before, by either target, and each answer is booked under the model
	// that served it.
	t.Run("allowed_both_served", func(t *testing.T) {
		for _, stream := range []bool{false, true} {
			t.Run(fmt.Sprintf("stream_%t", stream), func(t *testing.T) {
				g := newO1057Gateway(t, o1057Setup{
					keys: []config.AuthKeyConfig{o1057InternalKey("all", map[string]string{"role": "all"})},
					rbac: &config.RBACConfig{Enabled: true, DefaultRole: "nobody", Roles: map[string]config.RBACRoleConfig{
						"all": {Permissions: []string{"models:" + o1057Old, "models:" + o1057NewA, "models:" + o1057NewB, "providers:*"}},
					}},
				})
				c := o1057Caller{key: "fixture-all"}
				byModel := map[string]int{}
				for i := 0; i < o1057Requests; i++ {
					w := g.chat(t, c, o1057Old, stream)
					if w.Code != http.StatusOK {
						t.Fatalf("request %d: status %d, want 200: %s", i+1, w.Code, w.Body)
					}
					switch w.Header().Get("x-agentcc-provider") {
					case o1057ProvA:
						byModel[o1057NewA]++
					case o1057ProvB:
						byModel[o1057NewB]++
					default:
						t.Errorf("request %d served by %q", i+1, w.Header().Get("x-agentcc-provider"))
					}
				}
				if a, b := len(g.a.calls()), len(g.b.calls()); a+b != o1057Requests || a != byModel[o1057NewA] {
					t.Errorf("upstream calls A=%d B=%d, want one per request as answered (%v)", a, b, byModel)
				}
				if stream {
					return // stream spend is booked after the body is read
				}
				_, spend := g.tracker.GetSpend("org", "")
				for m, n := range byModel {
					if models.SpendMicros(spend[m]) != models.SpendMicros(float64(n)*o1057CostUSD) {
						t.Errorf("org per-model spend %v, want $%.6f under %s", spend, float64(n)*o1057CostUSD, m)
					}
				}
			})
		}
	})
	// A direct NEW_B request of a caller denied NEW_B is refused as before,
	// and reaches no upstream.
	for _, d := range o1057Denials() {
		t.Run("direct_new_b_refused/"+d.name, func(t *testing.T) {
			g := newO1057Gateway(t, d.setup())
			if d.budget() {
				g.exhaustB(t, d.caller)
			}
			before := len(g.b.calls())
			if w := g.chat(t, d.caller, o1057NewB, false); w.Code != d.denied {
				t.Errorf("direct %s: status %d, want %d: %s", o1057NewB, w.Code, d.denied, w.Body)
			}
			if got := g.b.calls()[before:]; len(got) != 0 || len(g.a.calls()) != 0 {
				t.Errorf("refused direct request reached an upstream: A %q, B %q", g.a.calls(), got)
			}
		})
	}
	// When resolution judges B itself (B listed first), the alias is refused
	// with the direct denial's status, and reaches no upstream.
	for _, d := range o1057Denials() {
		t.Run("judged_primary_b_refused/"+d.name, func(t *testing.T) {
			s := d.setup()
			s.bFirst = true
			g := newO1057Gateway(t, s)
			if d.budget() {
				g.exhaustB(t, d.caller)
			}
			before := len(g.b.calls())
			if w := g.chat(t, d.caller, o1057Old, false); w.Code != d.denied {
				t.Errorf("alias judged on B: status %d, want %d: %s", w.Code, d.denied, w.Body)
			}
			if got := g.b.calls()[before:]; len(got) != 0 || len(g.a.calls()) != 0 {
				t.Errorf("refused alias reached an upstream: A %q, B %q", g.a.calls(), got)
			}
		})
	}
}
