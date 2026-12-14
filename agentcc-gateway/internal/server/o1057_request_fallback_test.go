package server

import (
	"encoding/json"
	"fmt"
	"io"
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

// alias-target-guard (fi-sec R2, P1 EXISTING, and F1): the body's models[] (request
// fallbacks, on by default when the org sets no switch) must not widen
// access. Every hop is judged on the model it sends with the same checks
// as the first target: the key's allowed_models and access groups, RBAC
// role models:<m> and team model lists, and per-model budgets (the global
// tracker and the org's hierarchical budgets). A hop that is itself an
// alias (routing.targets model_override) is judged on both names. A refused
// hop is skipped and never dispatched; with nothing left the request
// answers with its original error. A served hop's per-model spend is booked
// under the model that served.
//
// Two paths reach a hop:
//   - error time: the primary X answers 429 or 5xx and the chain moves on
//     (chat_nonstream.go / routed_stream.go -> admitModelFallback);
//   - resolution time: X has no provider and resolveProviderFor walks the
//     plan (handlers.go).

const (
	o57X        = "o1057-primary"        // served by o57-px, which fails with the case's status
	o57Unserved = "o1057-unserved"       // no provider serves it: resolution-time fallback
	o57Y        = "o1057-fallback"       // served by o57-py
	o57Z        = "o1057-second"         // served by o57-pz
	o57YA       = "o1057-fallback-alias" // routing.targets -> o57-py2 as o57Y2
	o57Y2       = "o1057-alias-target"   // served by o57-py2
	o57Key      = "o1057-caller"         // the caller's key name
	o57Org      = "org-o1057"            // the caller's org (tenant budgets)
	o57CallCost = 0.004                  // 1,000 in and 1,000 out at $2/M each
	o57Cap      = 0.003                  // a per-model cap one call exhausts
	o57Bearer   = "Bearer fixture-" + o57Key
)

// o57Upstream is one OpenAI-format host serving one model. It answers
// status (200 by default) and records every call's model.
type o57Upstream struct {
	*httptest.Server
	mu     sync.Mutex
	status int
	calls  []string
}

func startO57Upstream(t *testing.T) *o57Upstream {
	t.Helper()
	u := &o57Upstream{status: http.StatusOK}
	u.Server = httptest.NewServer(http.HandlerFunc(u.serve))
	t.Cleanup(u.Close)
	return u
}

func (u *o57Upstream) serve(w http.ResponseWriter, r *http.Request) {
	if r.Method != http.MethodPost {
		w.Header().Set("Content-Type", "application/json")
		io.WriteString(w, `{"object":"list","data":[]}`)
		return
	}
	var body struct {
		Model  string `json:"model"`
		Stream bool   `json:"stream"`
	}
	_ = json.NewDecoder(r.Body).Decode(&body)
	u.mu.Lock()
	u.calls = append(u.calls, body.Model)
	status := u.status
	u.mu.Unlock()
	if status != http.StatusOK {
		w.Header().Set("Content-Type", "application/json")
		w.WriteHeader(status)
		fmt.Fprintf(w, `{"error":{"message":"upstream says %d","type":"server_error"}}`, status)
		return
	}
	if body.Stream {
		w.Header().Set("Content-Type", "text/event-stream")
		fmt.Fprintf(w, "data: {\"id\":\"c1\",\"object\":\"chat.completion.chunk\",\"created\":1,\"model\":%q,\"choices\":[{\"index\":0,\"delta\":{\"role\":\"assistant\",\"content\":\"ok\"},\"finish_reason\":null}]}\n\n", body.Model)
		fmt.Fprintf(w, "data: {\"id\":\"c1\",\"object\":\"chat.completion.chunk\",\"created\":1,\"model\":%q,\"choices\":[{\"index\":0,\"delta\":{},\"finish_reason\":\"stop\"}],%s}\n\n", body.Model, okUsage)
		io.WriteString(w, "data: [DONE]\n\n")
		return
	}
	w.Header().Set("Content-Type", "application/json")
	fmt.Fprintf(w, `{"id":"c1","object":"chat.completion","created":1,"model":%q,"choices":[{"index":0,"message":{"role":"assistant","content":"ok"},"finish_reason":"stop"}],%s}`, body.Model, okUsage)
}

func (u *o57Upstream) count() int {
	u.mu.Lock()
	defer u.mu.Unlock()
	return len(u.calls)
}

type o57Setup struct {
	key       config.AuthKeyConfig
	rbac      *config.RBACConfig
	budget    *config.BudgetsConfig
	orgBudget *tenant.BudgetsConfig
	groups    config.AccessGroupsConfig
}

type o57Gateway struct {
	srv     *Server
	ups     map[string]*o57Upstream // by model served
	tracker *budgetpkg.Tracker
}

func newO57Gateway(t *testing.T, s o57Setup) *o57Gateway {
	t.Helper()
	g := &o57Gateway{ups: map[string]*o57Upstream{}}
	cfg := config.DefaultConfig()
	off := false
	rate := 2e-6
	cfg.ModelDatabase.Overrides = map[string]config.ModelOverrideConfig{}
	for provider, model := range map[string]string{"o57-px": o57X, "o57-py": o57Y, "o57-pz": o57Z, "o57-py2": o57Y2} {
		up := startO57Upstream(t)
		g.ups[model] = up
		cfg.Providers[provider] = config.ProviderConfig{APIFormat: "openai", BaseURL: up.URL, Models: []string{model}, AutoDiscover: &off, Local: &off}
		cfg.ModelDatabase.Overrides[model] = config.ModelOverrideConfig{Mode: "chat", Provider: provider,
			Pricing: &config.PricingOverrideConfig{InputPerToken: &rate, OutputPerToken: &rate}}
	}
	cfg.Routing.Targets = map[string][]config.RoutingTargetConfig{o57YA: {{Provider: "o57-py2", ModelOverride: o57Y2}}}
	if s.groups != nil {
		cfg.Routing.AccessGroups = s.groups
	}
	cfg.Auth.Enabled = true
	cfg.Auth.Keys = []config.AuthKeyConfig{s.key}

	mdb := testModelDBPtr()
	mdb.Store(modeldb.New(nil, ConvertModelOverrides(cfg.ModelDatabase.Overrides)))
	registry, err := providers.NewRegistry(cfg)
	if err != nil {
		t.Fatalf("registry: %v", err)
	}
	t.Cleanup(func() { registry.Close() })
	keyStore := auth.NewKeyStore(cfg.Auth)
	plugins := []pipeline.Plugin{costplugin.New(true, mdb.Load, nil, nil), authplugin.New(keyStore, true)}
	if s.rbac != nil {
		plugins = append(plugins, rbacplugin.New(rbacpkg.NewStore(*s.rbac), true))
	}
	if s.budget != nil {
		g.tracker = budgetpkg.NewTracker(*s.budget)
		plugins = append(plugins, budgetplugin.New(g.tracker, budgetplugin.NewPricingLookup(nil), true, nil))
	}
	if s.orgBudget != nil {
		store := tenant.NewStore()
		if err := store.Set(o57Org, &tenant.OrgConfig{Budgets: s.orgBudget}); err != nil {
			t.Fatal(err)
		}
		plugins = append(plugins, budgetplugin.New(nil, budgetplugin.NewPricingLookup(nil), false, store))
	}
	g.srv = New(cfg, "", registry, pipeline.NewEngine(plugins...), keyStore, nil, nil, nil, mdb, nil, nil)
	releaseTestServer(t, g.srv)
	g.srv.ready.Store(true)
	return g
}

// chat sends model with models[] fallbacks (none: no models field).
func (g *o57Gateway) chat(model string, fallbacks []string, stream bool) *httptest.ResponseRecorder {
	req := map[string]any{"model": model, "messages": []map[string]string{{"role": "user", "content": "hi"}}}
	if len(fallbacks) > 0 {
		req["models"] = fallbacks
	}
	if stream {
		req["stream"] = true
	}
	body, _ := json.Marshal(req)
	r := httptest.NewRequest(http.MethodPost, "/v1/chat/completions", strings.NewReader(string(body)))
	r.Header.Set("Content-Type", "application/json")
	r.Header.Set("Authorization", o57Bearer)
	w := httptest.NewRecorder()
	g.srv.httpServer.Handler.ServeHTTP(w, r)
	return w
}

// counts snapshots every upstream's call count.
func (g *o57Gateway) counts() map[string]int {
	out := map[string]int{}
	for m, u := range g.ups {
		out[m] = u.count()
	}
	return out
}

func (g *o57Gateway) delta(before map[string]int, model string) int {
	return g.ups[model].count() - before[model]
}

func o57Answer(w *httptest.ResponseRecorder) string {
	return fmt.Sprintf("status %d code %q: %.300s", w.Code, r7Code(w), w.Body.String())
}

// o57Deny is a way the caller may use some models and not another.
type o57Deny struct {
	name string
	// setup builds a caller allowed the allowed models and refused denied.
	setup func(allowed []string, denied string) o57Setup
	// exhaust: the refusal is a per-model budget a direct request spends.
	exhaust bool
}

func o57CallerKey(meta map[string]string, allowedModels ...string) config.AuthKeyConfig {
	return config.AuthKeyConfig{Name: o57Key, Key: "fixture-" + o57Key, Owner: "fixture-owner", KeyType: "internal", Metadata: meta, Models: allowedModels}
}

func o57ModelPerms(allowed []string) []string {
	perms := []string{"providers:*"}
	for _, m := range allowed {
		perms = append(perms, "models:"+m)
	}
	return perms
}

var o57Denials = []o57Deny{
	{name: "rbac_role", setup: func(allowed []string, _ string) o57Setup {
		return o57Setup{key: o57CallerKey(map[string]string{"role": "limited"}), rbac: &config.RBACConfig{
			Enabled: true, DefaultRole: "nobody",
			Roles: map[string]config.RBACRoleConfig{"limited": {Permissions: o57ModelPerms(allowed)}},
		}}
	}},
	{name: "rbac_team", setup: func(allowed []string, _ string) o57Setup {
		return o57Setup{key: o57CallerKey(map[string]string{"team": "team-limited"}), rbac: &config.RBACConfig{
			Enabled: true, DefaultRole: "nobody",
			Roles: map[string]config.RBACRoleConfig{"member": {Permissions: []string{"models:*", "providers:*"}}},
			Teams: map[string]config.RBACTeamConfig{"team-limited": {Role: "member", Models: allowed}},
		}}
	}},
	{name: "key_allowed_models", setup: func(allowed []string, _ string) o57Setup {
		return o57Setup{key: o57CallerKey(nil, allowed...)}
	}},
	{name: "key_access_group", setup: func(allowed []string, _ string) o57Setup {
		return o57Setup{key: o57CallerKey(map[string]string{"access_groups": "limited"}),
			groups: config.AccessGroupsConfig{"limited": {Models: allowed}}}
	}},
	{name: "budget_global_per_model", exhaust: true, setup: func(_ []string, denied string) o57Setup {
		return o57Setup{key: o57CallerKey(nil), budget: &config.BudgetsConfig{Enabled: true, DefaultPeriod: "total",
			Keys: map[string]config.BudgetLevelConfig{o57Key: {Limit: 1, PerModel: map[string]float64{denied: o57Cap}}}}}
	}},
	{name: "budget_org_per_model", exhaust: true, setup: func(_ []string, denied string) o57Setup {
		return o57Setup{key: o57CallerKey(map[string]string{"org_id": o57Org}), orgBudget: &tenant.BudgetsConfig{Enabled: true, DefaultPeriod: "total",
			Keys: map[string]*tenant.BudgetLevelConfig{o57Key: {Limit: 1, PerModel: map[string]float64{denied: o57Cap}}}}}
	}},
}

// o57Path is how the request reaches its fallback: the primary fails with
// status (error time), or the primary has no provider (resolution time).
type o57Path struct {
	name    string
	primary string
	status  int
}

var o57Paths = []o57Path{
	{"error_429", o57X, http.StatusTooManyRequests},
	{"error_500", o57X, http.StatusInternalServerError},
	{"resolution_time", o57Unserved, 0},
}

var o57Modes = []struct {
	name   string
	stream bool
}{{"nonstream", false}, {"stream", true}}

// newO57Case builds the caller's gateway for path and checks the controls
// that make a RED meaningful: the refused model, asked for directly
// (direct: o57Y, or the alias o57YA), is refused and reaches no upstream
// (watch: the model the refused hop would be sent as); a budget refusal is
// first spent by a direct request for the capped model (denied).
func newO57Case(t *testing.T, d o57Deny, allowed []string, denied, watch, direct string, path o57Path, stream bool) *o57Gateway {
	t.Helper()
	g := newO57Gateway(t, d.setup(allowed, denied))
	g.failPrimary(path)
	if d.exhaust {
		if w := g.chat(denied, nil, stream); w.Code != http.StatusOK {
			t.Fatalf("harness: spending %q's cap with a direct request: %s", denied, o57Answer(w))
		}
	}
	before := g.counts()
	if w := g.chat(direct, nil, stream); w.Code == http.StatusOK || g.delta(before, watch) != 0 {
		t.Fatalf("harness: the caller's direct request for %q must be refused before any upstream: %s, %d calls to %q",
			direct, o57Answer(w), g.delta(before, watch), watch)
	}
	return g
}

// expectOriginalError sends primary with models[] fallbacks and checks that
// denied's upstream is never called and the answer is the request's
// original error: at error time the one the primary answers with no
// models[]; at resolution time a refusal, never an answer.
func (g *o57Gateway) expectOriginalError(t *testing.T, path o57Path, fallbacks []string, denied string, stream bool) {
	t.Helper()
	control := g.chat(path.primary, nil, stream)
	if control.Code == http.StatusOK {
		t.Fatalf("harness: %q with no models[] was served: %s", path.primary, o57Answer(control))
	}
	before := g.counts()
	w := g.chat(path.primary, fallbacks, stream)
	if n := g.delta(before, denied); n != 0 {
		t.Errorf("refused hop: %q's upstream got %d calls, want 0 (models %v)", denied, n, fallbacks)
	}
	if w.Code == http.StatusOK {
		t.Errorf("refused hop served the request: %s; want the original error %s", o57Answer(w), o57Answer(control))
		return
	}
	if path.status != 0 && (w.Code != control.Code || r7Code(w) != r7Code(control)) {
		t.Errorf("answer %s, want the primary's original error %s", o57Answer(w), o57Answer(control))
	}
}

// TestOME1057RequestFallbackHopJudged: a caller allowed the primary but not
// the models[] fallback Y is never served by Y, on either path.
func TestOME1057RequestFallbackHopJudged(t *testing.T) {
	allowed := []string{o57X, o57Unserved}
	for _, d := range o57Denials {
		for _, path := range o57Paths {
			for _, mode := range o57Modes {
				t.Run(d.name+"/"+path.name+"/"+mode.name, func(t *testing.T) {
					g := newO57Case(t, d, allowed, o57Y, o57Y, o57Y, path, mode.stream)
					g.expectOriginalError(t, path, []string{o57Y}, o57Y, mode.stream)
				})
			}
		}
	}
}

// TestOME1057RequestFallbackAliasHopJudged (F1): the fallback YA is an alias
// that routing.targets sends as Y2. A caller allowed X and YA but not Y2
// never has Y2 dispatched.
func TestOME1057RequestFallbackAliasHopJudged(t *testing.T) {
	allowed := []string{o57X, o57Unserved, o57YA}
	for _, d := range o57Denials {
		for _, path := range o57Paths {
			for _, mode := range o57Modes {
				t.Run(d.name+"/"+path.name+"/"+mode.name, func(t *testing.T) {
					g := newO57Case(t, d, allowed, o57Y2, o57Y2, o57YA, path, mode.stream)
					g.expectOriginalError(t, path, []string{o57YA}, o57Y2, mode.stream)
				})
			}
		}
	}
}

// TestOME1057RequestFallbackAliasNameJudged (F1, the other name): the
// fallback YA is an alias sent as Y2. A caller allowed X and Y2 but not the
// hop's own name YA never has YA dispatched (as Y2): both names are judged.
func TestOME1057RequestFallbackAliasNameJudged(t *testing.T) {
	allowed := []string{o57X, o57Unserved, o57Y2}
	for _, d := range o57Denials {
		for _, path := range o57Paths {
			for _, mode := range o57Modes {
				t.Run(d.name+"/"+path.name+"/"+mode.name, func(t *testing.T) {
					g := newO57Case(t, d, allowed, o57YA, o57Y2, o57YA, path, mode.stream)
					g.expectOriginalError(t, path, []string{o57YA}, o57Y2, mode.stream)
				})
			}
		}
	}
}

// TestOME1057RequestFallbackSecondHop: models [Y, Z], Y refused and Z
// allowed: Y is skipped and Z serves.
func TestOME1057RequestFallbackSecondHop(t *testing.T) {
	allowed := []string{o57X, o57Unserved, o57Z}
	for _, d := range o57Denials {
		for _, path := range []o57Path{o57Paths[1], o57Paths[2]} {
			for _, mode := range o57Modes {
				t.Run(d.name+"/"+path.name+"/"+mode.name, func(t *testing.T) {
					g := newO57Case(t, d, allowed, o57Y, o57Y, o57Y, path, mode.stream)
					before := g.counts()
					w := g.chat(path.primary, []string{o57Y, o57Z}, mode.stream)
					if n := g.delta(before, o57Y); n != 0 {
						t.Errorf("refused first hop %q: %d upstream calls, want 0", o57Y, n)
					}
					if w.Code != http.StatusOK {
						t.Errorf("want the allowed second hop %q to serve: %s", o57Z, o57Answer(w))
					}
					if n := g.delta(before, o57Z); n != 1 {
						t.Errorf("second hop %q: %d upstream calls, want 1", o57Z, n)
					}
				})
			}
		}
	}
}

// TestOME1057RequestFallbackServedSpendBooking: an allowed-both caller whose
// primary fails (or has no provider) is served by the fallback; the hop's
// per-model spend is booked under the model that served (Y, or the alias
// YA's target Y2), not under the requested name.
func TestOME1057RequestFallbackServedSpendBooking(t *testing.T) {
	for _, hop := range []struct{ name, fallback, served string }{
		{"plain", o57Y, o57Y},
		{"alias", o57YA, o57Y2},
	} {
		for _, path := range o57Paths {
			for _, mode := range o57Modes {
				t.Run(hop.name+"/"+path.name+"/"+mode.name, func(t *testing.T) {
					g := newO57Gateway(t, o57Setup{key: o57CallerKey(nil), budget: &config.BudgetsConfig{Enabled: true, DefaultPeriod: "total",
						Keys: map[string]config.BudgetLevelConfig{o57Key: {Limit: 1}}}})
					g.failPrimary(path)
					before := g.counts()
					w := g.chat(path.primary, []string{hop.fallback}, mode.stream)
					if w.Code != http.StatusOK || g.delta(before, hop.served) != 1 {
						t.Fatalf("harness: the fallback %q must serve: %s, %d calls", hop.fallback, o57Answer(w), g.delta(before, hop.served))
					}
					total, perModel := g.tracker.GetSpend("key", o57Key)
					if total <= 0 {
						t.Fatalf("harness: no spend booked (total %v, per model %v)", total, perModel)
					}
					if models.SpendMicros(perModel[hop.served]) != models.SpendMicros(total) || len(perModel) != 1 {
						t.Errorf("per-model spend %v (total %v), want it all under %q, the model that served", perModel, total, hop.served)
					}
				})
			}
		}
	}
}

// failPrimary makes the primary's upstream answer path's status.
func (g *o57Gateway) failPrimary(path o57Path) {
	if path.status == 0 {
		return
	}
	u := g.ups[o57X]
	u.mu.Lock()
	u.status = path.status
	u.mu.Unlock()
}

// TestOME1057RequestFallbackAllowedBothPin: a caller allowed both X and Y
// (or X and the alias YA and its target Y2) is served by the fallback, as
// before. Passes before and after the fix.
func TestOME1057RequestFallbackAllowedBothPin(t *testing.T) {
	for _, hop := range []struct {
		name, fallback, served string
		allowed                []string
	}{
		{"plain", o57Y, o57Y, []string{o57X, o57Unserved, o57Y}},
		{"alias", o57YA, o57Y2, []string{o57X, o57Unserved, o57YA, o57Y2}},
	} {
		for _, d := range o57Denials {
			for _, path := range []o57Path{o57Paths[1], o57Paths[2]} {
				for _, mode := range o57Modes {
					t.Run(hop.name+"/"+d.name+"/"+path.name+"/"+mode.name, func(t *testing.T) {
						// Budget variants cap a model nobody uses: nothing is spent.
						g := newO57Gateway(t, d.setup(hop.allowed, o57Z))
						g.failPrimary(path)
						before := g.counts()
						w := g.chat(path.primary, []string{hop.fallback}, mode.stream)
						if w.Code != http.StatusOK || g.delta(before, hop.served) != 1 {
							t.Errorf("allowed fallback %q: %s, %d calls to %q, want 200 and 1", hop.fallback, o57Answer(w), g.delta(before, hop.served), hop.served)
						}
						if !mode.stream {
							if got := w.Header().Get("x-agentcc-model-used"); got != "" && got != hop.served {
								t.Errorf("model used = %q, want %q", got, hop.served)
							}
						}
					})
				}
			}
		}
	}
}

// TestOME1057RequestFallbackDirectPin: direct requests are unchanged: the
// allowed model is served, the refused one is refused before any upstream.
// Passes before and after the fix.
func TestOME1057RequestFallbackDirectPin(t *testing.T) {
	for _, d := range o57Denials {
		for _, mode := range o57Modes {
			t.Run(d.name+"/"+mode.name, func(t *testing.T) {
				g := newO57Gateway(t, d.setup([]string{o57X}, o57Y))
				before := g.counts()
				if w := g.chat(o57X, nil, mode.stream); w.Code != http.StatusOK || g.delta(before, o57X) != 1 {
					t.Errorf("direct allowed %q: %s, %d calls", o57X, o57Answer(w), g.delta(before, o57X))
				}
				if d.exhaust {
					if w := g.chat(o57Y, nil, mode.stream); w.Code != http.StatusOK {
						t.Errorf("direct %q under its cap: %s", o57Y, o57Answer(w))
					}
				}
				before = g.counts()
				w := g.chat(o57Y, nil, mode.stream)
				if w.Code == http.StatusOK || g.delta(before, o57Y) != 0 {
					t.Errorf("direct refused %q: %s, %d calls, want a refusal and none", o57Y, o57Answer(w), g.delta(before, o57Y))
				}
			})
		}
	}
}
