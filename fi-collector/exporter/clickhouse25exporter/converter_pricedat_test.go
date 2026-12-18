package clickhouse25exporter

import (
	"context"
	"testing"
	"time"

	"go.opentelemetry.io/collector/pdata/pcommon"

	"github.com/future-agi/future-agi/fi-collector/pkg/pricing"
)

// timePricer records the instant the converter put in the context of each
// pricing call.
type timePricer struct {
	at    []time.Time
	isSet []bool
}

func (p *timePricer) record(ctx context.Context) {
	at, ok := pricing.PricedAtFrom(ctx)
	p.at = append(p.at, at)
	p.isSet = append(p.isSet, ok)
}

func (p *timePricer) TokenCost(ctx context.Context, _, _ string, _, _ int32, _ string) (float64, bool) {
	p.record(ctx)
	return 1, true
}

func (p *timePricer) OpenRouterTokenCost(ctx context.Context, _, _ string, _, _ int32, _ string) (float64, bool) {
	p.record(ctx)
	return 1, true
}

func TestConverterPricesAtTheSpanStartOrEnd(t *testing.T) {
	start := time.Date(2026, 12, 31, 23, 59, 59, 0, time.UTC)
	end := time.Date(2027, 1, 1, 0, 0, 3, 0, time.UTC)
	cases := []struct {
		name       string
		start, end pcommon.Timestamp
		want       time.Time // the zero time means none is set
	}{
		{"the start is set", pcommon.NewTimestampFromTime(start), pcommon.NewTimestampFromTime(end), start},
		{"the start is set and the end is not", pcommon.NewTimestampFromTime(start), 0, start},
		{"the start is zero and the end is set", 0, pcommon.NewTimestampFromTime(end), end},
		// A zero timestamp reads as 1970 through AsTime: it must mean the clock,
		// not a span from before the first row.
		{"both are zero", 0, 0, time.Time{}},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			td := buildOTLPSpan()
			span := td.ResourceSpans().At(0).ScopeSpans().At(0).Spans().At(0)
			span.SetStartTimestamp(tc.start)
			span.SetEndTimestamp(tc.end)
			pr := &timePricer{}
			if _, _, err := ConvertWithIdentities(context.Background(), td, pr); err != nil {
				t.Fatal(err)
			}
			if len(pr.at) != 1 {
				t.Fatalf("the pricer was called %d times, want 1", len(pr.at))
			}
			if tc.want.IsZero() {
				if pr.isSet[0] {
					t.Fatalf("a priced-at time %v was set, want none so the clock is used", pr.at[0])
				}
				return
			}
			if !pr.isSet[0] || !pr.at[0].Equal(tc.want) {
				t.Fatalf("priced at %v (set %v), want %v", pr.at[0], pr.isSet[0], tc.want)
			}
		})
	}
}
