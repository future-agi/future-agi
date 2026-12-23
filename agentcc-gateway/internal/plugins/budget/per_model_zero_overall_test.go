package budget

import (
	"context"
	"strings"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

func TestPerModelBudgetEnforcedWhenOverallLimitIsZero(t *testing.T) {
	cases := []struct {
		name     string
		budgets  *tenant.BudgetsConfig
		metadata map[string]string
	}{
		{
			name: "key",
			budgets: &tenant.BudgetsConfig{
				Enabled:       true,
				DefaultPeriod: "monthly",
				Keys: map[string]*tenant.BudgetLevelConfig{
					"key-1": {
						Limit:    0,
						Action:   tenant.BudgetActionBlock,
						PerModel: map[string]float64{"gpt-4o": 0.00001},
					},
				},
			},
			metadata: map[string]string{"key_org_id": "org-1", "key_name": "key-1"},
		},
		{
			name: "team",
			budgets: &tenant.BudgetsConfig{
				Enabled:       true,
				DefaultPeriod: "monthly",
				Teams: map[string]*tenant.BudgetLevelConfig{
					"eng": {
						Limit:    0,
						Action:   tenant.BudgetActionBlock,
						PerModel: map[string]float64{"gpt-4o": 0.00001},
					},
				},
			},
			metadata: map[string]string{"key_org_id": "org-1", "key_team": "eng"},
		},
		{
			name: "user",
			budgets: &tenant.BudgetsConfig{
				Enabled:       true,
				DefaultPeriod: "monthly",
				Users: map[string]*tenant.BudgetLevelConfig{
					"alice": {
						Limit:    0,
						Action:   tenant.BudgetActionBlock,
						PerModel: map[string]float64{"gpt-4o": 0.00001},
					},
				},
			},
			metadata: map[string]string{"key_org_id": "org-1", "key_user": "alice"},
		},
		{
			name: "tag",
			budgets: &tenant.BudgetsConfig{
				Enabled:       true,
				DefaultPeriod: "monthly",
				Tags: map[string]*tenant.BudgetLevelConfig{
					"env:prod": {
						Limit:    0,
						Action:   tenant.BudgetActionBlock,
						PerModel: map[string]float64{"gpt-4o": 0.00001},
					},
				},
			},
			metadata: map[string]string{"key_org_id": "org-1", "key_tags": "env:prod"},
		},
	}

	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			store := testTenantStore("org-1", tc.budgets)
			p := New(nil, testPricing(), false, store)

			// First call is allowed before spend exceeds the per-model limit.
			first := makeRC("gpt-4o", "openai", copyMeta(tc.metadata))
			if err := p.ProcessRequest(context.Background(), first); err != nil {
				t.Fatalf("first request unexpectedly refused: %v", err)
			}
			first.Metadata["cost"] = "0.00005"
			first.Response = &models.ChatCompletionResponse{}
			p.ProcessResponse(context.Background(), first)
			first.RunFinalizers()

			// Second call to the limited model must be refused with per-model budget exceeded.
			second := makeRC("gpt-4o", "openai", copyMeta(tc.metadata))
			err := p.ProcessRequest(context.Background(), second)
			if err == nil {
				t.Fatalf("second request to gpt-4o should be refused when per-model limit is exceeded")
			}
			if err.StatusCode != 429 || !strings.Contains(err.Message, "per-model budget exceeded") {
				t.Fatalf("got status=%d msg=%q, want 429 per-model budget exceeded", err.StatusCode, err.Message)
			}

			// A different model without a per-model limit must still be allowed when overall limit is 0.
			other := makeRC("gpt-4o-mini", "openai", copyMeta(tc.metadata))
			if err := p.ProcessRequest(context.Background(), other); err != nil {
				t.Fatalf("unlimited model gpt-4o-mini unexpectedly refused when overall limit is 0: %v", err)
			}
			other.RunFinalizers()

			// CheckHop to the exhausted model must also refuse when overall limit is 0.
			hopRC := makeRC("gpt-4o-mini", "openai", copyMeta(tc.metadata))
			hopErr := p.CheckHop(context.Background(), hopRC, "openai", "gpt-4o")
			if hopErr == nil {
				t.Fatalf("CheckHop to exhausted gpt-4o should be refused when overall limit is 0")
			}
			if hopErr.StatusCode != 429 || !strings.Contains(hopErr.Message, "per-model budget exceeded") {
				t.Fatalf("CheckHop got status=%d msg=%q, want 429 per-model budget exceeded", hopErr.StatusCode, hopErr.Message)
			}
		})
	}
}

func copyMeta(src map[string]string) map[string]string {
	dst := make(map[string]string, len(src))
	for k, v := range src {
		dst[k] = v
	}
	return dst
}
