package clickhouse25exporter

import (
	"context"
	"encoding/json"
	"math"
	"testing"

	"go.opentelemetry.io/collector/pdata/pcommon"
	"go.opentelemetry.io/collector/pdata/ptrace"
)

// mergedCostKind is fi.cost.kind as trace detail reads it: the string map,
// then the number map, then the bool map, then attributes_extra, each later
// one overriding the earlier ones.
func mergedCostKind(row map[string]any) any {
	var kind any
	strs, _ := row["attrs_string"].(map[string]string)
	if v, ok := strs["fi.cost.kind"]; ok {
		kind = v
	}
	nums, _ := row["attrs_number"].(map[string]float64)
	if v, ok := nums["fi.cost.kind"]; ok {
		kind = v
	}
	bools, _ := row["attrs_bool"].(map[string]uint8)
	if v, ok := bools["fi.cost.kind"]; ok {
		kind = v != 0
	}
	extra, _ := row["attributes_extra"].(map[string]any)
	if v, ok := extra["fi.cost.kind"]; ok {
		kind = v
	}
	return kind
}

// A qualified cache-usage span without a reported charge is unknown however
// the sender typed its own fi.cost.kind: no other map keeps a sender value
// that would override the derived label when the maps are merged.
func TestQualifiedCostKindOverridesNonStringSenderLabel(t *testing.T) {
	for name, put := range map[string]func(pcommon.Map){
		"bool":   func(m pcommon.Map) { m.PutBool("fi.cost.kind", true) },
		"number": func(m pcommon.Map) { m.PutDouble("fi.cost.kind", 1) },
		"array":  func(m pcommon.Map) { m.PutEmptySlice("fi.cost.kind").AppendEmpty().SetStr("estimated") },
	} {
		t.Run(name, func(t *testing.T) {
			td := copilotFixture(t)
			attrs := td.ResourceSpans().At(0).ScopeSpans().At(0).Spans().At(1).Attributes()
			attrs.PutInt("gen_ai.usage.cache_read_tokens", 40)
			put(attrs)
			rows, _, err := ConvertWithIdentities(context.Background(), td, &normalizationPricer{})
			if err != nil {
				t.Fatal(err)
			}
			if got := mergedCostKind(rows[1]); got != "unknown" {
				t.Fatalf("merged fi.cost.kind = %v, want unknown", got)
			}
		})
	}
}

// overflowPricer prices every span at +Inf, as a finite rate times many
// tokens can.
type overflowPricer struct{ calls int }

func (p *overflowPricer) TokenCost(context.Context, string, string, int32, int32, string) (float64, bool) {
	p.calls++
	return math.Inf(1), true
}
func (p *overflowPricer) OpenRouterTokenCost(ctx context.Context, org, model string, in, out int32, projectID string) (float64, bool) {
	return p.TokenCost(ctx, org, model, in, out, projectID)
}

// An overflowing estimate is no price: the span is kept with an unknown cost
// and its row can still be encoded.
func TestQualifiedOverflowingEstimateIsUnknown(t *testing.T) {
	td := copilotFixture(t)
	price := &overflowPricer{}
	rows, _, err := ConvertWithIdentities(context.Background(), td, price)
	if err != nil {
		t.Fatal(err)
	}
	if price.calls == 0 {
		t.Fatal("pricer not called")
	}
	row := rows[1]
	if row["cost"] != float64(0) || row["attrs_string"].(map[string]string)["fi.cost.kind"] != "unknown" {
		t.Fatalf("overflowing estimate kept: cost=%v attrs=%v", row["cost"], row["attrs_string"])
	}
	if _, err := json.Marshal(row); err != nil {
		t.Fatalf("row cannot be encoded: %v", err)
	}
}

