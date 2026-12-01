package budget

import (
	"context"
	"encoding/json"
	"reflect"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

func crossingsOf(t *testing.T, rc *models.RequestContext) []thresholdCrossing {
	t.Helper()
	raw, ok := rc.Metadata[metadataKeyThresholdCrossings]
	if !ok {
		return nil
	}
	var out []thresholdCrossing
	if err := json.Unmarshal([]byte(raw), &out); err != nil {
		t.Fatalf("crossings metadata is not JSON: %q: %v", raw, err)
	}
	return out
}

func spendAt(p *Plugin, budgets *tenant.BudgetsConfig, rc *models.RequestContext, cost float64, now time.Time) {
	p.recordOrgHierarchicalSpendAt(budgets, "org-1", rc, cost, now)
}

func TestThresholdsCrossed_EachThresholdOnce(t *testing.T) {
	thresholds := []float64{0.85, 0.95}
	cases := []struct {
		name          string
		before, after float64
		want          []float64
	}{
		{"below every threshold", 10, 80, nil},
		{"crosses the first", 80, 86, []float64{0.85}},
		{"lands exactly on the first", 80, 85, []float64{0.85}},
		{"already above the first", 86, 90, nil},
		{"crosses the second", 90, 96, []float64{0.95}},
		{"crosses both at once", 50, 100, []float64{0.85, 0.95}},
		{"above both", 96, 120, nil},
		{"no spend", 90, 90, nil},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			got := thresholdsCrossed(100, tc.before, tc.after, thresholds)
			if !reflect.DeepEqual(got, tc.want) {
				t.Errorf("thresholdsCrossed(100, %v, %v) = %v, want %v", tc.before, tc.after, got, tc.want)
			}
		})
	}
	if got := thresholdsCrossed(0, 0, 50, thresholds); got != nil {
		t.Errorf("a budget with no limit crossed %v", got)
	}
}

func TestOrgBudgetWarning_OncePerCrossingAndRearmsNextPeriod(t *testing.T) {
	budgets := &tenant.BudgetsConfig{
		Enabled:       true,
		DefaultPeriod: "monthly",
		WarnThreshold: 0.85,
		OrgLimit:      100,
		HardLimit:     false,
	}
	p := New(nil, testPricing(), false, testTenantStore("org-1", budgets))
	may := time.Date(2026, 5, 10, 12, 0, 0, 0, time.UTC)

	below := makeRC("gpt-4o", "openai", nil)
	spendAt(p, budgets, below, 50, may)
	if c := crossingsOf(t, below); c != nil {
		t.Fatalf("spend below the threshold raised %+v", c)
	}

	crossing := makeRC("gpt-4o", "openai", nil)
	spendAt(p, budgets, crossing, 40, may)
	want := []thresholdCrossing{{Level: "org", Period: "monthly", Threshold: 0.85, Limit: 100, Spend: 90}}
	if got := crossingsOf(t, crossing); !reflect.DeepEqual(got, want) {
		t.Fatalf("crossing = %+v, want %+v", got, want)
	}

	repeat := makeRC("gpt-4o", "openai", nil)
	spendAt(p, budgets, repeat, 5, may)
	if c := crossingsOf(t, repeat); c != nil {
		t.Fatalf("a request above an already-crossed threshold raised %+v", c)
	}

	june := makeRC("gpt-4o", "openai", nil)
	spendAt(p, budgets, june, 90, may.AddDate(0, 1, 0))
	if got := crossingsOf(t, june); len(got) != 1 || got[0].Spend != 90 {
		t.Fatalf("a new period did not re-arm the threshold: %+v", got)
	}
}

func TestKeyBudgetWarning_SoftBudgetStillWarns(t *testing.T) {
	soft := false
	budgets := &tenant.BudgetsConfig{
		Enabled:       true,
		DefaultPeriod: "daily",
		WarnThreshold: 0.8,
		Keys: map[string]*tenant.BudgetLevelConfig{
			"ci-key": {Limit: 10, Hard: &soft},
		},
	}
	p := New(nil, testPricing(), false, testTenantStore("org-1", budgets))

	rc := makeRC("gpt-4o", "openai", map[string]string{"auth_key_name": "ci-key"})
	spendAt(p, budgets, rc, 9, time.Date(2026, 5, 10, 12, 0, 0, 0, time.UTC))
	got := crossingsOf(t, rc)
	if len(got) != 1 || got[0].Level != "key" || got[0].Key != "ci-key" || got[0].Threshold != 0.8 || got[0].Limit != 10 {
		t.Fatalf("soft key budget crossing = %+v", got)
	}
}

// The shared ledger holds every replica's spend, so its total decides the
// crossing, not this replica's own counter.
func TestOrgBudgetWarning_SharedLedgerTotalDecides(t *testing.T) {
	budgets := &tenant.BudgetsConfig{
		Enabled:       true,
		DefaultPeriod: "monthly",
		WarnThreshold: 0.85,
		OrgLimit:      100,
	}
	p := New(nil, testPricing(), false, testTenantStore("org-1", budgets))
	ledger := &outageLedger{available: true, readOK: true, total: 80}
	p.SetRedisBudget(ledger)

	rc := makeRC("gpt-4o", "openai", nil)
	spendAt(p, budgets, rc, 10, time.Now().UTC())
	got := crossingsOf(t, rc)
	if len(got) != 1 || got[0].Spend != 90 {
		t.Fatalf("crossing from the shared total = %+v", got)
	}
}

func TestOrgBudgetWarning_ProcessResponseSetsCrossingMetadata(t *testing.T) {
	budgets := &tenant.BudgetsConfig{
		Enabled:       true,
		DefaultPeriod: "monthly",
		WarnThreshold: 0.5,
		OrgLimit:      10,
	}
	p := New(nil, testPricing(), false, testTenantStore("org-1", budgets))

	rc := makeRC("gpt-4o", "openai", map[string]string{
		tenant.MetadataKeyOrgID: "org-1",
		"cost":                  "6.00",
	})
	rc.Response = &models.ChatCompletionResponse{}
	p.ProcessResponse(context.Background(), rc)
	if got := crossingsOf(t, rc); len(got) != 1 || got[0].Threshold != 0.5 {
		t.Fatalf("ProcessResponse crossing = %+v", got)
	}
}
