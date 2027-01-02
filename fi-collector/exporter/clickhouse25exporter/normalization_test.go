package clickhouse25exporter

import (
	"context"
	"encoding/json"
	"math"
	"os"
	"reflect"
	"strings"
	"testing"

	"github.com/future-agi/future-agi/fi-collector/pkg/normalization"

	"go.opentelemetry.io/collector/pdata/pcommon"
	"go.opentelemetry.io/collector/pdata/ptrace"
	"go.opentelemetry.io/collector/pdata/ptrace/ptraceotlp"
)

type normalizationPricer struct{ calls int }

func (p *normalizationPricer) TokenCost(context.Context, string, string, int32, int32, string) (float64, bool) {
	p.calls++
	return 0.5, true
}
func (p *normalizationPricer) OpenRouterTokenCost(ctx context.Context, org, model string, in, out int32, projectID string) (float64, bool) {
	return p.TokenCost(ctx, org, model, in, out, projectID)
}

func copilotFixture(t *testing.T) ptrace.Traces {
	t.Helper()
	raw, err := os.ReadFile("testdata/copilot_1_0_98_otlp.json")
	if err != nil {
		t.Fatal(err)
	}
	req := ptraceotlp.NewExportRequest()
	if err = req.UnmarshalJSON(raw); err != nil {
		t.Fatal(err)
	}
	return req.Traces()
}

func TestCopilotAccountingAndSessions(t *testing.T) {
	td := copilotFixture(t)
	price := &normalizationPricer{}
	rows, ids, err := ConvertWithIdentities(context.Background(), td, price)
	if err != nil {
		t.Fatal(err)
	}
	var input, output int32
	var cost float64
	calls := 0
	session := rows[0]["trace_session_id"]
	if session == nil {
		t.Fatal("conversation session not mapped")
	}
	for _, row := range rows {
		input += row["prompt_tokens"].(int32)
		output += row["completion_tokens"].(int32)
		cost += row["cost"].(float64)
		if row["trace_session_id"] != session {
			t.Fatal("split session")
		}
		if row["observation_type"] == "llm" {
			calls++
		}
	}
	if input != 42925 || output != 146 || calls != 3 {
		t.Fatalf("totals=%d/%d calls=%d", input, output, calls)
	}
	if rows[0]["observation_type"] != "agent" || rows[4]["observation_type"] != "chain" {
		t.Fatal("operations not normalized")
	}
	if rows[0]["cost"] != float64(0) {
		t.Fatal("summary repriced")
	}
	raw := rows[0]["attrs_number"].(map[string]float64)
	if raw["fi.source.summary.gen_ai.usage.input_tokens"] != 42925 || raw["github.copilot.cost"] != 3 {
		t.Fatal("raw counters/multiplier lost")
	}
	// A hook has no tokens but the deliberately aggressive test pricer returns a
	// price; only the summary must categorically skip it (no fake cost attr).
	if price.calls != 4 || cost != 2 {
		t.Fatalf("pricing calls=%d cost=%v", price.calls, cost)
	}
	if len(ids.Sessions()) == 0 {
		t.Fatal("missing curated session")
	}
}

func TestCopilotSplitBatchAndEqualCalls(t *testing.T) {
	td := copilotFixture(t)
	ss := td.ResourceSpans().At(0).ScopeSpans().At(0)
	// The summary arrives alone; this must NOT depend on same-batch children.
	ss.Spans().RemoveIf(func(sp ptrace.Span) bool { return sp.ParentSpanID() != pcommon.SpanID{} })
	rows, _, err := ConvertWithIdentities(context.Background(), td, &normalizationPricer{})
	if err != nil {
		t.Fatal(err)
	}
	if len(rows) != 1 || rows[0]["prompt_tokens"] != int32(0) || rows[0]["cost"] != float64(0) {
		t.Fatal(rows)
	}
	td = copilotFixture(t)
	ss = td.ResourceSpans().At(0).ScopeSpans().At(0)
	ss.Spans().At(1).CopyTo(ss.Spans().AppendEmpty())
	ss.Spans().At(5).SetSpanID(pcommon.SpanID{9})
	rows, err = Convert(td)
	if err != nil {
		t.Fatal(err)
	}
	total := int32(0)
	for _, r := range rows {
		total += r["prompt_tokens"].(int32)
	}
	if total != 42925+14095 {
		t.Fatalf("equal-value independent call lost: %d", total)
	}
}

func TestReportedChargeOverridesIncomingEstimatedKind(t *testing.T) {
	td := copilotFixture(t)
	spans := td.ResourceSpans().At(0).ScopeSpans().At(0).Spans()
	id := spans.At(1).SpanID()
	spans.RemoveIf(func(sp ptrace.Span) bool { return sp.SpanID() != id })
	attrs := spans.At(0).Attributes()
	attrs.PutDouble("gen_ai.cost.total", 0.25)
	attrs.PutStr("fi.cost.kind", "estimated")
	price := &normalizationPricer{}
	rows, _, err := ConvertWithIdentities(context.Background(), td, price)
	if err != nil || len(rows) != 1 {
		t.Fatalf("convert: rows=%d err=%v", len(rows), err)
	}
	kind := rows[0]["attrs_string"].(map[string]string)["fi.cost.kind"]
	if price.calls != 0 || rows[0]["cost"] != 0.25 || kind != "provider_reported" {
		t.Fatalf("pricer calls=%d cost=%v kind=%q", price.calls, rows[0]["cost"], kind)
	}
}