// A negative reported charge is not a charge: the next usable alias wins, or
// token pricing. An explicit zero still suppresses pricing.
func TestQualifiedNegativeReportedCostFallsBack(t *testing.T) {
	baseline := &normalizationPricer{}
	if _, _, err := ConvertWithIdentities(context.Background(), copilotFixture(t), baseline); err != nil {
		t.Fatal(err)
	}
	for _, tc := range []struct {
		name  string
		attrs map[string]float64
		cost  float64
		kind  string
		calls int
	}{
		{"negative sender total", map[string]float64{"gen_ai.usage.total_cost": -1}, 0.5, "estimated", baseline.calls},
		{"negative total, valid fallback", map[string]float64{"gen_ai.cost.total": -1, "gen_ai.usage.total_cost": 0.25}, 0.25, "provider_reported", baseline.calls - 1},
		{"negative component", map[string]float64{"gen_ai.usage.input_cost": -1}, 0.5, "estimated", baseline.calls},
		{"negative component, valid side", map[string]float64{"gen_ai.cost.input": -1, "gen_ai.cost.output": 0.25}, 0.25, "provider_reported", baseline.calls - 1},
		{"explicit zero", map[string]float64{"gen_ai.usage.total_cost": 0}, 0, "provider_reported", baseline.calls - 1},
	} {
		t.Run(tc.name, func(t *testing.T) {
			td := copilotFixture(t)
			attrs := td.ResourceSpans().At(0).ScopeSpans().At(0).Spans().At(1).Attributes()
			for k, v := range tc.attrs {
				attrs.PutDouble(k, v)
			}
			price := &normalizationPricer{}
			rows, _, err := ConvertWithIdentities(context.Background(), td, price)
			if err != nil {
				t.Fatal(err)
			}
			kind := rows[1]["attrs_string"].(map[string]string)["fi.cost.kind"]
			if rows[1]["cost"] != tc.cost || kind != tc.kind || price.calls != tc.calls {
				t.Fatalf("cost=%v kind=%q calls=%d, want %v %q %d", rows[1]["cost"], kind, price.calls, tc.cost, tc.kind, tc.calls)
			}
		})
	}
}

// A two-count pricer cannot price cache/reasoning units without separate rates.
// Keep observed tokens while exposing missing monetary coverage, not a guessed USD charge.
func TestQualifiedDetailedUsageCostCoverage(t *testing.T) {
	for _, key := range []string{"gen_ai.usage.cache_read_tokens", "gen_ai.usage.cache_write_tokens", "gen_ai.usage.output_tokens.reasoning"} {
		t.Run(key, func(t *testing.T) {
			td := copilotFixture(t)
			td.ResourceSpans().At(0).ScopeSpans().At(0).Spans().At(1).Attributes().PutInt(key, 40)
			price := &normalizationPricer{}
			rows, _, err := ConvertWithIdentities(context.Background(), td, price)
			if err != nil {
				t.Fatal(err)
			}
			row := rows[1]
			if row["prompt_tokens"] != int32(14095) || row["cost"] != float64(0) || row["attrs_string"].(map[string]string)["fi.cost.kind"] != "unknown" {
				t.Fatalf("two-count estimate leaked into qualified detail: %v", row)
			}
			if price.calls != 3 {
				t.Fatalf("detail span must not call two-count pricer: %d", price.calls)
			}
		})
	}
}

// A cached-token count sent as a string is still a cached-token count: it must
// not be priced as uncached input. An incoming fi.cost.kind of "estimated" is
// not evidence that this conversion priced the span: the row stays unknown.
func TestQualifiedDetailedUsageStringCountCostCoverage(t *testing.T) {
	for _, key := range []string{"gen_ai.usage.cache_read_tokens", "gen_ai.usage.cache_write_tokens", "gen_ai.usage.output_tokens.reasoning"} {
		for _, incomingKind := range []string{"", "estimated"} {
			t.Run(key+"/"+incomingKind, func(t *testing.T) {
				td := copilotFixture(t)
				attrs := td.ResourceSpans().At(0).ScopeSpans().At(0).Spans().At(1).Attributes()
				attrs.PutStr(key, "40")
				if incomingKind != "" {
					attrs.PutStr("fi.cost.kind", incomingKind)
				}
				price := &normalizationPricer{}
				rows, _, err := ConvertWithIdentities(context.Background(), td, price)
				if err != nil {
					t.Fatal(err)
				}
				row := rows[1]
				if row["cost"] != float64(0) || row["attrs_string"].(map[string]string)["fi.cost.kind"] != "unknown" {
					t.Fatalf("string cache count priced as uncached: %v", row)
				}
				if price.calls != 3 {
					t.Fatalf("detail span must not call two-count pricer: %d", price.calls)
				}
			})
		}
	}
}

