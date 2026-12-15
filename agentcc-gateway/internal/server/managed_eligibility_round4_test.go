package server

import (
	"context"
	"encoding/json"
	"fmt"
	"net/http/httptest"
	"reflect"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/middleware"
	"github.com/futureagi/agentcc-gateway/internal/models"
	capbudget "github.com/futureagi/agentcc-gateway/internal/plugins/budget"
	"github.com/futureagi/agentcc-gateway/internal/providers/admission"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

func TestManagedEligibilityColdOrgProviderDoesNotChangeAdmission(t *testing.T) {
	org := managedOptIn()
	if err := json.Unmarshal([]byte(`{"providers":{"own":{"enabled":true,"api_key":"synthetic","api_format":"openai","models":["vendor/allowed"]}}}`), org); err != nil {
		t.Fatal(err)
	}
	g := newManagedTestGatewayWith(t, org, managedGatewayOptions{configure: func(cfg *config.Config) {
		cfg.Providers["own"] = cfg.Providers["operator"]
	}})
	installEligibilityModels(g)
	view := &accessGateway{srv: g.srv, store: g.srv.handlers.catalog, orgs: g.tenants}
	cache := g.srv.handlers.orgProviderCache
	cache.Evict("org-m") // the first probe after an org-config push is cold
	before := admission.Snapshot()
	for i := 0; i < 3; i++ {
		doc := managedEligibilityQuery(t, view, "org-m", []string{"vendor/allowed"}, nil)
		if doc.Refused["vendor/allowed"] != managedModelNotOffered || len(doc.Eligible) != 0 {
			t.Fatalf("org-owned route must not be advertised as managed: %+v", doc)
		}
		if cache.Count() != 0 || !reflect.DeepEqual(before, admission.Snapshot()) {
			t.Fatal("ELIG-005: probe changed provider cache, live limiters or concurrency metrics")
		}
	}
	if g.managed.calls() != 0 || g.operator.calls() != 0 {
		t.Fatal("probe dispatched upstream")
	}
}

func eligibilityCapsOrg(t *testing.T, policy string) *tenant.OrgConfig {
	t.Helper()
	org := managedOptIn()
	if err := json.Unmarshal([]byte(policy), org); err != nil {
		t.Fatal(err)
	}
	if err := capbudget.ValidateCapPolicy(org); err != nil {
		t.Fatalf("invalid test policy: %v", err)
	}
	return org
}

func TestManagedEligibilityAdmissionCapsReachModelJudge(t *testing.T) {
	for _, policy := range []string{
		`{"budgets":{"enabled":true,"admission_caps_enabled":true,"fail_mode":"closed","no_max_tokens":"clamp"}}`,
		`{"budgets":{"enabled":true,"admission_caps_enabled":true,"fail_mode":"closed","no_max_tokens":"clamp","key_ids":{"other-key":{"limit":1,"period":"daily","hard":true,"action":"block"}}}}`,
	} {
		t.Run(policy, func(t *testing.T) {
			org := eligibilityCapsOrg(t, policy)
			org.ManagedModels.DenyModels = []string{"vendor/denied"}
			g := newManagedTestGateway(t, org)
			installEligibilityModels(g)
			g.ledger.SetMicros("org-m", 1000000000)
			view := &accessGateway{srv: g.srv, store: g.srv.handlers.catalog, orgs: g.tenants}
			judged := 0
			g.srv.handlers.hookObserver = func(hook, _ string, rc *models.RequestContext) {
				if rc != nil && rc.Flags.AdmissionDryRun != nil {
					if rc.InternalService != nil || rc.Metadata["key_type"] != "" || rc.Metadata["authorization"] != "" || capbudget.CapRequestChecked(rc) {
						t.Fatal("probe imported caller authority or bound mutable admission state")
					}
					if hook == hookCheckEligibility {
						judged++
					}
				}
			}
			doc := managedEligibilityQuery(t, view, "org-m", []string{"vendor/allowed", "vendor/denied"}, nil)
			if !reflect.DeepEqual(doc.Eligible, []string{"vendor/allowed"}) || doc.Refused["vendor/denied"] != "managed_model_not_allowed" || judged < 2 {
				t.Fatalf("ELIG-006: caps blocked model admission: %+v, judged=%d", doc, judged)
			}
			if g.managed.calls() != 0 || g.operator.calls() != 0 {
				t.Fatal("eligibility dispatched upstream")
			}
			if reason := eligibilityHTTPReason(t, g.chat(t, chatBody("vendor/allowed"), nil)); reason != "" {
				t.Fatalf("ordinary uncapped-key chat refused: %s", reason)
			}
		})
	}
}

func TestManagedEligibilityCapContextIsNotExecutionAdmission(t *testing.T) {
	org := eligibilityCapsOrg(t, `{"budgets":{"enabled":true,"admission_caps_enabled":true,"fail_mode":"closed","no_max_tokens":"clamp"}}`)
	type callerValue struct{}
	deadline := time.Now().Add(time.Minute)
	parent, cancel := context.WithDeadline(context.Background(), deadline)
	defer cancel()
	parent = context.WithValue(parent, callerValue{}, "caller identity")
	parent = capbudget.WithAdmission(parent, nil)
	ctx := managedEligibilityAdmissionContext(parent, "org-m")
	if ctx.Value(callerValue{}) != nil {
		t.Fatal("caller context value escaped into probe")
	}
	if _, checked := capbudget.AdmissionFromContext(ctx); checked {
		t.Fatal("caller central admission was imported")
	}
	if _, authenticated := middleware.KeyIdentity(ctx); authenticated || middleware.IsInternalService(ctx) || middleware.IsLicenseAuthorized(ctx) {
		t.Fatal("caller authorization escaped into probe")
	}
	if got, ok := ctx.Deadline(); !ok || !got.Equal(deadline) {
		t.Fatal("probe lost cancellation deadline")
	}
	for _, tc := range []struct {
		name    string
		ctx     context.Context
		orgID   string
		dryRun  bool
		allowed bool
	}{
		{"scoped inspection", ctx, "org-m", true, true},
		{"not an execution grant", ctx, "org-m", false, false},
		{"flag alone is insufficient", context.Background(), "org-m", true, false},
		{"scope mismatch", ctx, "another-org", true, false},
	} {
		t.Run(tc.name, func(t *testing.T) {
			rc := models.AcquireRequestContext()
			defer rc.Release()
			rc.Metadata["org_id"] = tc.orgID
			if tc.dryRun {
				rc.Flags.AdmissionDryRun = &models.AdmissionDryRun{}
			}
			r := httptest.NewRequest("POST", "/v1/chat/completions", nil).WithContext(tc.ctx)
			refusal := bindCapChat(r, rc, org)
			if (refusal == nil) != tc.allowed {
				t.Fatalf("allowed=%t, refusal=%v", tc.allowed, refusal)
			}
			if capbudget.CapRequestChecked(rc) || capbudget.RequestAdmission(rc) != nil {
				t.Fatal("probe registered mutable cap admission state")
			}
		})
	}
	cancel()
	if ctx.Err() != context.Canceled {
		t.Fatal("probe lost parent cancellation")
	}
}

func TestManagedEligibilityStillRejectsInvalidCapsPolicy(t *testing.T) {
	org := managedOptIn()
	if err := json.Unmarshal([]byte(`{"budgets":{"enabled":true,"admission_caps_enabled":true,"fail_mode":"open"}}`), org); err != nil {
		t.Fatal(err)
	}
	g := newManagedTestGateway(t, org)
	installEligibilityModels(g)
	view := &accessGateway{srv: g.srv, store: g.srv.handlers.catalog, orgs: g.tenants}
	doc := managedEligibilityQuery(t, view, "org-m", []string{"vendor/allowed"}, nil)
	if len(doc.Eligible) != 0 || doc.Refused["vendor/allowed"] != "call_cap_unenforceable" {
		t.Fatalf("invalid org caps must still be refused: %+v", doc)
	}
}

func TestManagedEligibilityDisabledPrecedesModelErrors(t *testing.T) {
	for _, percent := range []int{0, 50, 100} {
		t.Run(fmt.Sprint(percent), func(t *testing.T) {
			org := &tenant.OrgConfig{}
			text := fmt.Sprintf(`{"managed_models":{"enabled":false},"routing":{"rollout":{"percent":%d,"sticky_by":"request","managed_models":{"enabled":false}}}}`, percent)
			if err := json.Unmarshal([]byte(text), org); err != nil {
				t.Fatal(err)
			}
			g := newManagedTestGateway(t, org)
			view := &accessGateway{srv: g.srv, store: g.srv.handlers.catalog, orgs: g.tenants}
			modelsToCheck := []string{"omega-default", "omega/auto", "auto", "vendor/allowed", "unknown", "missing/model"}
			doc := managedEligibilityQuery(t, view, "org-m", modelsToCheck, nil)
			if len(doc.Eligible) != 0 {
				t.Fatalf("disabled org advertised eligible models: %+v", doc)
			}
			for _, model := range modelsToCheck {
				if doc.Refused[model] != "managed_not_enabled" {
					t.Errorf("ELIG-007: %q got %q", model, doc.Refused[model])
				}
			}
		})
	}
}

func TestManagedEligibilityDisabledRolloutBranchPrecedesAlias(t *testing.T) {
	for _, stableEnabled := range []bool{false, true} {
		org := managedOptIn()
		text := fmt.Sprintf(`{"managed_models":{"enabled":%t},"routing":{"rollout":{"percent":50,"sticky_by":"request","managed_models":{"enabled":%t}}}}`, stableEnabled, !stableEnabled)
		if err := json.Unmarshal([]byte(text), org); err != nil {
			t.Fatal(err)
		}
		g := newManagedTestGateway(t, org)
		variant := tenant.PolicyVariantStable
		if stableEnabled {
			variant = tenant.PolicyVariantCandidate
		}
		probe := &models.AdmissionDryRun{Choices: models.AdmissionChoices{PolicyVariant: variant}}
		if got := g.srv.handlers.managedEligibilityProbe(context.Background(), "org-m", "omega-default", probe); got != "managed_not_enabled" {
			t.Fatalf("ELIG-007: disabled %s branch returned %q", variant, got)
		}
		if len(probe.PolicyVariants) != 2 {
			t.Fatal("disabled early answer lost rollout branch discovery")
		}
	}
}
