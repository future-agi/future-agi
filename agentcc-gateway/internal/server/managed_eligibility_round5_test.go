package server

import (
	"encoding/json"
	"fmt"
	"net/http"
	"net/http/httptest"
	"reflect"
	"strings"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/plugins/agentbudget"
	capbudget "github.com/futureagi/agentcc-gateway/internal/plugins/budget"
	"github.com/futureagi/agentcc-gateway/internal/routing"
)

// Install the same implementation as cmd/agentcc's initAgentBudget, not a stub.
func installEligibilityRunBudget(g *managedTestGateway) {
	g.srv.handlers.SetRunBudget(agentbudget.New(agentbudget.Deps{Prices: g.srv.handlers.Deps().Prices}))
}

func TestManagedEligibilityProductionRunBudget(t *testing.T) {
	for _, tc := range []struct {
		name, extra, want string
	}{
		{"no applicable cap", "", ""},
		{"per-call cap", `,"managed_models":{"enabled":true,"max_call_cost_usd":2}`, ""},
		{"run ceiling without scope", `,"routing":{"agents":{"max_run_usd":2}}`, "call_cap_unenforceable"},
	} {
		t.Run(tc.name, func(t *testing.T) {
			org := eligibilityCapsOrg(t, `{"budgets":{"enabled":true,"admission_caps_enabled":true,"fail_mode":"closed","no_max_tokens":"clamp","policy_revision":1}`+tc.extra+`}`)
			g := newManagedTestGateway(t, org)
			installEligibilityModels(g)
			installEligibilityRunBudget(g)
			g.ledger.SetMicros("org-m", 1000000000)
			judged := 0
			g.srv.handlers.hookObserver = func(hook, _ string, rc *models.RequestContext) {
				if rc == nil || rc.Flags.AdmissionDryRun == nil {
					return
				}
				if capbudget.CapRequestChecked(rc) || capbudget.RequestAdmission(rc) != nil || rc.InternalService != nil {
					t.Fatal("probe gained execution admission or caller identity")
				}
				if hook == hookCheckEligibility {
					judged++
					if tc.name == "per-call cap" && (rc.Billing.CallCapUSD == nil || *rc.Billing.CallCapUSD != 2) {
						t.Fatal("production budget hook did not evaluate the cap")
					}
				}
			}
			view := &accessGateway{srv: g.srv, store: g.srv.handlers.catalog, orgs: g.tenants}
			doc := managedEligibilityQuery(t, view, "org-m", []string{"vendor/allowed"}, nil)
			if doc.Refused["vendor/allowed"] != tc.want || (len(doc.Eligible) == 1) != (tc.want == "") {
				t.Fatalf("production-hook probe = %+v, want %q", doc, tc.want)
			}
			if tc.want == "" && judged == 0 {
				t.Fatal("production budget hook blocked the model judge")
			}
			if g.managed.calls() != 0 || g.operator.calls() != 0 || len(g.outbox("org-m")) != 0 {
				t.Fatal("probe executed or settled a request")
			}
			w := g.chat(t, chatBody("vendor/allowed"), nil)
			var reply struct {
				Error struct {
					Code string `json:"code"`
				} `json:"error"`
			}
			if err := json.Unmarshal(w.Body.Bytes(), &reply); err != nil {
				t.Fatal(err)
			}
			if reply.Error.Code != tc.want || (w.Code == http.StatusOK) != (tc.want == "") {
				t.Fatalf("real chat = %d %s, probe = %+v", w.Code, w.Body, doc)
			}
		})
	}
}

func eligibilityServiceRequest(handler http.Handler, method, path, org, bearer string) *httptest.ResponseRecorder {
	r := httptest.NewRequest(method, path, strings.NewReader(`{"models":["vendor/allowed","vendor/denied","gpt-4o"]}`))
	r.Header.Set("Authorization", "Bearer "+bearer)
	r.Header.Set("X-Org-Id", org)
	r.Header.Set("x-agentcc-billing-mode", "managed")
	r.Header.Set("Content-Type", "application/json")
	w := httptest.NewRecorder()
	handler.ServeHTTP(w, r)
	return w
}

