package budget

// OME-1159: while the start-up spend seed is pending (RequireSpendSeed), a
// call held to an org budget level that blocks is refused 503
// budget_state_unavailable; a warn level, an org with budgets.fail_mode=open
// and an org with no budget are not held; MarkSpendSeeded lifts the hold.

import (
	"context"
	"net/http"
	"strings"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

func TestOME1159SeedHoldRefusesOnlyBlockingLevelsUntilSeeded(t *testing.T) {
	store := tenant.NewStore()
	store.Set("org-block", &tenant.OrgConfig{Budgets: &tenant.BudgetsConfig{Enabled: true, OrgLimit: 5, HardLimit: true}})
	store.Set("org-team", &tenant.OrgConfig{Budgets: &tenant.BudgetsConfig{Enabled: true,
		Teams: map[string]*tenant.BudgetLevelConfig{"eng": {Limit: 5}}}})
	store.Set("org-warn", &tenant.OrgConfig{Budgets: &tenant.BudgetsConfig{Enabled: true, OrgLimit: 5}})
	store.Set("org-open", &tenant.OrgConfig{Budgets: &tenant.BudgetsConfig{Enabled: true, OrgLimit: 5, HardLimit: true, FailMode: "open"}})
	store.Set("org-none", &tenant.OrgConfig{})
	store.Set("org-daily", &tenant.OrgConfig{Budgets: &tenant.BudgetsConfig{Enabled: true, OrgLimit: 5, HardLimit: true, OrgPeriod: "daily"}})
	p := New(nil, NewPricingLookup(nil), false, store)

	req := func(org, team string) *models.APIError {
		rc := &models.RequestContext{Model: "gpt-4o", Provider: "openai",
			Metadata: map[string]string{tenant.MetadataKeyOrgID: org}}
		if team != "" {
			rc.Metadata["key_team"] = team
		}
		return p.ProcessRequest(context.Background(), rc).Error
	}

	p.RequireSpendSeed()
	for _, tc := range []struct{ org, team, name string }{
		{"org-block", "", "org budget"},
		{"org-team", "eng", "team 'eng' budget"},
		{"org-daily", "", "org budget"}, // not the gateway's default period
	} {
		err := req(tc.org, tc.team)
		if err == nil || err.Status != http.StatusServiceUnavailable || err.Code != "budget_state_unavailable" {
			t.Fatalf("%s before the seed: %+v, want 503 budget_state_unavailable", tc.org, err)
		}
		if meta, ok := err.Metadata.(models.PaymentMeta); !ok || meta.RemedyHint != "retry" || meta.Reason != models.ReasonRedisUnavailable {
			t.Fatalf("%s refusal metadata %+v, want remedy_hint retry and reason redis_unavailable (the Console's retry guidance)", tc.org, err.Metadata)
		}
		if !strings.Contains(err.Message, "The "+tc.name+" cannot be checked right now") || !strings.HasSuffix(err.Message, "Retry shortly.") || err.RetryAfterSec <= 0 {
			t.Fatalf("%s refusal %q (Retry-After %d)", tc.org, err.Message, err.RetryAfterSec)
		}
	}
	for _, tc := range []struct{ org, team string }{
		{"org-team", "ops"}, // a team with no budget
		{"org-warn", ""},
		{"org-open", ""},
		{"org-none", ""},
	} {
		if err := req(tc.org, tc.team); err != nil {
			t.Fatalf("%s/%s held before the seed: %d %s", tc.org, tc.team, err.Status, err.Code)
		}
	}

	p.HoldLateOrg("org-block")
	p.MarkSpendSeeded()
	if err := req("org-block", ""); err == nil || err.Code != "budget_state_unavailable" {
		t.Fatalf("a late org after the summary's seed: %+v, want 503 budget_state_unavailable until its own seed", err)
	}
	if err := req("org-team", "eng"); err != nil {
		t.Fatalf("after the seed an org under its budget was refused: %d %s", err.Status, err.Code)
	}
	p.ReleaseLateOrg("org-block")
	if err := req("org-block", ""); err != nil {
		t.Fatalf("after its own seed an org under its budget was refused: %d %s", err.Status, err.Code)
	}
}
