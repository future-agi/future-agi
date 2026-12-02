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

func thresholdsOf(crossings []thresholdCrossing) []float64 {
	var out []float64
	for _, c := range crossings {
		out = append(out, c.Threshold)
	}
	return out
}

// Each of several thresholds is reported once per period, on the request
// that passed it, and every one of them re-arms in the next period.
func TestOrgBudgetWarning_MultipleThresholdsEachOncePerPeriod(t *testing.T) {
	budgets := &tenant.BudgetsConfig{
		Enabled:        true,
		DefaultPeriod:  "monthly",
		WarnThresholds: []float64{0.95, 0.8},
		OrgLimit:       100,
	}
	p := New(nil, testPricing(), false, testTenantStore("org-1", budgets))
	may := time.Date(2026, 5, 10, 12, 0, 0, 0, time.UTC)

	steps := []struct {
		name string
		cost float64
		want []float64
	}{
		{"below both", 50, nil},
		{"crosses the 80% threshold", 35, []float64{0.8}},
		{"above 80%, below 95%", 5, nil},
		{"crosses the 95% threshold", 6, []float64{0.95}},
		{"above both", 10, nil},
		{"over the limit", 20, nil},
	}
	for _, step := range steps {
		rc := makeRC("gpt-4o", "openai", nil)
		spendAt(p, budgets, rc, step.cost, may)
		if got := thresholdsOf(crossingsOf(t, rc)); !reflect.DeepEqual(got, step.want) {
			t.Fatalf("%s: crossed %v, want %v", step.name, got, step.want)
		}
	}

	// A new period re-arms both; one request passing both reports both.
	june := makeRC("gpt-4o", "openai", nil)
	spendAt(p, budgets, june, 99, may.AddDate(0, 1, 0))
	got := crossingsOf(t, june)
	want := []thresholdCrossing{
		{Level: "org", Period: "monthly", Threshold: 0.8, Limit: 100, Spend: 99},
		{Level: "org", Period: "monthly", Threshold: 0.95, Limit: 100, Spend: 99},
	}
	if !reflect.DeepEqual(got, want) {
		t.Fatalf("new period crossings = %+v, want %+v", got, want)
	}
	again := makeRC("gpt-4o", "openai", nil)
	spendAt(p, budgets, again, 1, may.AddDate(0, 1, 0))
	if c := crossingsOf(t, again); c != nil {
		t.Fatalf("a crossed threshold fired again in the same period: %+v", c)
	}
}

// The legacy single warn_threshold still works alone, and joins the list
// when both are set.
func TestOrgBudgetWarning_LegacyThresholdJoinsTheList(t *testing.T) {
	cases := []struct {
		name    string
		budgets tenant.BudgetsConfig
		want    []float64
	}{
		{"legacy only", tenant.BudgetsConfig{WarnThreshold: 0.6}, []float64{0.6}},
		{"list only", tenant.BudgetsConfig{WarnThresholds: []float64{0.7, 0.9}}, []float64{0.7, 0.9}},
		{"legacy and list", tenant.BudgetsConfig{WarnThreshold: 0.5, WarnThresholds: []float64{0.9}}, []float64{0.5, 0.9}},
		{"legacy repeated in the list", tenant.BudgetsConfig{WarnThreshold: 0.8, WarnThresholds: []float64{0.8, 0.95}}, []float64{0.8, 0.95}},
		{"neither", tenant.BudgetsConfig{}, []float64{0.8}},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			budgets := tc.budgets
			budgets.Enabled = true
			budgets.DefaultPeriod = "monthly"
			budgets.OrgLimit = 100
			p := New(nil, testPricing(), false, testTenantStore("org-1", &budgets))

			// One request from zero to the limit passes every threshold.
			rc := makeRC("gpt-4o", "openai", nil)
			spendAt(p, &budgets, rc, 100, time.Date(2026, 5, 10, 12, 0, 0, 0, time.UTC))
			if got := thresholdsOf(crossingsOf(t, rc)); !reflect.DeepEqual(got, tc.want) {
				t.Fatalf("crossed %v, want %v", got, tc.want)
			}
		})
	}
}

