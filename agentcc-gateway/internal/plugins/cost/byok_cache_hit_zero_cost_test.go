package cost

import (
	"context"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/models"
)

// OME-1525: BYOK exact-cache hits made no upstream call and must record $0 cost
// and cost_source=cache_hit rather than billing cached tokens from the catalogue
// or upstream usage.cost.
func TestOME1525_BYOKExactCacheHitRecordsZeroCost(t *testing.T) {
	t.Parallel()
	p := billingPlugin(nil)

	for _, status := range []string{"hit_exact", "hit_conditional"} {
		t.Run(status, func(t *testing.T) {
			t.Parallel()
			rc := models.AcquireRequestContext()
			defer rc.Release()
			rc.Model = "openai/gpt-4o"
			rc.Provider = "openrouter"
			rc.Flags.CacheHit = true
			rc.Flags.ShortCircuited = true
			rc.Metadata["billing_mode"] = models.BillingModeBYOK
			rc.Metadata["cache_status"] = status
			rc.Response = &models.ChatCompletionResponse{
				Usage: &models.Usage{
					PromptTokens:     1200,
					CompletionTokens: 300,
					TotalTokens:      1500,
					Cost:             usd(0.0022),
				},
			}

			p.ProcessResponse(context.Background(), rc)

			if got := rc.Metadata["cost"]; got != "0.000000" {
				t.Fatalf("BYOK %s cost = %q, want 0.000000", status, got)
			}
			if got := rc.Metadata["cost_source"]; got != string(models.CostSourceCacheHit) {
				t.Fatalf("BYOK %s cost_source = %q, want cache_hit", status, got)
			}
			if rc.Billing.UpstreamMicros != 0 || rc.Billing.BilledMicros != 0 {
				t.Fatalf("BYOK %s billing = %+v, want 0 micros", status, rc.Billing)
			}
		})
	}
}
