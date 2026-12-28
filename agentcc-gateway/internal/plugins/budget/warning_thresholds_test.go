package budget

import (
	"context"
	"encoding/json"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

func decodeWarnings(t *testing.T, rc *models.RequestContext) []BudgetWarning {
	t.Helper()
	raw := rc.Metadata[MetadataKeyBudgetWarnings]
	if raw == "" {
		return nil
	}
	var out []BudgetWarning
	if err := json.Unmarshal([]byte(raw), &out); err != nil {
		t.Fatalf("invalid %s JSON %q: %v", MetadataKeyBudgetWarnings, raw, err)
	}
	return out
}

func runSpend(t *testing.T, p *Plugin, cost string, meta map[string]string) *models.RequestContext {
	t.Helper()
	rc := r7RC(meta)
	rc.Metadata["cost"] = cost
	rc.Response = &models.ChatCompletionResponse{}
	p.ProcessResponse(context.Background(), rc)
	return rc
}

func TestBudgetWarningThresholdsEmitOncePerThresholdAndRearmOnNewPeriod(t *testing.T) {
	hard := true
	cfg := &tenant.BudgetsConfig{
		Enabled:       true,
		DefaultPeriod: "daily",
		Keys: map[string]*tenant.BudgetLevelConfig{
			"ci": {
				Limit:           100.0,
				Period:          "daily",
				Hard:            &hard,
				AlertThresholds: []float64{0.85, 0.95},
			},
		},
	}
	p, clock := r7Plugin(t, cfg)
	meta := map[string]string{"auth_key_name": "ci"}

	// Below 85% ($50): emits nothing.
	rc := runSpend(t, p, "50.00", meta)
	if got := decodeWarnings(t, rc); len(got) != 0 {
		t.Fatalf("below threshold: got %+v, want none", got)
	}

	// Crosses 85% ($50 + $35 = $85): emits exactly one 0.85 warning.
	rc = runSpend(t, p, "35.00", meta)
	got := decodeWarnings(t, rc)
	if len(got) != 1 || got[0].Level != "key:ci" || got[0].Period != "daily" || got[0].Threshold != 0.85 {
		t.Fatalf("crossing 85%%: got %+v, want single key:ci 0.85 warning", got)
	}

	// Repeat request still above 85% but below 95% ($85 + $5 = $90): emits nothing.
	rc = runSpend(t, p, "5.00", meta)
	if got := decodeWarnings(t, rc); len(got) != 0 {
		t.Fatalf("repeat above 85%%: got %+v, want none", got)
	}

	// Crosses 95% ($90 + $6 = $96): emits exactly one 0.95 warning.
	rc = runSpend(t, p, "6.00", meta)
	got = decodeWarnings(t, rc)
	if len(got) != 1 || got[0].Level != "key:ci" || got[0].Threshold != 0.95 {
		t.Fatalf("crossing 95%%: got %+v, want single key:ci 0.95 warning", got)
	}

	// Repeat above 95% ($96 + $1 = $97): emits nothing.
	rc = runSpend(t, p, "1.00", meta)
	if got := decodeWarnings(t, rc); len(got) != 0 {
		t.Fatalf("repeat above 95%%: got %+v, want none", got)
	}

	// Advance into the next daily period: thresholds re-arm.
	clock.add(24 * time.Hour)
	rc = runSpend(t, p, "85.00", meta)
	got = decodeWarnings(t, rc)
	if len(got) != 1 || got[0].Level != "key:ci" || got[0].Threshold != 0.85 {
		t.Fatalf("new period crossing 85%%: got %+v, want single re-armed 0.85 warning", got)
	}
}

func TestOrgBudgetWarningThresholdUsesWarnThresholdFallback(t *testing.T) {
	cfg := &tenant.BudgetsConfig{
		Enabled:       true,
		DefaultPeriod: "monthly",
		OrgLimit:      100.0,
		WarnThreshold: 0.8,
	}
	p, _ := r7Plugin(t, cfg)

	rc := runSpend(t, p, "79.00", nil)
	if got := decodeWarnings(t, rc); len(got) != 0 {
		t.Fatalf("below org warn threshold: got %+v, want none", got)
	}

	rc = runSpend(t, p, "2.00", nil)
	got := decodeWarnings(t, rc)
	if len(got) != 1 || got[0].Level != "org" || got[0].Threshold != 0.8 {
		t.Fatalf("crossing org 80%%: got %+v, want single org 0.8 warning", got)
	}

	rc = runSpend(t, p, "5.00", nil)
	if got := decodeWarnings(t, rc); len(got) != 0 {
		t.Fatalf("repeat above org 80%%: got %+v, want none", got)
	}
}
