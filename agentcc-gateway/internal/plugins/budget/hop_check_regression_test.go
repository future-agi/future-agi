package budget

import (
	"context"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

// gateway-v2 review: a hop's per-model budget check refuses only a level that
// blocks. A throttle level past its per-model limit already throttled the
// request in the pipeline; refusing a same-model failover hop there would
// turn a throttled request into the previous attempt's error.
func TestOME1057CheckHopPerModelLevelActions(t *testing.T) {
	for _, tc := range []struct {
		action  string
		refused bool
	}{
		{tenant.BudgetActionBlock, true},
		{tenant.BudgetActionThrottle, false},
	} {
		t.Run(tc.action, func(t *testing.T) {
			store := testTenantStore("org-1", &tenant.BudgetsConfig{
				Enabled: true, DefaultPeriod: "monthly", WarnThreshold: 0.8,
				Teams: map[string]*tenant.BudgetLevelConfig{"engineering": {
					Limit: 1000.0, Action: tc.action, ThrottleRPM: 100,
					PerModel: map[string]float64{"gpt-4o": 50.0},
				}},
			})
			p := New(nil, testPricing(), false, store)
			spend := makeRC("gpt-4o", "openai", map[string]string{"key_org_id": "org-1", "key_team": "engineering", "cost": "50.00"})
			spend.Response = &models.ChatCompletionResponse{}
			p.ProcessResponse(context.Background(), spend)

			rc := makeRC("gpt-4o-mini", "openai", map[string]string{"key_org_id": "org-1", "key_team": "engineering"})
			err := p.CheckHop(context.Background(), rc, "openai", "gpt-4o")
			if (err != nil) != tc.refused {
				t.Errorf("hop to gpt-4o past its %s per-model limit: refusal %v, want refused=%v", tc.action, err, tc.refused)
			}
		})
	}
}
