package server

import (
	"fmt"
	"io"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync"
	"sync/atomic"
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

// alias-target-guard (task 2b, RL ruling on fi-sec R2): a CONFIG-driven model
// fallback hop (the org's routing.model_fallbacks, else the node's
// config.yaml routing.model_fallbacks) is judged on the hop's own model with
// the checks the first target gets: the key's allowed_models and access
// groups, RBAC role models:, and per-model budgets (the global tracker and
// the org's hierarchical budgets). That holds on both paths a chain is
// walked: at resolution time (resolveProviderFor, the requested model has no
// provider) and at error time (the requested model's upstream failed with a
// 5xx or 429). A refused hop is never dispatched: its upstream gets no call,
// the chain moves on, and when nothing is left the request answers with the
// original error. A hop that serves books its per-model spend under the
// model it sent.
//
// Every caller here may use X. Y, the hop, is the model it is denied (or
// whose per-model budget is spent); Z is a model it may use.

const (
	o1057X         = "o1057-model-x"
	o1057Y         = "o1057-model-y"
	o1057Z         = "o1057-model-z"
	o1057PX        = "o1057-px"
	o1057PY        = "o1057-py"
	o1057PZ        = "o1057-pz"
	o1057PX2       = "o1057-px2" // a second provider of X on X's host: gateway failover
	cfO1057Org     = "org-o1057"
	cfO1057CostUSD = 0.005 // 1,000 input and 1,000 output tokens at $2/M and $3/M.
)

// o1057Host is one provider's loopback host (OpenAI wire format). It answers
// every model it is asked for, or fails each call with fail when fail is set,
// and records the model each call named.
type o1057Host struct {
	*httptest.Server
	fail  atomic.Int32
	mu    sync.Mutex
	calls []string
}

func startO1057Host(t *testing.T) *o1057Host {
	t.Helper()
	h := &o1057Host{}
	h.Server = httptest.NewServer(http.HandlerFunc(h.serve))
	t.Cleanup(h.Close)
	return h
}

func (h *o1057Host) serve(w http.ResponseWriter, r *http.Request) {
	if r.Method != http.MethodPost { // discovery and connectivity probes
		w.Header().Set("Content-Type", "application/json")
		io.WriteString(w, `{"object":"list","data":[]}`)
		return
	}
	path, model, stream := okRequestModel(r)
	h.mu.Lock()
	h.calls = append(h.calls, model)
	h.mu.Unlock()
	if status := int(h.fail.Load()); status != 0 {
		w.Header().Set("Content-Type", "application/json")
		w.WriteHeader(status)
		fmt.Fprintf(w, `{"error":{"message":"fixture upstream failure %d","type":"server_error"}}`, status)
		return
	}
	okAnswer(w, path, model, stream)
}

func (h *o1057Host) count() int {
	h.mu.Lock()
	defer h.mu.Unlock()
	return len(h.calls)
}

type cfO1057Setup struct {
	source string // "org": the org's routing.model_fallbacks; "global": config.yaml's
	// resolution: X has no provider; otherwise X's upstream fails with xFail.
	resolution bool
	xFail      int
	// failover gives X a second provider (on X's host), so the gateway's
	// provider failover runs, and fails, before the chain is walked.
	failover   bool
	chain      []string
	keys       []config.AuthKeyConfig
	rbac       *config.RBACConfig
	groups     config.AccessGroupsConfig
	budget     *config.BudgetsConfig // the global tracker
	orgBudgets *tenant.BudgetsConfig // the org's hierarchical budgets
}

type cfO1057Gateway struct {
	srv        *Server
	hx, hy, hz *o1057Host
	tracker    *budgetpkg.Tracker
}

func newCFO1057Gateway(t *testing.T, s cfO1057Setup) *cfO1057Gateway {
	t.Helper()
	g := &cfO1057Gateway{hx: startO1057Host(t), hy: startO1057Host(t), hz: startO1057Host(t)}
	if !s.resolution {
		g.hx.fail.Store(int32(s.xFail))
	}
	cfg := config.DefaultConfig()
	off := false
	provider := func(h *o1057Host, model string) config.ProviderConfig {
		return config.ProviderConfig{APIFormat: "openai", BaseURL: h.URL, APIKey: "fixture-upstream", Models: []string{model}, AutoDiscover: &off, Local: &off}
	}
	cfg.Providers[o1057PY] = provider(g.hy, o1057Y)
	cfg.Providers[o1057PZ] = provider(g.hz, o1057Z)
	if !s.resolution {
		cfg.Providers[o1057PX] = provider(g.hx, o1057X)
		if s.failover {
			cfg.Providers[o1057PX2] = provider(g.hx, o1057X)
		}
	}
	cfg.Routing.DefaultStrategy = "round-robin" // a gateway router, so the global failover is built
	cfg.Auth.Enabled = true
	cfg.Auth.Keys = s.keys
	if s.groups != nil {
		cfg.Routing.AccessGroups = s.groups
	}
	cfg.Routing.Failover = config.FailoverConfig{Enabled: true, MaxAttempts: 2,
		OnStatusCodes: []int{http.StatusTooManyRequests, http.StatusInternalServerError, http.StatusBadGateway, http.StatusServiceUnavailable}}
	store := tenant.NewStore()
	orgCfg := &tenant.OrgConfig{Budgets: s.orgBudgets}
	switch s.source {
	case "global":
		cfg.Routing.ModelFallbacks = map[string][]string{o1057X: s.chain}
	case "org":
		orgCfg.Routing = &tenant.RoutingConfig{FallbackEnabled: true, ModelFallbacks: map[string][]string{o1057X: s.chain}}
	default:
		t.Fatalf("unknown chain source %q", s.source)
	}
	if err := store.Set(cfO1057Org, orgCfg); err != nil {
		t.Fatal(err)
	}

	input, output := 2e-6, 3e-6
	price := func(providerID string) config.ModelOverrideConfig {
		return config.ModelOverrideConfig{Mode: "chat", Provider: providerID, Pricing: &config.PricingOverrideConfig{InputPerToken: &input, OutputPerToken: &output}}
	}
	cfg.ModelDatabase.Overrides = map[string]config.ModelOverrideConfig{
		o1057X: price(o1057PX), o1057Y: price(o1057PY), o1057Z: price(o1057PZ),
	}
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
	if s.orgBudgets != nil {
		plugins = append(plugins, budgetplugin.New(nil, budgetplugin.NewPricingLookup(nil), false, store))
	}
	g.srv = New(cfg, "", registry, pipeline.NewEngine(plugins...), keyStore, nil, nil, nil, mdb, store, nil)
	releaseTestServer(t, g.srv)
	g.srv.ready.Store(true)
	return g
}

// o1057Key is an internal key of the org (internal keys resolve from the
// gateway's own providers, where config.yaml chains apply).
func o1057Key(name string, meta map[string]string, allowedModels ...string) config.AuthKeyConfig {
	m := map[string]string{"org_id": cfO1057Org}
	for k, v := range meta {
		m[k] = v
	}
	return config.AuthKeyConfig{Name: name, Key: "fixture-" + name, Owner: "fixture-owner", KeyType: "internal", Metadata: m, Models: allowedModels}
}

type o1057Result struct {
	w          *httptest.ResponseRecorder
	x, y, z    int // upstream calls each provider received for this request
	modelUsed  string
	streamBody string
}

func (g *cfO1057Gateway) chat(key, model string, stream bool) o1057Result {
	body := fmt.Sprintf(`{"model":%q,"stream":%t,"messages":[{"role":"user","content":"hi"}]}`, model, stream)
	r := httptest.NewRequest(http.MethodPost, "/v1/chat/completions", strings.NewReader(body))
	r.Header.Set("Content-Type", "application/json")
	r.Header.Set("Authorization", "Bearer fixture-"+key)
	x, y, z := g.hx.count(), g.hy.count(), g.hz.count()
	w := httptest.NewRecorder()
	g.srv.httpServer.Handler.ServeHTTP(w, r)
	res := o1057Result{w: w, x: g.hx.count() - x, y: g.hy.count() - y, z: g.hz.count() - z, modelUsed: w.Header().Get("x-agentcc-model-used")}
	if stream {
		res.streamBody = w.Body.String()
	}
	return res
}

// servedBy reports which of X, Y, Z the answer names (the model-used header,
// else the model in the body), "" when none.
func (r o1057Result) servedBy() string {
	if r.w.Code != http.StatusOK {
		return ""
	}
	body := r.w.Body.String()
	for _, m := range []string{o1057Y, o1057Z, o1057X} {
		if r.modelUsed == m || strings.Contains(body, `"model":"`+m+`"`) {
			return m
		}
	}
	return ""
}

// o1057Timings are the two paths a configured chain is walked on.
type o1057Timing struct {
	name       string
	resolution bool
	xFail      int
	failover   bool
}

var o1057Timings = []o1057Timing{
	{"resolution_time", true, 0, false},
	{"error_time_500", false, http.StatusInternalServerError, false},
	{"error_time_429", false, http.StatusTooManyRequests, false},
	// X has two providers: the gateway's provider failover tries both,
	// then the chain is walked (runNonStreamWithFailover and the stream's
	// failover branch).
	{"error_time_500_after_failover", false, http.StatusInternalServerError, true},
}

var o1057Sources = []string{"org", "global"}

// cfO1057Denial is one way a caller allowed X is denied Y (and allowed Z).
type cfO1057Denial struct {
	name   string
	key    string // the caller allowed X and Z, denied Y
	all    string // a caller allowed X, Y and Z (the control)
	stream bool   // also run streaming
	setup  func(*cfO1057Setup)
	// spend makes Y's per-model budget spent before the request (budget
	// denials only).
	spend func(t *testing.T, g *cfO1057Gateway)
}

var o1057AnyProvider = "providers:*"

func cfO1057Denials() []cfO1057Denial {
	return []cfO1057Denial{
		{name: "rbac_role_models", key: "role-xz", all: "role-all", stream: true, setup: func(s *cfO1057Setup) {
			s.keys = []config.AuthKeyConfig{
				o1057Key("role-xz", map[string]string{"role": "xz"}),
				o1057Key("role-all", map[string]string{"role": "all"}),
			}
			s.rbac = &config.RBACConfig{Enabled: true, DefaultRole: "nobody", Roles: map[string]config.RBACRoleConfig{
				"xz":  {Permissions: []string{"models:" + o1057X, "models:" + o1057Z, o1057AnyProvider}},
				"all": {Permissions: []string{"models:" + o1057X, "models:" + o1057Y, "models:" + o1057Z, o1057AnyProvider}},
			}}
		}},
		{name: "key_allowed_models", key: "models-xz", all: "models-all", stream: true, setup: func(s *cfO1057Setup) {
			s.keys = []config.AuthKeyConfig{
				o1057Key("models-xz", nil, o1057X, o1057Z),
				o1057Key("models-all", nil, o1057X, o1057Y, o1057Z),
			}
		}},
		{name: "key_access_group", key: "group-xz", all: "group-all", setup: func(s *cfO1057Setup) {
			s.keys = []config.AuthKeyConfig{
				o1057Key("group-xz", map[string]string{"access_groups": "xz"}),
				o1057Key("group-all", map[string]string{"access_groups": "all"}),
			}
			s.groups = config.AccessGroupsConfig{
				"xz":  {Models: []string{o1057X, o1057Z}},
				"all": {Models: []string{o1057X, o1057Y, o1057Z}},
			}
		}},
		{name: "per_model_budget_global", key: "budget-capped", all: "budget-open", setup: func(s *cfO1057Setup) {
			s.keys = []config.AuthKeyConfig{o1057Key("budget-capped", nil), o1057Key("budget-open", nil)}
			s.budget = &config.BudgetsConfig{Enabled: true, DefaultPeriod: "total", Keys: map[string]config.BudgetLevelConfig{
				"budget-capped": {Limit: 1, PerModel: map[string]float64{o1057Y: 0.004}},
				"budget-open":   {Limit: 1},
			}}
		}, spend: func(t *testing.T, g *cfO1057Gateway) {
			g.tracker.RecordSpendUsers("", []string{"fixture-owner"}, "budget-capped", o1057Y, nil, cfO1057CostUSD)
			// The control: Y asked for directly is refused on its spent cap.
			if r := g.chat("budget-capped", o1057Y, false); r.w.Code != http.StatusTooManyRequests || r.y != 0 {
				t.Fatalf("control: direct %s with its per-model cap spent: status %d, %d upstream calls, want 429 and none: %s", o1057Y, r.w.Code, r.y, r.w.Body)
			}
		}},
		{name: "per_model_budget_org", key: "budget-capped", all: "budget-open", setup: func(s *cfO1057Setup) {
			s.keys = []config.AuthKeyConfig{o1057Key("budget-capped", nil), o1057Key("budget-open", nil)}
			s.orgBudgets = &tenant.BudgetsConfig{Enabled: true, DefaultPeriod: "total", Keys: map[string]*tenant.BudgetLevelConfig{
				"budget-capped": {Limit: 1, PerModel: map[string]float64{o1057Y: 0.004}},
			}}
		}, spend: func(t *testing.T, g *cfO1057Gateway) {
			// Spend Y's $0.004 cap with one direct request ($0.005), then
			// check the cap holds for Y asked for directly.
			if r := g.chat("budget-capped", o1057Y, false); r.w.Code != http.StatusOK || r.y != 1 {
				t.Fatalf("control: first direct %s: status %d, %d upstream calls, want 200 and one: %s", o1057Y, r.w.Code, r.y, r.w.Body)
			}
			if r := g.chat("budget-capped", o1057Y, false); r.w.Code != http.StatusTooManyRequests || r.y != 0 {
				t.Fatalf("control: direct %s with its org per-model cap spent: status %d, %d upstream calls, want 429 and none: %s", o1057Y, r.w.Code, r.y, r.w.Body)
			}
		}},
	}
}

func (d cfO1057Denial) gateway(t *testing.T, source string, tm o1057Timing, chain ...string) *cfO1057Gateway {
	t.Helper()
	s := cfO1057Setup{source: source, resolution: tm.resolution, xFail: tm.xFail, failover: tm.failover, chain: chain}
	d.setup(&s)
	g := newCFO1057Gateway(t, s)
	if d.spend != nil {
		d.spend(t, g)
	}
	return g
}

// expectRefusedHop checks a request whose only hop is refused: Y's upstream
// gets no call, and the answer is the original error: the primary's upstream
// status at error time, a refusal (never 200) at resolution time.
func expectRefusedHop(t *testing.T, r o1057Result, resolution bool, xFail int) {
	t.Helper()
	if r.y != 0 {
		t.Errorf("refused fallback hop %s was dispatched: %d upstream calls, want none (status %d, model used %q): %.300s", o1057Y, r.y, r.w.Code, r.modelUsed, r.w.Body)
	}
	if r.w.Code == http.StatusOK {
		t.Errorf("request served (status 200, by %q), want the original error: %.300s", r.servedBy(), r.w.Body)
		return
	}
	if resolution {
		if r.w.Code < 400 {
			t.Errorf("resolution-time refusal: status %d, want an error status: %.300s", r.w.Code, r.w.Body)
		}
		return
	}
	if r.x == 0 {
		t.Errorf("error-time case made no call to %s's upstream", o1057X)
	}
	if r.w.Code != o1057MappedStatus(xFail) {
		t.Errorf("status %d, want %d, the primary's upstream error: %.300s", r.w.Code, o1057MappedStatus(xFail), r.w.Body)
	}
}

// o1057MappedStatus is the status the gateway answers a request whose only
// upstream failed with status (TestOME1057ConfigFallbackPins/direct_x_failure
// pins it).
func o1057MappedStatus(status int) int {
	if status >= 500 {
		return http.StatusBadGateway // provider_5xx
	}
	return status
}

// TestOME1057ConfigFallbackRefusedHop: a caller allowed X whose configured
// chain X->Y names a model it is denied is never served by Y, for every
// denial kind, chain source and path. At error time, an error-time hop's
// eligibility verdict (admitFallbackHop) already holds the key's
// allowed_models and access groups, so key_allowed_models/*/error_time_* and
// key_access_group/*/error_time_* are pins; every other leaf (RBAC, both
// per-model budgets, and any denial at resolution time) is served by Y
// before the fix.
func TestOME1057ConfigFallbackRefusedHop(t *testing.T) {
	for _, d := range cfO1057Denials() {
		for _, source := range o1057Sources {
			for _, tm := range o1057Timings {
				modes := []bool{false}
				if d.stream {
					modes = append(modes, true)
				}
				for _, stream := range modes {
					name := d.name + "/" + source + "/" + tm.name
					if stream {
						name += "/stream"
					} else {
						name += "/nonstream"
					}
					t.Run(name, func(t *testing.T) {
						g := d.gateway(t, source, tm, o1057Y)
						expectRefusedHop(t, g.chat(d.key, o1057X, stream), tm.resolution, tm.xFail)
					})
				}
			}
		}
	}
}

// TestOME1057ConfigFallbackNextAllowedHop: with X->[Y,Z], Y denied and Z
// allowed, Y is skipped and Z serves.
func TestOME1057ConfigFallbackNextAllowedHop(t *testing.T) {
	for _, d := range cfO1057Denials() {
		for _, source := range o1057Sources {
			for _, tm := range o1057Timings {
				t.Run(d.name+"/"+source+"/"+tm.name, func(t *testing.T) {
					g := d.gateway(t, source, tm, o1057Y, o1057Z)
					r := g.chat(d.key, o1057X, false)
					if r.y != 0 {
						t.Errorf("refused hop %s was dispatched: %d upstream calls, want none", o1057Y, r.y)
					}
					if r.w.Code != http.StatusOK || r.z != 1 || r.servedBy() != o1057Z {
						t.Errorf("status %d, served by %q, %d calls to %s, want 200 served by %s once: %.300s", r.w.Code, r.servedBy(), r.z, o1057Z, o1057Z, r.w.Body)
					}
				})
			}
		}
	}
}

// TestOME1057ConfigFallbackSpendBooking: a caller allowed every model whose
// request X is served by the hop Y has its per-model spend booked under Y,
// the model sent, not under X, which served nothing.
func TestOME1057ConfigFallbackSpendBooking(t *testing.T) {
	const keyName = "booking"
	for _, source := range o1057Sources {
		for _, tm := range o1057Timings {
			t.Run(source+"/"+tm.name, func(t *testing.T) {
				g := newCFO1057Gateway(t, cfO1057Setup{source: source, resolution: tm.resolution, xFail: tm.xFail, failover: tm.failover, chain: []string{o1057Y},
					keys:   []config.AuthKeyConfig{o1057Key(keyName, nil)},
					budget: &config.BudgetsConfig{Enabled: true, DefaultPeriod: "total", Keys: map[string]config.BudgetLevelConfig{keyName: {Limit: 1}}}})
				r := g.chat(keyName, o1057X, false)
				if r.w.Code != http.StatusOK || r.y != 1 {
					t.Fatalf("status %d, %d calls to %s, want 200 served by it: %.300s", r.w.Code, r.y, o1057Y, r.w.Body)
				}
				total, perModel := g.tracker.GetSpend("key", keyName)
				if models.SpendMicros(total) != models.SpendMicros(cfO1057CostUSD) || len(perModel) != 1 ||
					models.SpendMicros(perModel[o1057Y]) != models.SpendMicros(cfO1057CostUSD) {
					t.Errorf("key spend %v per model %v, want $%.6f all under %s, the model that served", total, perModel, cfO1057CostUSD, o1057Y)
				}
			})
		}
	}
}

// TestOME1057ConfigFallbackPins are controls that hold before and after the
// fix: a caller allowed Y is served by the hop; a direct request for X is
// unchanged; a direct request for Y by a caller denied it is refused; the
// primary's upstream error is answered as it is when no chain exists.
func TestOME1057ConfigFallbackPins(t *testing.T) {
	for _, d := range cfO1057Denials() {
		for _, source := range o1057Sources {
			for _, tm := range o1057Timings {
				modes := []bool{false}
				if d.stream {
					modes = append(modes, true)
				}
				for _, stream := range modes {
					mode := "nonstream"
					if stream {
						mode = "stream"
					}
					t.Run("allowed_caller_served_by_hop/"+d.name+"/"+source+"/"+tm.name+"/"+mode, func(t *testing.T) {
						g := d.gateway(t, source, tm, o1057Y)
						r := g.chat(d.all, o1057X, stream)
						if r.w.Code != http.StatusOK || r.y != 1 {
							t.Errorf("status %d, %d calls to %s, want 200 served by it: %.300s", r.w.Code, r.y, o1057Y, r.w.Body)
						}
						if !stream && r.servedBy() != o1057Y {
							t.Errorf("served by %q, want %s", r.servedBy(), o1057Y)
						}
					})
				}
			}
			t.Run("direct_x_served/"+d.name+"/"+source, func(t *testing.T) {
				g := d.gateway(t, source, o1057Timing{name: "direct"}, o1057Y)
				r := g.chat(d.key, o1057X, false)
				if r.w.Code != http.StatusOK || r.x != 1 || r.y != 0 || r.servedBy() != o1057X {
					t.Errorf("direct %s: status %d served by %q, calls x=%d y=%d, want 200 by %s alone: %.300s", o1057X, r.w.Code, r.servedBy(), r.x, r.y, o1057X, r.w.Body)
				}
			})
			t.Run("direct_y_denied/"+d.name+"/"+source, func(t *testing.T) {
				g := d.gateway(t, source, o1057Timing{name: "direct"}, o1057Y)
				r := g.chat(d.key, o1057Y, false)
				if r.w.Code != http.StatusForbidden && r.w.Code != http.StatusTooManyRequests {
					t.Errorf("direct %s for a caller denied it: status %d, want 403 or 429: %.300s", o1057Y, r.w.Code, r.w.Body)
				}
				if r.y != 0 {
					t.Errorf("direct denied %s reached its upstream: %d calls", o1057Y, r.y)
				}
			})
		}
	}
	for _, status := range []int{http.StatusInternalServerError, http.StatusTooManyRequests} {
		t.Run(fmt.Sprintf("direct_x_failure_%d", status), func(t *testing.T) {
			// No chain names X here (Z's chain is unrelated): X's upstream
			// error is answered as the gateway maps it.
			s := cfO1057Setup{source: "global", xFail: status, chain: nil, keys: []config.AuthKeyConfig{o1057Key("plain", nil)}}
			g := newCFO1057Gateway(t, s)
			r := g.chat("plain", o1057X, false)
			if r.w.Code != o1057MappedStatus(status) || r.y != 0 || r.z != 0 {
				t.Errorf("X failing with %d and no chain: status %d, calls y=%d z=%d, want %d and no hop: %.300s", status, r.w.Code, r.y, r.z, o1057MappedStatus(status), r.w.Body)
			}
		})
	}
}
