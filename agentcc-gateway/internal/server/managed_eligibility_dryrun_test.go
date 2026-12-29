package server

import (
	"context"
	"encoding/json"
	"fmt"
	"net/http"
	"net/http/httptest"
	"reflect"
	"sync/atomic"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/billing"
	"github.com/futureagi/agentcc-gateway/internal/catalog"
	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
	creditsplugin "github.com/futureagi/agentcc-gateway/internal/plugins/credits"
	"github.com/futureagi/agentcc-gateway/internal/routing"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

// These tests deliberately send real chat requests, including pre-route hooks,
// rather than comparing two calls to the eligibility engine in isolation.
func TestManagedEligibilityRealChatAdmissionParity(t *testing.T) {
	for _, tc := range []struct {
		name    string
		model   string
		orgJSON string
		global  bool
		refusal string
	}{
		{"allowed", "vendor/allowed", `{}`, false, ""},
		{"ELIG-001 org-first lock", "vendor/allowed", `{"providers":{"own":{"enabled":true,"api_key":"synthetic","api_format":"openai","models":["vendor/allowed"]}},"routing":{"provider_lock":{"enabled":true,"deny_providers":["own"]}}}`, false, "org_provider_denied"},
		{"ELIG-001 model-map lock", "vendor/allowed", `{"providers":{"own":{"enabled":true,"api_key":"synthetic","api_format":"openai","models":["vendor/alias"]}},"model_map":{"vendor/allowed":"own"},"routing":{"provider_lock":{"enabled":true,"deny_providers":["own"]}}}`, false, "org_provider_denied"},
		{"ELIG-003 full rollout", "vendor/allowed", `{"routing":{"rollout":{"percent":100,"sticky_by":"request","version":"candidate","managed_models":{"enabled":true,"deny_models":["vendor/allowed"]}}}}`, false, "managed_model_not_allowed"},
		{"ELIG-003 zero rollout", "vendor/allowed", `{"routing":{"rollout":{"percent":0,"sticky_by":"request","managed_models":{"enabled":true,"deny_models":["vendor/allowed"]}}}}`, false, ""},
		{"ELIG-004 org complexity", "allowed", `{"managed_models":{"enabled":true,"deny_models":["vendor/denied"]},"routing":{"complexity":{"enabled":true,"tiers":{"only":{"max_score":100,"model":"vendor/denied"}}}}}`, false, "managed_model_not_allowed"},
		{"ELIG-004 global complexity", "allowed", `{"managed_models":{"enabled":true,"deny_models":["vendor/denied"]}}`, true, "managed_model_not_allowed"},
	} {
		t.Run(tc.name, func(t *testing.T) {
			org := managedOptIn()
			if err := json.Unmarshal([]byte(tc.orgJSON), org); err != nil {
				t.Fatal(err)
			}
			g := newManagedTestGatewayWith(t, org, managedGatewayOptions{configure: func(cfg *config.Config) {
				// Inherit the operator's test transport; a tenant-supplied loopback
				// URL is correctly refused by the provider URL security policy.
				for id := range org.Providers {
					cfg.Providers[id] = cfg.Providers["operator"]
				}
			}})
			installEligibilityModels(g)
			g.ledger.SetMicros("org-m", 1000000000)
			if tc.global {
				g.srv.handlers.complexityAnalyzer = routing.NewComplexityAnalyzer(config.ComplexityConfig{
					Enabled: true, Tiers: map[string]config.ComplexityTierConfig{"only": {MaxScore: 100, Model: "vendor/denied"}},
				})
			}
			view := &accessGateway{srv: g.srv, store: g.srv.handlers.catalog, orgs: g.tenants}
			doc := managedEligibilityQuery(t, view, "org-m", []string{tc.model}, nil)
			if doc.Refused[tc.model] != tc.refusal || (len(doc.Eligible) == 1) != (tc.refusal == "") {
				t.Fatalf("eligibility = %+v, want %q", doc, tc.refusal)
			}
			if g.managed.calls() != 0 || g.operator.calls() != 0 {
				t.Fatal("eligibility dispatched upstream")
			}
			w := g.chat(t, chatBody(tc.model), nil)
			if got := eligibilityHTTPReason(t, w); got != tc.refusal {
				t.Fatalf("real chat = %d %s (%q), eligibility = %+v", w.Code, w.Body, got, doc)
			}
		})
	}
}

func TestManagedEligibilityMixedPlanRealChatParity(t *testing.T) {
	for _, reverse := range []bool{false, true} {
		t.Run(fmt.Sprint(reverse), func(t *testing.T) {
			g, owner, _ := cat2OperatorGateway(t, true)
			primary, fallback := "openai/o1-pro", "google/lyria-3-pro-preview"
			if reverse {
				primary, fallback = fallback, primary
			}
			org := managedOptIn()
			org.Routing = &tenant.RoutingConfig{ModelFallbacks: map[string][]string{primary: {fallback}}}
			org.Routing.SetFallbackEnabled(true)
			g.tenants.Set("org-m", org)
			view := &accessGateway{srv: g.srv, store: g.srv.handlers.catalog, orgs: g.tenants}
			doc := managedEligibilityQuery(t, view, "org-m", []string{primary}, nil)
			w := g.chat(t, chatBody(primary), nil)
			if code := eligibilityHTTPReason(t, w); code != "managed_model_not_allowed" || doc.Refused[primary] != code || len(doc.Eligible) != 0 {
				t.Fatalf("ELIG-002: eligibility=%+v chat=%d %s", doc, w.Code, w.Body)
			}
			if g.managed.calls() != 0 || len(owner.Outbox("org-m")) != 0 {
				t.Fatal("mixed plan performed work before admission")
			}
		})
	}
}

func installEligibilityModels(g *managedTestGateway) {
	g.srv.handlers.catalog.Put(&catalog.Snapshot{
		ProviderID: "openrouter", Source: catalog.OriginLive, CatalogSource: catalog.SourceOpenRouter,
		FetchedAt: time.Now(), Models: map[string]*catalog.Model{
			"vendor/allowed": {Prices: catalog.Prices{Prompt: 1e-6, Completion: 2e-6}},
			"vendor/denied":  {Prices: catalog.Prices{Prompt: 1e-6, Completion: 2e-6}},
		},
	})
}

func eligibilityHTTPReason(t *testing.T, w *httptest.ResponseRecorder) string {
	t.Helper()
	if w.Code == http.StatusOK {
		return ""
	}
	var doc struct {
		Error struct {
			Code     string            `json:"code"`
			Metadata map[string]string `json:"metadata"`
		} `json:"error"`
	}
	if err := json.Unmarshal(w.Body.Bytes(), &doc); err != nil {
		t.Fatal(err)
	}
	if reason := doc.Error.Metadata["reason"]; reason != "" {
		return reason
	}
	if doc.Error.Code == codeFutureAGICreditsOff {
		// The read route uses its documented org-level disabled code.
		return "managed_not_enabled"
	}
	return doc.Error.Code
}

func TestManagedEligibilityPartialRolloutIsConservative(t *testing.T) {
	for _, stableEnabled := range []bool{false, true} {
		for _, candidateEnabled := range []bool{false, true} {
			for _, candidateDenies := range []bool{false, true} {
				t.Run(fmt.Sprintf("stable=%t/candidate=%t/deny=%t", stableEnabled, candidateEnabled, candidateDenies), func(t *testing.T) {
					org := managedOptIn()
					text := fmt.Sprintf(`{"managed_models":{"enabled":%t},"routing":{"rollout":{"percent":50,"sticky_by":"request","managed_models":{"enabled":%t,"deny_models":%s}}}}`, stableEnabled, candidateEnabled, map[bool]string{false: `[]`, true: `["vendor/allowed"]`}[candidateDenies])
					if err := json.Unmarshal([]byte(text), org); err != nil {
						t.Fatal(err)
					}
					g := newManagedTestGateway(t, org)
					installEligibilityModels(g)
					g.ledger.SetMicros("org-m", 1000000000)
					view := &accessGateway{srv: g.srv, store: g.srv.handlers.catalog, orgs: g.tenants}
					doc := managedEligibilityQuery(t, view, "org-m", []string{"vendor/allowed"}, nil)
					// Exercise each reachable policy through actual HTTP chat. Forcing
					// the rollout to its endpoints avoids probabilistic bucket coverage.
					var codes []string
					for _, percent := range []int{0, 100} {
						var variant tenant.OrgConfig
						if err := json.Unmarshal([]byte(text), &variant); err != nil {
							t.Fatal(err)
						}
						variant.Routing.Rollout.Percent = percent
						g.tenants.Set("org-m", &variant)
						codes = append(codes, eligibilityHTTPReason(t, g.chat(t, chatBody("vendor/allowed"), nil)))
					}
					want := codes[0]
					if codes[0] != codes[1] {
						want = "managed_eligibility_request_dependent"
					}
					if doc.Refused["vendor/allowed"] != want || (len(doc.Eligible) == 1) != (want == "") {
						t.Fatalf("eligibility = %+v, real policy outcomes = %v", doc, codes)
					}
				})
			}
		}
	}
}

func TestManagedEligibilityAllComplexityTiers(t *testing.T) {
	for _, source := range []string{"org", "global", "org then global"} {
		for _, deny := range []bool{false, true} {
			t.Run(fmt.Sprintf("%s/deny=%t", source, deny), func(t *testing.T) {
				org := managedOptIn()
				if deny {
					org.ManagedModels.DenyModels = []string{"vendor/denied"}
				}
				g := newManagedTestGateway(t, org)
				installEligibilityModels(g)
				g.ledger.SetMicros("org-m", 1000000000)
				cfg := config.ComplexityConfig{Enabled: true, Tiers: map[string]config.ComplexityTierConfig{
					"small": {MaxScore: 0, Model: "vendor/allowed"},
					"large": {MaxScore: 100, Model: "vendor/denied"},
				}}
				if source != "global" {
					org.Routing = &tenant.RoutingConfig{Complexity: &tenant.ComplexityRoutingConfig{Enabled: true, Tiers: map[string]*tenant.ComplexityTier{
						"small": {MaxScore: 0, Model: "vendor/allowed"},
						"large": {MaxScore: 100, Model: "vendor/denied"},
					}}}
					if source == "org then global" {
						org.Routing.Complexity.Tiers["small"].Model = "allowed"
						org.Routing.Complexity.Tiers["large"].Model = "allowed"
					}
					g.tenants.Set("org-m", org)
				}
				if source != "org" {
					g.srv.handlers.complexityAnalyzer = routing.NewComplexityAnalyzer(cfg)
				}
				view := &accessGateway{srv: g.srv, store: g.srv.handlers.catalog, orgs: g.tenants}
				doc := managedEligibilityQuery(t, view, "org-m", []string{"allowed"}, nil)
				want := ""
				if deny {
					want = "managed_eligibility_request_dependent"
				}
				if doc.Refused["allowed"] != want || (len(doc.Eligible) == 1) != !deny {
					t.Fatalf("not every reachable tier was judged: %+v", doc)
				}
				// Qualified names are not rewritten by either complexity stage.
				qualified := managedEligibilityQuery(t, view, "org-m", []string{"vendor/allowed"}, nil)
				if len(qualified.Eligible) != 1 {
					t.Fatalf("qualified model incorrectly branched: %+v", qualified)
				}
				for _, prompt := range []string{"hi", "analyze compare evaluate reason step by step"} {
					body := fmt.Sprintf(`{"model":"allowed","messages":[{"role":"user","content":%q}]}`, prompt)
					code := eligibilityHTTPReason(t, g.chat(t, body, nil))
					if code != "" && code != "managed_model_not_allowed" {
						t.Fatalf("unexpected real chat outcome: %q", code)
					}
					if !deny && code != "" {
						t.Fatalf("advertised tier refused by chat: %s", code)
					}
				}
			})
		}
	}
}

// A recording ledger checks calls, not just unchanged balances: a reserve
// followed by a void would leave the balance unchanged and still be a bug.
type eligibilityRecordingLedger struct {
	billing.Ledger
	calls atomic.Int32
}

func (l *eligibilityRecordingLedger) Reserve(context.Context, string, string, int64, time.Duration, billing.ReserveMode) (billing.ReserveResult, error) {
	l.calls.Add(1)
	return billing.ReserveResult{}, billing.ErrUnavailable
}

func (l *eligibilityRecordingLedger) Settle(context.Context, string, string, billing.Settlement) (billing.SettleResult, error) {
	l.calls.Add(1)
	return billing.SettleResult{}, billing.ErrUnavailable
}

func (l *eligibilityRecordingLedger) Void(context.Context, string, string, billing.Settlement) (billing.SettleResult, error) {
	l.calls.Add(1)
	return billing.SettleResult{}, billing.ErrUnavailable
}

func (l *eligibilityRecordingLedger) Account(context.Context, string) (billing.Account, error) {
	l.calls.Add(1)
	return billing.Account{}, billing.ErrUnavailable
}

func (l *eligibilityRecordingLedger) Grant(context.Context, string, billing.GrantPush) (billing.GrantResult, error) {
	l.calls.Add(1)
	return billing.GrantResult{}, billing.ErrUnavailable
}

func (l *eligibilityRecordingLedger) OutboxPending(context.Context, string) (int64, error) {
	l.calls.Add(1)
	return 0, billing.ErrUnavailable
}

func (l *eligibilityRecordingLedger) MarkNeedsPush(context.Context, string) error {
	l.calls.Add(1)
	return billing.ErrUnavailable
}

func (l *eligibilityRecordingLedger) Kind() string {
	l.calls.Add(1)
	return billing.KindMemory
}

// Each sink name exercises both the normal pipeline and direct post-plugin
// entrypoints; none may run for a marked admission request.
type eligibilityRecordingPlugin struct {
	name  string
	calls atomic.Int32
}

func (p *eligibilityRecordingPlugin) Name() string {
	return p.name
}

func (p *eligibilityRecordingPlugin) Priority() int {
	return 100
}

func (p *eligibilityRecordingPlugin) ProcessRequest(context.Context, *models.RequestContext) pipeline.PluginResult {
	p.calls.Add(1)
	return pipeline.ResultContinue()
}
func (p *eligibilityRecordingPlugin) ProcessResponse(context.Context, *models.RequestContext) pipeline.PluginResult {
	p.calls.Add(1)
	return pipeline.ResultContinue()
}

func TestManagedEligibilityDryRunHasZeroSideEffects(t *testing.T) {
	var plugins []pipeline.Plugin
	var sinks []*eligibilityRecordingPlugin
	for _, name := range []string{"logging", "metrics", "otel", "ratelimit", "settlement", "idempotency"} {
		p := &eligibilityRecordingPlugin{name: name}
		sinks = append(sinks, p)
		plugins = append(plugins, p)
	}
	org := managedOptIn()
	org.ManagedModels.DenyModels = []string{"vendor/denied"}
	g := newManagedTestGatewayWith(t, org, managedGatewayOptions{extraPlugins: plugins})
	installEligibilityModels(g)
	ledger := &eligibilityRecordingLedger{Ledger: billing.NewMemoryLedger()}
	g.ledger = creditsplugin.NewOrgLedger(ledger)
	g.credits.SetOrgLedger(g.ledger, true)
	g.srv.handlers.orgLedger = g.ledger
	var generations atomic.Int32
	g.srv.handlers.SetGenerationRecorder(func(*models.TraceSnapshot) { generations.Add(1) })
	var hooks []string
	g.srv.handlers.hookObserver = func(name, _ string, rc *models.RequestContext) {
		if rc != nil && rc.Flags.AdmissionDryRun != nil {
			hooks = append(hooks, name)
		}
	}
	view := &accessGateway{srv: g.srv, store: g.srv.handlers.catalog, orgs: g.tenants}
	generation, snapshot := g.tenants.Generation(), view.store.Load().ID()
	ledger.calls.Store(0)
	doc := managedEligibilityQuery(t, view, "org-m", []string{"vendor/allowed", "vendor/denied", "missing"}, nil)
	if !reflect.DeepEqual(doc.Eligible, []string{"vendor/allowed"}) {
		t.Fatalf("dry-run result = %+v", doc)
	}
	for _, required := range []string{hookRuntimeIdentity, hookResolveOrgConfig, hookEffectiveOrgConfig, hookApplyRoutingOptions, hookExpandPreset, hookIdempotencyBegin, hookRunBudgetCap, hookCheckEligibility} {
		found := false
		for _, got := range hooks {
			found = found || got == required
		}
		if !found {
			t.Errorf("real pre-dispatch hook %s did not run: %v", required, hooks)
		}
	}
	// Even an accidental continuation into execution or a cleanup path is
	// harmless: these are the same guards a future refactor will encounter.
	rc := models.AcquireRequestContext()
	defer rc.Release()
	rc.Flags.AdmissionDryRun = &models.AdmissionDryRun{}
	rc.Request = &models.ChatCompletionRequest{Model: "vendor/allowed"}
	var dispatches, finalizers atomic.Int32
	err := g.srv.handlers.engine.Process(context.Background(), rc, func(context.Context, *models.RequestContext) error {
		dispatches.Add(1)
		return nil
	})
	if err != nil {
		t.Fatal(err)
	}
	g.srv.handlers.engine.RunPostPlugins(context.Background(), rc)
	g.srv.handlers.engine.RunResponsePlugins(context.Background(), rc, "logging", "otel")
	g.srv.handlers.engine.RunRequestPlugins(context.Background(), rc, "ratelimit")
	g.srv.handlers.recordGenerationFor(rc)
	g.srv.handlers.idempotencyFinish(rc, 200, nil, nil)
	rc.Metadata["org_id"], rc.Metadata["billing_mode"] = "org-m", billingManaged
	rc.Billing.Reserved = true
	g.credits.ProcessRequest(context.Background(), rc)
	g.credits.ProcessResponse(context.Background(), rc)
	g.credits.ReserveAdd(rc, "openrouter", "vendor/allowed")
	g.credits.Void(rc, "probe")
	g.srv.handlers.reserveAdd(rc, "openrouter", "vendor/allowed")
	g.srv.handlers.routeRefused(context.Background(), rc, models.ErrForbidden("probe"))
	provider, _ := g.srv.handlers.registry.GetProvider("openrouter")
	g.srv.handlers.callChat(context.Background(), rc, provider, "openrouter", models.AttemptPrimary, nil)
	(&Handlers{}).dispatchChatCompletion(context.Background(), rc, provider, rc.Request)
	var chunks <-chan models.StreamChunk
	var errs <-chan error
	_ = (&Handlers{}).dispatchStreamChatCompletion(context.Background(), context.Background(), rc, provider, rc.Request, func(_ context.Context, c <-chan models.StreamChunk, e <-chan error) error {
		chunks, errs = c, e
		return nil
	})
	if _, open := <-chunks; open {
		t.Fatal("dry-run produced an upstream chunk")
	}
	if _, open := <-errs; open {
		t.Fatal("dry-run produced an upstream stream error")
	}
	rc.AddFinalizer(func() { finalizers.Add(1) })
	rc.RunFinalizers()
	if ledger.calls.Load() != 0 || g.managed.calls() != 0 || g.operator.calls() != 0 || generations.Load() != 0 || dispatches.Load() != 0 || finalizers.Load() != 0 {
		t.Fatalf("dry-run made calls: ledger=%d managed=%d org=%d generation=%d dispatch=%d finalizer=%d", ledger.calls.Load(), g.managed.calls(), g.operator.calls(), generations.Load(), dispatches.Load(), finalizers.Load())
	}
	for _, sink := range sinks {
		if sink.calls.Load() != 0 {
			t.Errorf("%s received %d dry-run calls", sink.name, sink.calls.Load())
		}
	}
	if generation != g.tenants.Generation() || snapshot != view.store.Load().ID() {
		t.Fatal("dry-run changed tenant or catalog state")
	}
}