func TestKeyBudgetWarning_SoftBudgetWarnsAtEveryThreshold(t *testing.T) {
	soft := false
	budgets := &tenant.BudgetsConfig{
		Enabled:        true,
		DefaultPeriod:  "daily",
		WarnThresholds: []float64{0.5, 0.9},
		Keys: map[string]*tenant.BudgetLevelConfig{
			"ci-key": {Limit: 10, Hard: &soft},
		},
	}
	p := New(nil, testPricing(), false, testTenantStore("org-1", budgets))
	day := time.Date(2026, 5, 10, 12, 0, 0, 0, time.UTC)
	meta := map[string]string{"auth_key_name": "ci-key"}

	first := makeRC("gpt-4o", "openai", meta)
	spendAt(p, budgets, first, 6, day)
	if got := crossingsOf(t, first); len(got) != 1 || got[0].Level != "key" || got[0].Key != "ci-key" || got[0].Threshold != 0.5 {
		t.Fatalf("first soft key crossing = %+v", got)
	}
	second := makeRC("gpt-4o", "openai", meta)
	spendAt(p, budgets, second, 3, day)
	if got := crossingsOf(t, second); len(got) != 1 || got[0].Threshold != 0.9 || got[0].Limit != 10 {
		t.Fatalf("second soft key crossing = %+v", got)
	}
	// Past the limit a soft budget still records spend, and warns no more.
	third := makeRC("gpt-4o", "openai", meta)
	spendAt(p, budgets, third, 5, day)
	if c := crossingsOf(t, third); c != nil {
		t.Fatalf("soft key budget past its limit raised %+v", c)
	}
	// The next day re-arms both thresholds.
	nextDay := makeRC("gpt-4o", "openai", meta)
	spendAt(p, budgets, nextDay, 9, day.AddDate(0, 0, 1))
	if got := thresholdsOf(crossingsOf(t, nextDay)); !reflect.DeepEqual(got, []float64{0.5, 0.9}) {
		t.Fatalf("next day crossings = %v", got)
	}
}

// The shared ledger's total decides every threshold, so a threshold another
// replica's spend already passed is not reported again here.
func TestOrgBudgetWarning_SharedLedgerDecidesEachThreshold(t *testing.T) {
	budgets := &tenant.BudgetsConfig{
		Enabled:        true,
		DefaultPeriod:  "monthly",
		WarnThresholds: []float64{0.8, 0.95},
		OrgLimit:       100,
	}
	p := New(nil, testPricing(), false, testTenantStore("org-1", budgets))
	ledger := &outageLedger{available: true, readOK: true, total: 85}
	p.SetRedisBudget(ledger)

	rc := makeRC("gpt-4o", "openai", nil)
	spendAt(p, budgets, rc, 11, time.Now().UTC())
	got := crossingsOf(t, rc)
	if len(got) != 1 || got[0].Threshold != 0.95 || got[0].Spend != 96 {
		t.Fatalf("crossings from the shared total = %+v", got)
	}
}

// Before the provider call, a request is flagged at the lowest threshold.
func TestOrgBudgetWarning_RequestFlaggedAtLowestThreshold(t *testing.T) {
	budgets := &tenant.BudgetsConfig{
		Enabled:        true,
		DefaultPeriod:  "monthly",
		WarnThresholds: []float64{0.95, 0.9},
		OrgLimit:       100,
	}
	p := New(nil, testPricing(), false, testTenantStore("org-1", budgets))
	spendAt(p, budgets, makeRC("gpt-4o", "openai", nil), 85, time.Now().UTC())

	below := makeRC("gpt-4o", "openai", map[string]string{tenant.MetadataKeyOrgID: "org-1"})
	p.ProcessRequest(context.Background(), below)
	if below.Metadata["org_budget_warning"] == "true" {
		t.Fatal("85% spend was flagged below the lowest threshold of 90%")
	}

	spendAt(p, budgets, makeRC("gpt-4o", "openai", nil), 5, time.Now().UTC())
	at := makeRC("gpt-4o", "openai", map[string]string{tenant.MetadataKeyOrgID: "org-1"})
	p.ProcessRequest(context.Background(), at)
	if at.Metadata["org_budget_warning"] != "true" {
		t.Fatal("90% spend was not flagged at the lowest threshold")
	}
}