func TestManagedEligibilityInternalListenerCapsAndAuthOff(t *testing.T) {
	for _, authEnabled := range []bool{true, false} {
		for _, policy := range []string{
			`{}`,
			`{"budgets":{"enabled":true,"admission_caps_enabled":true,"fail_mode":"closed","no_max_tokens":"clamp","policy_revision":1,"key_ids":{"internal-service":{"limit":0,"period":"daily","hard":true,"action":"block"}}}}`,
			`{"budgets":{"enabled":true,"admission_caps_enabled":true,"fail_mode":"closed","no_max_tokens":"clamp","policy_revision":1},"routing":{"agents":{"max_run_usd":1}}}`,
		} {
			t.Run(fmt.Sprintf("auth=%t/%s", authEnabled, policy), func(t *testing.T) {
				g, probe := identGateway(t, func(cfg *config.Config) { cfg.Auth.Enabled = authEnabled })
				org := eligibilityCapsOrg(t, policy)
				org.ManagedModels.DenyModels = []string{"vendor/denied"}
				if err := g.tenants.Set("org-named", org); err != nil {
					t.Fatal(err)
				}
				installEligibilityModels(g)
				installEligibilityRunBudget(g)
				if !authEnabled && g.srv.handlers.keyStore != nil {
					t.Fatal("fixture did not exercise the production nil key-store branch")
				}
				before := g.account(t, "org-named")
				w := eligibilityServiceRequest(g.srv.internalServer.Handler, http.MethodPost, "/-/orgs/org-named/managed/eligibility", "org-named", identTestBearer)
				if w.Code != http.StatusOK {
					t.Fatalf("authorized read refused by execution guard: %d %s", w.Code, w.Body)
				}
				var doc managedEligibilityResponse
				if err := json.Unmarshal(w.Body.Bytes(), &doc); err != nil {
					t.Fatal(err)
				}
				if org.Routing != nil && org.Routing.Agents != nil && org.Routing.Agents.MaxRunUSD != nil {
					if len(doc.Eligible) != 0 || doc.Refused["vendor/allowed"] != "call_cap_unenforceable" {
						t.Fatalf("run ceiling was not inspected: %+v", doc)
					}
				} else if !reflect.DeepEqual(doc.Eligible, []string{"vendor/allowed"}) || doc.Refused["vendor/denied"] != "managed_model_not_allowed" || doc.Refused["gpt-4o"] != managedModelNotOffered {
					t.Fatalf("service read lost org-only model policy: %+v", doc)
				}
				probe.mu.Lock()
				calls := probe.calls
				probe.mu.Unlock()
				if calls != 0 || g.managed.calls() != 0 || g.operator.calls() != 0 || len(g.outbox("org-named")) != 0 || !reflect.DeepEqual(before, g.account(t, "org-named")) {
					t.Fatal("service read reached billing, dispatch or settlement")
				}
				if policy == `{}` {
					// The same service principal can actually dispatch this offered
					// model with ordinary auth off, not merely query the seam.
					r := httptest.NewRequest(http.MethodPost, "/v1/chat/completions", strings.NewReader(chatBody("vendor/allowed")))
					r.Header.Set("Authorization", "Bearer "+identTestBearer)
					r.Header.Set("X-Org-Id", "org-named")
					r.Header.Set("x-agentcc-billing-mode", "managed")
					r.Header.Set("Idempotency-Key", eligibilityIdempotencyKey())
					chat := httptest.NewRecorder()
					g.srv.internalServer.Handler.ServeHTTP(chat, r)
					if chat.Code != http.StatusOK || g.managed.calls() != 1 || g.operator.calls() != 0 {
						t.Fatalf("service chat disagrees with eligibility: %d %s", chat.Code, chat.Body)
					}
				}
			})
		}
	}
}

// With admin routes on their own listener, the internal listener still answers
// the trusted service's eligibility query, and no other caller finds the route
// outside the admin listener.
func TestManagedEligibilityInternalListenerWithDedicatedAdminListener(t *testing.T) {
	g, _ := identGateway(t, func(cfg *config.Config) { cfg.Admin.ListenAddr = "127.0.0.1:0" })
	org := managedOptIn()
	org.ManagedModels.DenyModels = []string{"vendor/denied"}
	if err := g.tenants.Set("org-named", org); err != nil {
		t.Fatal(err)
	}
	installEligibilityModels(g)
	const path = "/-/orgs/org-named/managed/eligibility"

	w := eligibilityServiceRequest(g.srv.internalServer.Handler, http.MethodPost, path, "org-named", identTestBearer)
	if w.Code != http.StatusOK {
		t.Fatalf("service query on the internal listener: %d %s, want 200", w.Code, w.Body)
	}
	var doc managedEligibilityResponse
	if err := json.Unmarshal(w.Body.Bytes(), &doc); err != nil {
		t.Fatal(err)
	}
	if !reflect.DeepEqual(doc.Eligible, []string{"vendor/allowed"}) || doc.Refused["vendor/denied"] != "managed_model_not_allowed" {
		t.Fatalf("service query answered %+v, want vendor/allowed eligible and vendor/denied refused", doc)
	}

	for name, handler := range map[string]http.Handler{
		"public": g.srv.httpServer.Handler, "internal": g.srv.internalServer.Handler,
	} {
		w := eligibilityServiceRequest(handler, http.MethodPost, path, "org-named", adminToken)
		if w.Code != http.StatusNotFound || !strings.Contains(w.Body.String(), `"code":"not_found"`) {
			t.Errorf("admin token on the %s listener: %d %s, want 404 not_found", name, w.Code, w.Body)
		}
	}
	if w := eligibilityServiceRequest(g.srv.AdminHandler(), http.MethodPost, path, "org-named", adminToken); w.Code != http.StatusOK {
		t.Errorf("admin token on the admin listener: %d %s, want 200", w.Code, w.Body)
	}
}