func TestNativeDetailedUsagePreservesLegacyPricing(t *testing.T) {
	usageKeys := []string{
		"gen_ai.usage.cache_read_tokens", "gen_ai.usage.cache_write_tokens",
		"gen_ai.usage.cache_read.input_tokens", "gen_ai.usage.cache_write.input_tokens",
		"gen_ai.usage.output_tokens.reasoning", "gen_ai.usage.reasoning.output_tokens",
	}
	costKeys := []string{"", "gen_ai.cost.total", "llm.cost.total", "gen_ai.usage.total_cost", "gen_ai.usage.input_cost", "gen_ai.usage.output_cost"}
	for _, usageKey := range usageKeys {
		for _, costKey := range costKeys {
			t.Run(usageKey+"/"+costKey, func(t *testing.T) {
				td := copilotFixture(t)
				sp := td.ResourceSpans().At(0).ScopeSpans().At(0).Spans().At(1)
				sp.Attributes().PutInt(usageKey, 40)
				if costKey != "" {
					sp.Attributes().PutDouble(costKey, 0.25)
				}
				p := &normalizationPricer{}
				rows, _, err := ConvertWithIdentities(context.Background(), td, p)
				if err != nil || len(rows) != 5 {
					t.Fatalf("native export lost: rows=%d err=%v", len(rows), err)
				}
				wantCost, wantCalls, wantKind := 0.0, 3, "unknown"
				if costKey != "" {
					wantCost, wantCalls, wantKind = 0.25, 3, "provider_reported"
				}
				if rows[1]["cost"] != wantCost || p.calls != wantCalls || rows[1]["attrs_string"].(map[string]string)["fi.cost.kind"] != wantKind {
					t.Fatalf("legacy price changed: cost=%v calls=%d attrs=%v", rows[1]["cost"], p.calls, rows[1]["attrs_string"])
				}
				if costKey == "" {
					if _, ok := sp.Attributes().Get("gen_ai.cost.total"); ok {
						t.Fatal("injected fake reported cost")
					}
				}
				// Opting in to the new immutable contract still fails closed, even
				// with a complete reported price and a qualified native scope.
				sp.Attributes().PutStr("fi.usage.plan.id", "opaque")
				rows, _, err = ConvertWithIdentities(context.Background(), td, p)
				if err == nil || err.Error() != normalization.AdmissionError() || rows != nil || p.calls != wantCalls {
					t.Fatalf("immutable contract escaped hold: rows=%v err=%v calls=%d", rows, err, p.calls)
				}
			})
		}
	}
}

func TestEventsAndLinksReachStoredRow(t *testing.T) {
	td := copilotFixture(t)
	sp := td.ResourceSpans().At(0).ScopeSpans().At(0).Spans().At(0)
	ev := sp.Events().AppendEmpty()
	ev.SetName("error\x01")
	ev.Attributes().PutStr("exception.type", "Timeout")
	ev.Attributes().PutStr("exception.message", "secret-canary")
	link := sp.Links().AppendEmpty()
	link.SetTraceID(pcommon.TraceID{1})
	link.SetSpanID(pcommon.SpanID{2})
	link.Attributes().PutStr("fi.agent.caused_by.work_id", "opaque")
	rows, err := Convert(td)
	if err != nil {
		t.Fatal(err)
	}
	var events []map[string]any
	if err = json.Unmarshal([]byte(rows[0]["span_events"].(string)), &events); err != nil {
		t.Fatal(err)
	}
	if events[0]["attributes"].(map[string]any)["exception.type"] != "Timeout" {
		t.Fatal(events)
	}
	if _, ok := events[0]["attributes"].(map[string]any)["exception.message"]; ok {
		t.Fatal("unapproved text")
	}
	if _, ok := rows[0]["attributes_extra"].(map[string]any)["fi.otel.links"]; !ok {
		t.Fatal("links not stored")
	}
}

