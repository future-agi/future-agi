package budget

import (
	"context"
	"strings"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/models"
)

func TestFreeCatalogueBudgetRate(t *testing.T) {
	for _, tc := range []struct {
		name    string
		pricing *PricingLookup
		want    float64
	}{
		{"no-table", nil, 0},
		{"no-rate", NewPricingLookup(nil), 0},
		{"explicit-rate", NewPricingLookup(map[string]config.CustomPricing{"ollama/llama3": {InputPerMTok: 2}}), 0.002},
	} {
		t.Run(tc.name, func(t *testing.T) {
			log := captureSlog(t)
			tracker := testTracker()
			p := New(tracker, tc.pricing, true, nil)
			rc := rcWithUsage("ollama/llama3", 1000, 500)
			rc.Metadata["cost_source"] = "catalogue"
			p.ProcessResponse(context.Background(), rc)
			if got, _ := tracker.GetSpend("org", ""); got != tc.want {
				t.Errorf("org spend = %v, want %v", got, tc.want)
			}
			if remaining := tracker.CheckBudget("", "", "", rc.Model, nil).Remaining; remaining != 10000-tc.want {
				t.Errorf("remaining = %v, want %v", remaining, 10000-tc.want)
			}
			if strings.Contains(log.String(), "budget: no pricing") {
				t.Errorf("known free model produced a missing-price warning: %s", log)
			}
		})
	}
}

// A free model is known free on every route that answers with token usage.
func TestFreeCatalogueModelIsNotWarnedAboutOnAnyChatRoute(t *testing.T) {
	for _, endpoint := range []string{"chat", "completion", "responses", "messages", "anthropic_messages", "genai_generate", "genai_stream"} {
		p := New(testTracker(), NewPricingLookup(nil), true, nil)
		rc := rcWithUsage("ollama/llama3", 1000, 500)
		rc.EndpointType, rc.Metadata["cost_source"] = endpoint, "catalogue"
		p.ProcessResponse(context.Background(), rc)
		if p.UnpricedAlertCount() != 0 || rc.Metadata["budget_unpriced_warning"] != "" {
			t.Errorf("%s: a free model is reported as unpriced: %v", endpoint, rc.Metadata)
		}
	}
}

// A routed embedding whose label moves from unpriced to catalogue is counted
// the same: no cost is written on either label. Budgets return before reading
// the label for a request with no chat response, so this pins the outcome
// rather than proving it.
func TestEmbeddingLabelLeavesBudgetUnchanged(t *testing.T) {
	log := captureSlog(t)
	type outcome struct{ spend, remaining float64 }
	got := map[string]outcome{}
	for _, source := range []string{"unpriced", "catalogue"} {
		tracker := testTracker()
		p := New(tracker, testPricing(), true, nil)
		rc := makeRC("team-embed-alias", "volcengine", map[string]string{"cost_source": source})
		rc.EndpointType = "embedding"
		rc.EmbeddingRequest = &models.EmbeddingRequest{Model: "doubao-embedding"}
		rc.EmbeddingResponse = &models.EmbeddingResponse{Usage: &models.EmbeddingUsage{PromptTokens: 1000, TotalTokens: 1000}}
		p.ProcessResponse(context.Background(), rc)
		spend, _ := tracker.GetSpend("org", "")
		got[source] = outcome{spend, tracker.CheckBudget("", "", "", rc.Model, nil).Remaining}
	}
	if got["unpriced"] != got["catalogue"] || got["catalogue"].spend != 0 {
		t.Fatalf("spend/remaining by label = %+v; want equal and no spend", got)
	}
	if strings.Contains(log.String(), "budget: no pricing") {
		t.Errorf("an embedding label produced a budget warning: %s", log)
	}
}
