package tenant

import (
	"encoding/json"
	"math"
	"reflect"
	"testing"
)

func TestNormalizedWarnThresholds(t *testing.T) {
	cases := []struct {
		name    string
		budgets *BudgetsConfig
		want    []float64
	}{
		{"nil config", nil, []float64{0.8}},
		{"nothing set", &BudgetsConfig{}, []float64{0.8}},
		{"legacy single", &BudgetsConfig{WarnThreshold: 0.85}, []float64{0.85}},
		{"list only", &BudgetsConfig{WarnThresholds: []float64{0.95, 0.8}}, []float64{0.8, 0.95}},
		{"legacy joins the list", &BudgetsConfig{WarnThreshold: 0.5, WarnThresholds: []float64{0.95, 0.8}}, []float64{0.5, 0.8, 0.95}},
		{"duplicates count once", &BudgetsConfig{WarnThreshold: 0.8, WarnThresholds: []float64{0.8, 0.8000000001, 0.95}}, []float64{0.8, 0.95}},
		{
			"out of range dropped",
			&BudgetsConfig{WarnThreshold: 1.5, WarnThresholds: []float64{0, 1, -0.2, 2, math.NaN(), math.Inf(1), 0.9}},
			[]float64{0.9},
		},
		{"only invalid values", &BudgetsConfig{WarnThreshold: -1, WarnThresholds: []float64{1, 0}}, []float64{0.8}},
		{
			"capped to the lowest five",
			&BudgetsConfig{WarnThresholds: []float64{0.9, 0.1, 0.7, 0.3, 0.5, 0.95, 0.2}},
			[]float64{0.1, 0.2, 0.3, 0.5, 0.7},
		},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			if got := tc.budgets.NormalizedWarnThresholds(); !reflect.DeepEqual(got, tc.want) {
				t.Fatalf("NormalizedWarnThresholds() = %v, want %v", got, tc.want)
			}
		})
	}
}

func TestBudgetsConfig_DecodesWarnThresholds(t *testing.T) {
	var cfg OrgConfig
	body := `{"budgets":{"enabled":true,"warn_threshold":0.8,"warn_thresholds":[0.8,0.95],"org_limit":100}}`
	if err := json.Unmarshal([]byte(body), &cfg); err != nil {
		t.Fatalf("decode: %v", err)
	}
	if got := cfg.Budgets.NormalizedWarnThresholds(); !reflect.DeepEqual(got, []float64{0.8, 0.95}) {
		t.Fatalf("decoded thresholds = %v", got)
	}

	var legacy OrgConfig
	if err := json.Unmarshal([]byte(`{"budgets":{"enabled":true,"warn_threshold":0.9}}`), &legacy); err != nil {
		t.Fatalf("decode legacy: %v", err)
	}
	if got := legacy.Budgets.NormalizedWarnThresholds(); !reflect.DeepEqual(got, []float64{0.9}) {
		t.Fatalf("legacy thresholds = %v", got)
	}
}
