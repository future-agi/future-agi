package batch

import (
	"encoding/json"
	"testing"
)

func TestABatchTotalHasNoRemainder(t *testing.T) {
	for _, tc := range []struct {
		want  string
		costs []float64
	}{
		{"0.01408", []float64{0.010648, 0.002744, 0.000688}},
		{"0.3", []float64{0.1, 0.2}},
		{"0.0012345", []float64{0.001, 0.0002345}},
		{"0.000001002", []float64{0.000001, 0.000000002}},
		{"123456.000001", []float64{123456, 0.000001}},
		{"0", []float64{0, 0}},
	} {
		s := Summary{CostKnown: true}
		for _, cost := range tc.costs {
			s.TotalCost += cost
		}
		data, err := json.Marshal(s)
		if err != nil {
			t.Fatal(err)
		}
		var got struct {
			TotalCost json.Number `json:"total_cost"`
		}
		if err := json.Unmarshal(data, &got); err != nil || got.TotalCost.String() != tc.want {
			t.Errorf("%v add up to %s, want %s (%v)", tc.costs, got.TotalCost, tc.want, err)
		}
	}
}