func TestUnqualifiedSpanEventsPreserveExceptionAndCustomAttributes(t *testing.T) {
	td := ptrace.NewTraces()
	rs := td.ResourceSpans().AppendEmpty()
	rs.Resource().Attributes().PutStr("fi.project_id", "11111111-1111-4111-8111-111111111111")
	rs.Resource().Attributes().PutStr("fi.org_id", "22222222-2222-4222-8222-222222222222")
	sp := rs.ScopeSpans().AppendEmpty().Spans().AppendEmpty()
	sp.SetTraceID(pcommon.TraceID{1})
	sp.SetSpanID(pcommon.SpanID{2})
	sp.SetName("lookup_inventory")

	stacktrace := "Traceback (most recent call last):\n  File \"agent_run.py\", line 413, in lookup_inventory\nRuntimeError: Inventory DB connection refused\n"
	exc := sp.Events().AppendEmpty()
	exc.SetName("exception")
	exc.Attributes().PutStr("exception.type", "RuntimeError")
	exc.Attributes().PutStr("exception.message", "Inventory DB connection refused")
	exc.Attributes().PutStr("exception.stacktrace", stacktrace)
	exc.Attributes().PutStr("exception.escaped", "False")

	custom := sp.Events().AppendEmpty()
	custom.SetName("inventory_query_started")
	custom.Attributes().PutStr("sku", "SKU-1042")
	custom.Attributes().PutInt("units", 42)
	custom.Attributes().PutBool("in_stock", true)
	custom.Attributes().PutDouble("score", math.NaN())
	custom.Attributes().PutStr("fi.skill.files_read.path", "private-file-path")
	skill := custom.Attributes().PutEmptyMap("fi.skill")
	skill.PutEmptyMap("files_read").PutStr("path", "private-nested-path")
	skill.PutStr("note", "kept-sibling")

	rows, err := Convert(td)
	if err != nil {
		t.Fatal(err)
	}
	var events []map[string]any
	if err = json.Unmarshal([]byte(rows[0]["span_events"].(string)), &events); err != nil {
		t.Fatal(err)
	}
	if len(events) != 2 {
		t.Fatalf("events len = %d, want 2", len(events))
	}
	wantExc := map[string]any{
		"exception.type":       "RuntimeError",
		"exception.message":    "Inventory DB connection refused",
		"exception.stacktrace": stacktrace,
		"exception.escaped":    "False",
	}
	if !reflect.DeepEqual(events[0]["attributes"], wantExc) {
		t.Fatalf("exception event attributes = %#v, want %#v", events[0]["attributes"], wantExc)
	}
	if events[0]["dropped_attributes_count"] != float64(0) {
		t.Fatalf("exception dropped_attributes_count = %#v, want 0", events[0]["dropped_attributes_count"])
	}
	wantCustom := map[string]any{
		"sku":      "SKU-1042",
		"units":    float64(42),
		"in_stock": true,
		"score":    "NaN",
		"fi.skill": map[string]any{"note": "kept-sibling"},
	}
	if !reflect.DeepEqual(events[1]["attributes"], wantCustom) {
		t.Fatalf("custom event attributes = %#v, want %#v", events[1]["attributes"], wantCustom)
	}
	if events[1]["dropped_attributes_count"] != float64(0) {
		t.Fatalf("custom dropped_attributes_count = %#v, want 0", events[1]["dropped_attributes_count"])
	}
}

// The stored row is what every attribute read, filter, picker and query is built
// from: it holds the span's generic attributes and no attachment reference.
func TestStoredRowHoldsNoAttachmentAttribute(t *testing.T) {
	const attachment = "12345678-1234-1234-1234-123456789abc"
	const occurrence = "87654321-4321-4321-4321-cba987654321"
	td := ptrace.NewTraces()
	sp := td.ResourceSpans().AppendEmpty().ScopeSpans().AppendEmpty().Spans().AppendEmpty()
	sp.Attributes().PutStr("ordinary", "retained")
	sp.Attributes().PutInt(normalization.AttachmentSchema, 1)
	sp.Attributes().PutStr(normalization.AttachmentRefs, `[{"attachment_id":"`+attachment+`","occurrence_id":"`+occurrence+`","direction":"output","modality":"audio","mime_type":"audio/wav","purpose":"turn_recording","message_index":2}]`)
	sp.Attributes().PutStr(normalization.AttachmentSession, attachment)
	sp.Attributes().PutStr(normalization.AttachmentNonce, occurrence)
	rows, err := Convert(td)
	if err != nil {
		t.Fatal(err)
	}
	stored, err := json.Marshal(rows)
	if err != nil {
		t.Fatal(err)
	}
	if !strings.Contains(string(stored), `"ordinary":"retained"`) {
		t.Fatalf("generic attribute not stored: %s", stored)
	}
	for _, text := range []string{normalization.AttachmentPrefix, attachment, occurrence, "audio/wav", "turn_recording"} {
		if strings.Contains(string(stored), text) {
			t.Errorf("stored row holds %q: %s", text, stored)
		}
	}
}

// DASH-E2E-010/011/012 pin exact legacy attribute maps. Provenance is a
// qualified-profile feature, not a new implicit field on every customer's span.
func TestLegacyCostDoesNotInjectProvenance(t *testing.T) {
	for _, kind := range []string{"chain", "llm"} {
		t.Run(kind, func(t *testing.T) {
			td := ptrace.NewTraces()
			sp := td.ResourceSpans().AppendEmpty().ScopeSpans().AppendEmpty().Spans().AppendEmpty()
			sp.Attributes().PutStr("fi.span.kind", kind)
			sp.Attributes().PutDouble("gen_ai.cost.total", 0)
			rows, err := Convert(td)
			if err != nil {
				t.Fatal(err)
			}
			attrs := rows[0]["attrs_string"].(map[string]string)
			if len(attrs) != 1 || attrs["fi.span.kind"] != kind {
				t.Fatalf("legacy attributes changed: %#v", attrs)
			}
		})
	}
}