type missPricer struct{ calls int }

func (p *missPricer) TokenCost(context.Context, string, string, int32, int32, string) (float64, bool) {
	p.calls++
	return 0, false
}
func (p *missPricer) OpenRouterTokenCost(ctx context.Context, org, model string, in, out int32, projectID string) (float64, bool) {
	return p.TokenCost(ctx, org, model, in, out, projectID)
}

func makeOrdinaryChatSpan(explicitZero bool) ptrace.Traces {
	td := ptrace.NewTraces()
	rs := td.ResourceSpans().AppendEmpty()
	rs.Resource().Attributes().PutStr("service.name", "unit-test")
	rs.Resource().Attributes().PutStr("fi.project_id", "11111111-1111-1111-1111-111111111111")
	rs.Resource().Attributes().PutStr("fi.org_id", "22222222-2222-2222-2222-222222222222")
	span := rs.ScopeSpans().AppendEmpty().Spans().AppendEmpty()
	span.SetTraceID([16]byte{1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12, 13, 14, 15, 16})
	span.SetSpanID([8]byte{1, 2, 3, 4, 5, 6, 7, 8})
	span.SetName("chat synthetic-unpriced")
	attrs := span.Attributes()
	attrs.PutStr("gen_ai.operation.name", "chat")
	attrs.PutStr("gen_ai.request.model", "synthetic-unpriced-model")
	attrs.PutInt("gen_ai.usage.input_tokens", 100)
	attrs.PutInt("gen_ai.usage.output_tokens", 20)
	if explicitZero {
		attrs.PutDouble("gen_ai.usage.total_cost", 0)
	}
	return td
}

// An ordinary additive LLM span without a reported charge or matching rate
// retains its token counts and marks fi.cost.kind="unknown" so trace detail
// returns null rather than a measured zero. An explicit reported zero charge
// stays "provider_reported" with cost=0.
func TestOrdinaryAdditiveLLMSpanMarksUnpricedAsUnknown(t *testing.T) {
	miss := &missPricer{}
	unpricedRows, _, err := ConvertWithIdentities(context.Background(), makeOrdinaryChatSpan(false), miss)
	if err != nil {
		t.Fatal(err)
	}
	if len(unpricedRows) != 1 {
		t.Fatalf("got %d rows, want 1", len(unpricedRows))
	}
	unpriced := unpricedRows[0]
	if unpriced["total_tokens"] != int32(120) {
		t.Fatalf("unpriced total_tokens = %v, want 120", unpriced["total_tokens"])
	}
	if unpriced["cost"] != float64(0) || mergedCostKind(unpriced) != "unknown" {
		t.Fatalf("unpriced span cost=%v kind=%v, want cost=0 kind=unknown", unpriced["cost"], mergedCostKind(unpriced))
	}

	zeroMiss := &missPricer{}
	zeroRows, _, err := ConvertWithIdentities(context.Background(), makeOrdinaryChatSpan(true), zeroMiss)
	if err != nil {
		t.Fatal(err)
	}
	zero := zeroRows[0]
	if zero["total_tokens"] != int32(120) {
		t.Fatalf("explicit-zero total_tokens = %v, want 120", zero["total_tokens"])
	}
	if zero["cost"] != float64(0) || mergedCostKind(zero) != "provider_reported" {
		t.Fatalf("explicit-zero span cost=%v kind=%v, want cost=0 kind=provider_reported", zero["cost"], mergedCostKind(zero))
	}

	est := &normalizationPricer{}
	estRows, _, err := ConvertWithIdentities(context.Background(), makeOrdinaryChatSpan(false), est)
	if err != nil {
		t.Fatal(err)
	}
	estimated := estRows[0]
	if estimated["cost"] != float64(0.5) || mergedCostKind(estimated) != "estimated" {
		t.Fatalf("estimated span cost=%v kind=%v, want cost=0.5 kind=estimated", estimated["cost"], mergedCostKind(estimated))
	}
}
