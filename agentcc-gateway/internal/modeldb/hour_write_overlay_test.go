package modeldb

import (
	"context"
	"fmt"
	"strings"
	"testing"
	"time"
)

// The hosted gateway lays the list of our main branch over the bundled one. A row
// there that states no price for a one-hour cache write keeps the bundled one,
// as long as its other prices are the same.
func TestSync_ARowWithoutAHourWriteKeepsTheBundledOne(t *testing.T) {
	const model, writes = "claude-opus-5-5", 50_000
	want := func(hour float64) float64 { return 1000*4e-6 + writes*hour + 1000*2e-5 }
	for _, tc := range []struct {
		name, prices string
		want         float64
	}{
		{"states none", `"input_cost_per_token":4e-6,"output_cost_per_token":2e-5,"cache_creation_input_token_cost":5e-6`, want(8e-6)},
		{"states its own", `"input_cost_per_token":4e-6,"output_cost_per_token":2e-5,"cache_creation_input_token_cost":5e-6,"cache_creation_input_token_cost_above_1hr":7e-6`, want(7e-6)},
		{"another write price", `"input_cost_per_token":4e-6,"output_cost_per_token":2e-5,"cache_creation_input_token_cost":6e-6`, want(6e-6)},
		{"another output price", `"input_cost_per_token":4e-6,"output_cost_per_token":3e-5,"cache_creation_input_token_cost":5e-6`, want(5e-6) + 1000*1e-5},
		{"another input price", `"input_cost_per_token":3e-6,"output_cost_per_token":2e-5,"cache_creation_input_token_cost":5e-6`, want(5e-6) - 1000*1e-6},
	} {
		t.Run(tc.name, func(t *testing.T) {
			rows := ""
			for _, id := range []string{"claude-opus-5-5", "anthropic/claude-opus-5-5", "claude-opus-5.5", "anthropic/claude-opus-5.5"} {
				rows += fmt.Sprintf(`,"%s":{"litellm_provider":"anthropic","mode":"chat",%s}`, id, tc.prices)
			}
			f := newFakeCatalogue(t, strings.TrimSuffix(catalogueJSON(60, 1e-6), "}")+rows+"}")
			s, ptr, c := newTestSyncer(f.URL, 100)
			s.syncOnce(context.Background(), time.Second)
			if c.Info().Source != SourceFetched {
				t.Fatalf("the list was not taken: %+v", c.Info())
			}
			for _, asked := range []string{model, "claude-opus-5.5"} {
				got, ok := ptr.Load().CalculateProviderCost(asked, "anthropic", "", 1000+writes, 1000, CostOptions{WriteTokens: writes, HourWriteTokens: writes})
				if !ok || !closeTo(got, tc.want) {
					t.Errorf("%s: %v (%v), want %v", asked, got, ok, tc.want)
				}
			}
		})
	}
	if hour := BundledModels["anthropic/"+model].Pricing.hourWriteRate; hour == nil || *hour != 8e-6 {
		t.Errorf("the bundled row was changed: %v", hour)
	}
}
