package budget

import (
	"context"
	"maps"
	"testing"

	budgetpkg "github.com/futureagi/agentcc-gateway/internal/budget"
	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

var _ pipeline.ModelAdmission = (*Plugin)(nil)

func TestAdmitModel_GlobalPerModelLimitAppliesToGivenModel(t *testing.T) {
	tracker := testTracker()
	p := New(tracker, testPricing(), true, nil)
	// The org level allows gpt-4o at most 3000 of its 10000.
	tracker.RecordSpend("", "", "", "gpt-4o", nil, 3000.00)

	rc := makeRC("gpt-3.5-turbo", "openai", map[string]string{})
	if result := p.ProcessRequest(context.Background(), rc); result.Error != nil {
		t.Fatalf("requested model refused: %s", result.Error.Message)
	}
	err := p.AdmitModel(context.Background(), rc, "gpt-4o")
	if err == nil || err.Status != 429 || err.Code != "budget_exceeded" {
		t.Fatalf("model over its per-model limit admitted: %+v", err)
	}
	if err := p.AdmitModel(context.Background(), rc, "gpt-3.5-turbo"); err != nil {
		t.Fatalf("model within budget refused: %s", err.Message)
	}
}

func TestAdmitModel_OrgPerModelLimitAppliesToGivenModel(t *testing.T) {
	store := testTenantStore("org-1", &tenant.BudgetsConfig{
		Enabled:       true,
		DefaultPeriod: "monthly",
		WarnThreshold: 0.8,
		Teams: map[string]*tenant.BudgetLevelConfig{
			"engineering": {Limit: 1000.0, PerModel: map[string]float64{"gpt-4o": 50.0}},
		},
	})
	p := New(nil, testPricing(), false, store)
	spent := makeRC("gpt-4o", "openai", map[string]string{"key_org_id": "org-1", "key_team": "engineering", "cost": "50.00"})
	spent.Response = &models.ChatCompletionResponse{}
	p.ProcessResponse(context.Background(), spent)

	rc := makeRC("gpt-4o-mini", "openai", map[string]string{"key_org_id": "org-1", "key_team": "engineering"})
	if result := p.ProcessRequest(context.Background(), rc); result.Error != nil {
		t.Fatalf("requested model refused: %s", result.Error.Message)
	}
	before := maps.Clone(rc.Metadata)
	err := p.AdmitModel(context.Background(), rc, "gpt-4o")
	if err == nil || err.Status != 429 || err.Code != "org_budget_exceeded" {
		t.Fatalf("model over its org per-model limit admitted: %+v", err)
	}
	if !maps.Equal(before, rc.Metadata) {
		t.Errorf("AdmitModel changed request metadata: %v -> %v", before, rc.Metadata)
	}
	if err := p.AdmitModel(context.Background(), rc, "gpt-4o-mini"); err != nil {
		t.Fatalf("model within budget refused: %s", err.Message)
	}
}

func TestProcessResponse_FallbackSpendCountsAgainstFallbackOrgPerModelLimit(t *testing.T) {
	store := testTenantStore("org-1", &tenant.BudgetsConfig{
		Enabled:       true,
		DefaultPeriod: "monthly",
		WarnThreshold: 0.8,
		Teams: map[string]*tenant.BudgetLevelConfig{
			"engineering": {Limit: 1000.0, PerModel: map[string]float64{"gpt-4o": 50.0, "gpt-4o-mini": 50.0}},
		},
	})
	p := New(nil, testPricing(), false, store)
	// Each request asks for gpt-4o-mini and is served by its fallback gpt-4o.
	for i := 0; i < 2; i++ {
		served := makeRC("gpt-4o-mini", "openai", map[string]string{"key_org_id": "org-1", "key_team": "engineering", "cost": "25.00"})
		served.FallbackModel = "gpt-4o"
		served.Response = &models.ChatCompletionResponse{}
		p.ProcessResponse(context.Background(), served)
	}

	rc := makeRC("gpt-4o-mini", "openai", map[string]string{"key_org_id": "org-1", "key_team": "engineering"})
	if err := p.AdmitModel(context.Background(), rc, "gpt-4o"); err == nil || err.Code != "org_budget_exceeded" {
		t.Fatalf("fallback model past its per-model limit admitted: %+v", err)
	}
	if result := p.ProcessRequest(context.Background(), rc); result.Error != nil {
		t.Fatalf("requested model charged for its fallback's spend: %s", result.Error.Message)
	}
}

func TestProcessResponse_FallbackSpendCountsAgainstFallbackGlobalPerModelLimit(t *testing.T) {
	tracker := testTracker()
	p := New(tracker, testPricing(), true, nil)
	// The org level allows gpt-4o at most 3000 of its 10000.
	served := makeRC("gpt-3.5-turbo", "openai", map[string]string{"cost": "3000.00"})
	served.FallbackModel = "gpt-4o"
	served.Response = &models.ChatCompletionResponse{}
	p.ProcessResponse(context.Background(), served)

	rc := makeRC("gpt-3.5-turbo", "openai", map[string]string{})
	if err := p.AdmitModel(context.Background(), rc, "gpt-4o"); err == nil || err.Code != "budget_exceeded" {
		t.Fatalf("fallback model past its per-model limit admitted: %+v", err)
	}
}

func TestOrgPerModelLimit_ProviderPrefixedAndBareModelShareOneCounter(t *testing.T) {
	store := testTenantStore("org-1", &tenant.BudgetsConfig{
		Enabled:       true,
		DefaultPeriod: "monthly",
		WarnThreshold: 0.8,
		Teams: map[string]*tenant.BudgetLevelConfig{
			"engineering": {Limit: 1000.0, PerModel: map[string]float64{"gpt-4o": 50.0}},
		},
	})
	p := New(nil, testPricing(), false, store)
	meta := map[string]string{"key_org_id": "org-1", "key_team": "engineering"}
	spent := makeRC("openai/gpt-4o", "openai", map[string]string{"key_org_id": "org-1", "key_team": "engineering", "cost": "50.00"})
	spent.Response = &models.ChatCompletionResponse{}
	p.ProcessResponse(context.Background(), spent)

	for _, model := range []string{"gpt-4o", "openai/gpt-4o"} {
		rc := makeRC(model, "openai", maps.Clone(meta))
		result := p.ProcessRequest(context.Background(), rc)
		if result.Error == nil || result.Error.Code != "org_budget_exceeded" {
			t.Errorf("request for %q past the shared per-model limit admitted: %+v", model, result.Error)
		}
		if err := p.AdmitModel(context.Background(), rc, model); err == nil || err.Code != "org_budget_exceeded" {
			t.Errorf("AdmitModel(%q) past the shared per-model limit admitted: %+v", model, err)
		}
	}
}

func TestGlobalPerModelLimit_ProviderPrefixedModelCountsAgainstBareLimit(t *testing.T) {
	tracker := testTracker()
	p := New(tracker, testPricing(), true, nil)
	// The org level allows gpt-4o at most 3000 of its 10000.
	spent := makeRC("openai/gpt-4o", "openai", map[string]string{"cost": "3000.00"})
	spent.Response = &models.ChatCompletionResponse{}
	p.ProcessResponse(context.Background(), spent)

	rc := makeRC("openai/gpt-4o", "openai", map[string]string{})
	if result := p.ProcessRequest(context.Background(), rc); result.Error == nil || result.Error.Code != "budget_exceeded" {
		t.Fatalf("prefixed spelling admitted past the per-model limit:%+v", result.Error)
	}
	rc = makeRC("gpt-4o", "openai", map[string]string{})
	if result := p.ProcessRequest(context.Background(), rc); result.Error == nil || result.Error.Code != "budget_exceeded" {
		t.Fatalf("bare spelling not charged for prefixed spend: %+v", result.Error)
	}
}

func TestGlobalPerModelLimit_ProviderPrefixedConfiguredKeyLimitsBothSpellings(t *testing.T) {
	tracker := budgetpkg.NewTracker(config.BudgetsConfig{
		Enabled:       true,
		DefaultPeriod: "monthly",
		WarnThreshold: 0.8,
		Org: &config.BudgetLevelConfig{
			Limit:    10000.00,
			PerModel: map[string]float64{"openai/gpt-4o": 50.00},
		},
	})
	p := New(tracker, testPricing(), true, nil)
	spent := makeRC("gpt-4o", "openai", map[string]string{"cost": "50.00"})
	spent.Response = &models.ChatCompletionResponse{}
	p.ProcessResponse(context.Background(), spent)

	for _, model := range []string{"gpt-4o", "openai/gpt-4o"} {
		rc := makeRC(model, "openai", map[string]string{})
		if result := p.ProcessRequest(context.Background(), rc); result.Error == nil || result.Error.Code != "budget_exceeded" {
			t.Errorf("request for %q past the configured per-model limit admitted: %+v", model, result.Error)
		}
	}
}

func TestGlobalPerModelLimit_CollapsedKeysKeepStricterLimit(t *testing.T) {
	tracker := budgetpkg.NewTracker(config.BudgetsConfig{
		Enabled:       true,
		DefaultPeriod: "monthly",
		WarnThreshold: 0.8,
		Org: &config.BudgetLevelConfig{
			Limit:    10000.00,
			PerModel: map[string]float64{"gpt-4o": 80.00, "openai/gpt-4o": 50.00},
		},
	})
	p := New(tracker, testPricing(), true, nil)
	spent := makeRC("gpt-4o", "openai", map[string]string{"cost": "60.00"})
	spent.Response = &models.ChatCompletionResponse{}
	p.ProcessResponse(context.Background(), spent)

	rc := makeRC("gpt-4o", "openai", map[string]string{})
	if result := p.ProcessRequest(context.Background(), rc); result.Error == nil || result.Error.Code != "budget_exceeded" {
		t.Fatalf("spend past the stricter of two collapsed limits admitted: %+v", result.Error)
	}
}

func TestOrgPerModelLimit_ProviderPrefixedConfiguredKeyLimitsBothSpellings(t *testing.T) {
	store := testTenantStore("org-1", &tenant.BudgetsConfig{
		Enabled:       true,
		DefaultPeriod: "monthly",
		WarnThreshold: 0.8,
		Teams: map[string]*tenant.BudgetLevelConfig{
			"engineering": {Limit: 1000.0, PerModel: map[string]float64{"openai/gpt-4o": 50.0}},
		},
	})
	p := New(nil, testPricing(), false, store)
	spent := makeRC("gpt-4o", "openai", map[string]string{"key_org_id": "org-1", "key_team": "engineering", "cost": "50.00"})
	spent.Response = &models.ChatCompletionResponse{}
	p.ProcessResponse(context.Background(), spent)

	for _, model := range []string{"gpt-4o", "openai/gpt-4o"} {
		rc := makeRC(model, "openai", map[string]string{"key_org_id": "org-1", "key_team": "engineering"})
		result := p.ProcessRequest(context.Background(), rc)
		if result.Error == nil || result.Error.Code != "org_budget_exceeded" {
			t.Errorf("request for %q past the configured per-model limit admitted: %+v", model, result.Error)
		}
	}
}

func TestOrgPerModelLimit_CollapsedKeysKeepStricterLimit(t *testing.T) {
	store := testTenantStore("org-1", &tenant.BudgetsConfig{
		Enabled:       true,
		DefaultPeriod: "monthly",
		WarnThreshold: 0.8,
		Teams: map[string]*tenant.BudgetLevelConfig{
			"engineering": {Limit: 1000.0, PerModel: map[string]float64{"gpt-4o": 80.0, "openai/gpt-4o": 50.0}},
		},
	})
	p := New(nil, testPricing(), false, store)
	spent := makeRC("gpt-4o", "openai", map[string]string{"key_org_id": "org-1", "key_team": "engineering", "cost": "60.00"})
	spent.Response = &models.ChatCompletionResponse{}
	p.ProcessResponse(context.Background(), spent)

	rc := makeRC("gpt-4o", "openai", map[string]string{"key_org_id": "org-1", "key_team": "engineering"})
	result := p.ProcessRequest(context.Background(), rc)
	if result.Error == nil || result.Error.Code != "org_budget_exceeded" {
		t.Fatalf("spend past the stricter of two collapsed limits admitted: %+v", result.Error)
	}
}

func TestAdmitModel_SoftLevelAndNoSpendAdmit(t *testing.T) {
	store := testTenantStore("org-1", &tenant.BudgetsConfig{
		Enabled:       true,
		DefaultPeriod: "monthly",
		Teams: map[string]*tenant.BudgetLevelConfig{
			"marketing": {Limit: 1000.0, Hard: boolPtr(false), PerModel: map[string]float64{"gpt-4o": 50.0}},
		},
	})
	p := New(nil, testPricing(), false, store)
	spent := makeRC("gpt-4o", "openai", map[string]string{"key_org_id": "org-1", "key_team": "marketing", "cost": "50.00"})
	spent.Response = &models.ChatCompletionResponse{}
	p.ProcessResponse(context.Background(), spent)

	rc := makeRC("gpt-4o-mini", "openai", map[string]string{"key_org_id": "org-1", "key_team": "marketing"})
	if err := p.AdmitModel(context.Background(), rc, "gpt-4o"); err != nil {
		t.Fatalf("soft per-model limit refused: %s", err.Message)
	}

	tracker := testTracker()
	tracker.RecordSpend("", "", "", "gpt-4o", nil, 3000.00)
	noSpend := makeRC("gpt-3.5-turbo", "openai", map[string]string{})
	noSpend.Flags.NoSpend = true
	if err := New(tracker, testPricing(), true, nil).AdmitModel(context.Background(), noSpend, "gpt-4o"); err != nil {
		t.Fatalf("call that cannot spend refused: %s", err.Message)
	}
}