func TestManagedEligibilityCapExemptionIsExactAndAuthenticated(t *testing.T) {
	g, _ := identGateway(t, nil)
	org := eligibilityCapsOrg(t, `{"budgets":{"enabled":true,"admission_caps_enabled":true,"fail_mode":"closed","no_max_tokens":"clamp","policy_revision":1,"key_ids":{"internal-service":{"limit":0,"period":"daily","hard":true,"action":"block"}}}}`)
	if err := g.tenants.Set("org-named", org); err != nil {
		t.Fatal(err)
	}
	installEligibilityModels(g)
	for _, tc := range []struct {
		name, method, path, org, bearer string
		public                          bool
	}{
		{"public listener", http.MethodPost, "/-/orgs/org-named/managed/eligibility", "org-named", identTestBearer, true},
		{"ordinary key", http.MethodPost, "/-/orgs/org-named/managed/eligibility", "org-named", managedOrgKey, false},
		{"forged credential", http.MethodPost, "/-/orgs/org-named/managed/eligibility", "org-named", "not-a-service-credential", false},
		{"other org", http.MethodPost, "/-/orgs/org-m/managed/eligibility", "org-named", identTestBearer, false},
		{"wrong method", http.MethodGet, "/-/orgs/org-named/managed/eligibility", "org-named", identTestBearer, false},
		{"trailing slash", http.MethodPost, "/-/orgs/org-named/managed/eligibility/", "org-named", identTestBearer, false},
		{"encoded path", http.MethodPost, "/-/orgs/org-named/managed/%65ligibility", "org-named", identTestBearer, false},
		{"different route", http.MethodPost, "/-/orgs/org-named/managed/eligibility/execute", "org-named", identTestBearer, false},
		{"execution route", http.MethodPost, "/v1/messages", "org-named", identTestBearer, false},
	} {
		t.Run(tc.name, func(t *testing.T) {
			handler := g.srv.internalServer.Handler
			if tc.public {
				handler = g.srv.httpServer.Handler
			}
			w := eligibilityServiceRequest(handler, tc.method, tc.path, tc.org, tc.bearer)
			if w.Code < 400 {
				t.Fatalf("non-canonical or unauthorized read bypassed admission: %d", w.Code)
			}
		})
	}
	if g.managed.calls() != 0 || g.operator.calls() != 0 || len(g.outbox("org-named")) != 0 {
		t.Fatal("refused route dispatched or settled")
	}
}

func TestManagedEligibilityAutoDoesNotPopulateBreakers(t *testing.T) {
	for _, model := range []string{"auto", "omega-default", "omega/auto"} {
		t.Run(model, func(t *testing.T) {
			org := managedOptIn()
			if err := json.Unmarshal([]byte(`{"routing":{"auto":{"candidates":["vendor/allowed"]}}}`), org); err != nil {
				t.Fatal(err)
			}
			g := newManagedTestGatewayWith(t, org, managedGatewayOptions{configure: func(cfg *config.Config) {
				cfg.Routing.DefaultStrategy = "round-robin"
				cfg.Routing.Targets = map[string][]config.RoutingTargetConfig{
					"unused": {{Provider: "operator"}},
				}
				cfg.Routing.CircuitBreaker.Enabled = true
			}})
			installEligibilityModels(g)
			reg := g.srv.handlers.healthMonitor.CircuitBreakerRegistry()
			if reg == nil || !reg.IsEnabled() || g.srv.handlers.registry.Router() == nil {
				t.Fatal("fixture did not wire the production router and breakers")
			}
			// Compare the complete registry cardinality, not just provider health:
			// the old health read returns closed while silently inserting a breaker.
			count := func() int { return reflect.ValueOf(reg).Elem().FieldByName("breakers").Len() }
			before := count()
			view := &accessGateway{srv: g.srv, store: g.srv.handlers.catalog, orgs: g.tenants}
			for i := 0; i < 3; i++ {
				doc := managedEligibilityQuery(t, view, "org-m", []string{model}, nil)
				if !reflect.DeepEqual(doc.Eligible, []string{model}) {
					t.Fatalf("auto probe failed: %+v", doc)
				}
				if count() != before {
					t.Fatal("auto probe populated shared circuit-breaker state")
				}
			}
			if g.managed.calls() != 0 || g.operator.calls() != 0 {
				t.Fatal("auto probe dispatched upstream")
			}
			// Existing breaker state must still be visible to the model judge.
			cb := reg.Get(routing.BreakerKey("openrouter", "vendor/allowed", ""))
			for i := 0; i < 10; i++ {
				cb.RecordFailure(0, fmt.Errorf("test provider failure"))
			}
			before = count()
			doc := managedEligibilityQuery(t, view, "org-m", []string{model}, nil)
			if len(doc.Eligible) != 0 || count() != before {
				t.Fatalf("probe ignored open circuit or changed registry: %+v", doc)
			}
		})
	}
}