// Amounts are compared in micro-dollars: a spend that reached a line on an
// earlier request is not below it again because of float subtraction.
func TestThresholdsCrossed_ComparesInMicros(t *testing.T) {
	after, cost := 0.3, 0.2
	before := after - cost // 0.09999999999999998 in float64
	if got := thresholdsCrossed(1, before, after, []float64{0.1}); got != nil {
		t.Fatalf("spend already at the 10%% line crossed it again: %v", got)
	}
	if got := thresholdsCrossed(1, 0, 0.1, []float64{0.1}); !reflect.DeepEqual(got, []float64{0.1}) {
		t.Fatalf("spend landing on the 10%% line = %v, want [0.1]", got)
	}
}

// Without Redis, a config change drops the org's counters and spend rebuilds
// from zero; a threshold that already fired in the period does not fire again,
// and one that has not fired still does.
func TestOrgBudgetWarning_ConfigChangeDoesNotRefireLocally(t *testing.T) {
	budgets := &tenant.BudgetsConfig{
		Enabled:        true,
		DefaultPeriod:  "monthly",
		WarnThresholds: []float64{0.8, 0.95},
		OrgLimit:       100,
	}
	p := New(nil, testPricing(), false, testTenantStore("org-1", budgets))
	may := time.Date(2026, 5, 10, 12, 0, 0, 0, time.UTC)

	first := makeRC("gpt-4o", "openai", nil)
	spendAt(p, budgets, first, 85, may)
	if got := thresholdsOf(crossingsOf(t, first)); !reflect.DeepEqual(got, []float64{0.8}) {
		t.Fatalf("first crossing = %v, want [0.8]", got)
	}

	p.InvalidateOrg("org-1")
	rebuilt := makeRC("gpt-4o", "openai", nil)
	spendAt(p, budgets, rebuilt, 85, may)
	if c := crossingsOf(t, rebuilt); c != nil {
		t.Fatalf("the 80%% threshold fired again after a config change: %+v", c)
	}

	higher := makeRC("gpt-4o", "openai", nil)
	spendAt(p, budgets, higher, 11, may)
	if got := thresholdsOf(crossingsOf(t, higher)); !reflect.DeepEqual(got, []float64{0.95}) {
		t.Fatalf("crossing after a config change = %v, want [0.95]", got)
	}

	june := makeRC("gpt-4o", "openai", nil)
	spendAt(p, budgets, june, 99, may.AddDate(0, 1, 0))
	if got := thresholdsOf(crossingsOf(t, june)); !reflect.DeepEqual(got, []float64{0.8, 0.95}) {
		t.Fatalf("next period crossings = %v, want [0.8 0.95]", got)
	}
}

// A changed limit is a new budget: its thresholds can fire in the same period.
func TestOrgBudgetWarning_ChangedLimitRearmsThresholds(t *testing.T) {
	budgets := &tenant.BudgetsConfig{
		Enabled:       true,
		DefaultPeriod: "monthly",
		WarnThreshold: 0.8,
		OrgLimit:      100,
	}
	p := New(nil, testPricing(), false, testTenantStore("org-1", budgets))
	may := time.Date(2026, 5, 10, 12, 0, 0, 0, time.UTC)

	first := makeRC("gpt-4o", "openai", nil)
	spendAt(p, budgets, first, 85, may)
	if got := thresholdsOf(crossingsOf(t, first)); !reflect.DeepEqual(got, []float64{0.8}) {
		t.Fatalf("first crossing = %v, want [0.8]", got)
	}

	raised := *budgets
	raised.OrgLimit = 200
	p.InvalidateOrg("org-1")
	again := makeRC("gpt-4o", "openai", nil)
	spendAt(p, &raised, again, 170, may)
	got := crossingsOf(t, again)
	if len(got) != 1 || got[0].Threshold != 0.8 || got[0].Limit != 200 {
		t.Fatalf("crossing at the raised limit = %+v", got)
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
