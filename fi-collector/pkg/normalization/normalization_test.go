package normalization

import (
	"encoding/json"
	"os"
	"reflect"
	"strings"
	"testing"

	"go.opentelemetry.io/collector/pdata/pcommon"
	"go.opentelemetry.io/collector/pdata/ptrace"
)

func TestSharedRegistryAndVectors(t *testing.T) {
	path := "../../../futureagi/tracer/utils/normalization/"
	raw, err := os.ReadFile(path + "profiles.json")
	if err != nil {
		t.Fatal(err)
	}
	if string(raw) != profileJSON {
		t.Fatal("run scripts/sync_trace_normalization.py: Go/Python contract drift")
	}
	raw, err = os.ReadFile(path + "vectors.json")
	if err != nil {
		t.Fatal(err)
	}
	var vectors []struct {
		SpanName             string `json:"span_name"`
		Name                 string
		Scope                struct{ Name, Version string }
		Attributes, Expected map[string]any
	}
	if err = json.Unmarshal(raw, &vectors); err != nil {
		t.Fatal(err)
	}
	for _, v := range vectors {
		t.Run(v.Name, func(t *testing.T) {
			scope := pcommon.NewInstrumentationScope()
			scope.SetName(v.Scope.Name)
			scope.SetVersion(v.Scope.Version)
			attrs := pcommon.NewMap()
			_ = attrs.FromRaw(v.Attributes)
			Normalize(attrs, ProfileFor(scope), v.SpanName)
			if !reflect.DeepEqual(attrs.AsRaw(), v.Expected) {
				t.Fatalf("got %#v; want %#v", attrs.AsRaw(), v.Expected)
			}
			Normalize(attrs, ProfileFor(scope), v.SpanName)
			if !reflect.DeepEqual(attrs.AsRaw(), v.Expected) {
				t.Fatal("normalization not idempotent")
			}
		})
	}
}

func TestNonAdditiveMovesEveryUsageAliasWithoutFakeCost(t *testing.T) {
	attrs := pcommon.NewMap()
	attrs.PutStr("fi.usage.contribution", "none")
	for _, k := range []string{"gen_ai.usage.input_tokens", "gen_ai.usage.cache_read_tokens", "gen_ai.usage.total_cost", "gen_ai.cost.total", "llm.cost.prompt", "llm.token_count.prompt", "llm.usage.completion_tokens"} {
		attrs.PutInt(k, 15)
	}
	Normalize(attrs, nil)
	for _, k := range []string{"gen_ai.usage.input_tokens", "gen_ai.cost.total", "llm.token_count.prompt"} {
		if _, ok := attrs.Get(k); ok {
			t.Errorf("additive key survived: %s", k)
		}
		if v, ok := attrs.Get("fi.source.summary." + k); !ok || v.Int() != 15 {
			t.Errorf("lost raw %s", k)
		}
	}
	if String(attrs, "fi.cost.kind") != "unknown" {
		t.Fatal("unknown source cost must not become confirmed zero")
	}
}

func TestAdditivePreservesCanonicalUsage(t *testing.T) {
	attrs := pcommon.NewMap()
	attrs.PutStr("fi.usage.contribution", "additive")
	attrs.PutInt("gen_ai.usage.input_tokens", 21)
	attrs.PutInt("gen_ai.usage.output_tokens", 8)

	Normalize(attrs, nil)
	for _, item := range []struct {
		key  string
		want int64
	}{
		{key: "gen_ai.usage.input_tokens", want: 21},
		{key: "gen_ai.usage.output_tokens", want: 8},
	} {
		value, ok := attrs.Get(item.key)
		if !ok || value.Int() != item.want {
			t.Fatalf("canonical usage %s = %v, want %d", item.key, value, item.want)
		}
		if _, ok := attrs.Get("fi.source.summary." + item.key); ok {
			t.Fatalf("additive usage moved to summary: %s", item.key)
		}
	}
}

func TestExplicitSessionAndKindWin(t *testing.T) {
	scope := pcommon.NewInstrumentationScope()
	scope.SetName("gemini-cli")
	scope.SetVersion("v1")
	attrs := pcommon.NewMap()
	attrs.PutStr("gen_ai.operation.name", "llm_call")
	attrs.PutStr("session.id", "explicit")
	attrs.PutStr("gen_ai.conversation.id", "fallback")
	attrs.PutStr("openinference.span.kind", "TOOL")
	Normalize(attrs, ProfileFor(scope))
	if String(attrs, "session.id") != "explicit" || String(attrs, "fi.span.kind") != "" {
		t.Fatal(attrs.AsRaw())
	}
}

func TestGenericConversationIDSessionFallback(t *testing.T) {
	t.Run("maps conversation id when no profile matches", func(t *testing.T) {
		attrs := pcommon.NewMap()
		attrs.PutStr("gen_ai.conversation.id", "conv-123")
		Normalize(attrs, nil)
		if String(attrs, "session.id") != "conv-123" {
			t.Fatalf("expected session.id=conv-123, got %v", attrs.AsRaw())
		}
		if String(attrs, "fi.normalization.profile") != "" {
			t.Fatalf("unexpected profile set: %v", attrs.AsRaw())
		}
	})

	t.Run("ignores conversation id exceeding 4096 bytes", func(t *testing.T) {
		attrs := pcommon.NewMap()
		attrs.PutStr("gen_ai.conversation.id", strings.Repeat("a", 4097))
		Normalize(attrs, nil)
		if String(attrs, "session.id") != "" {
			t.Fatalf("oversized conversation id must not set session.id, got len=%d", len(String(attrs, "session.id")))
		}
	})

	t.Run("explicit session.id wins over conversation id", func(t *testing.T) {
		attrs := pcommon.NewMap()
		attrs.PutStr("session.id", "explicit")
		attrs.PutStr("gen_ai.conversation.id", "conv-123")
		Normalize(attrs, nil)
		if String(attrs, "session.id") != "explicit" {
			t.Fatalf("explicit session.id must win, got %v", attrs.AsRaw())
		}
	})
}

func TestDetailsAreBoundedAndIdempotent(t *testing.T) {
	span := ptrace.NewSpan()
	span.Attributes().PutStr("fi.normalization.profile", "test")
	for i := 0; i < 70; i++ {
		ev := span.Events().AppendEmpty()
		ev.SetName("compaction\x01")
		ev.Attributes().PutStr("exception.type", "Error")
		ev.Attributes().PutStr("exception.message", "private-not-persisted")
		ev.Attributes().PutStr("unknown", strings.Repeat("x", 8192))
	}
	for i := 0; i < 35; i++ {
		l := span.Links().AppendEmpty()
		l.SetTraceID(pcommon.TraceID{1})
		l.SetSpanID(pcommon.SpanID{2})
		l.TraceState().FromRaw("vendor=private")
		l.Attributes().PutStr("fi.agent.caused_by.work_id", "opaque")
		l.Attributes().PutStr("unknown", "private")
	}
	StoreDetails(span)
	before := span.Attributes().AsRaw()
	if span.Events().Len() != MaxEvents || span.DroppedEventsCount() != 6 {
		t.Fatal("event cap")
	}
	if span.Events().At(0).Attributes().Len() != 1 || span.Events().At(0).DroppedAttributesCount() != 2 {
		t.Fatal("event allowlist")
	}
	links, _ := span.Attributes().Get("fi.otel.links")
	if links.Slice().Len() != MaxLinks {
		t.Fatal("link cap")
	}
	StoreDetails(span)
	if !reflect.DeepEqual(before, span.Attributes().AsRaw()) {
		t.Fatal("details not idempotent")
	}
	b, _ := json.Marshal(before)
	if strings.Contains(string(b), "private") {
		t.Fatal("unapproved content in links")
	}
}

func TestImmutableContractIsHeld(t *testing.T) {
	for _, k := range registry.AdmissionKeys {
		td := ptrace.NewTraces()
		sp := td.ResourceSpans().AppendEmpty().ScopeSpans().AppendEmpty().Spans().AppendEmpty()
		sp.Attributes().PutStr(k, "") // even malformed/empty identity must not bypass
		sp.Attributes().PutStr("fi.usage.contribution", "additive")
		if !RequiresAdmission(td) || IngestionHold(td) == "" {
			t.Fatalf("not held: %s", k)
		}
	}
	for _, v := range []string{"turn", "request", "attempt", "explicit", "invalid", ""} {
		td := ptrace.NewTraces()
		sp := td.ResourceSpans().AppendEmpty().ScopeSpans().AppendEmpty().Spans().AppendEmpty()
		sp.Attributes().PutStr("fi.usage.contribution", v)
		if !RequiresAdmission(td) || IngestionHold(td) == "" {
			t.Fatalf("not held: %s", v)
		}
	}
	for name, put := range map[string]func(pcommon.Map){
		"int":  func(attrs pcommon.Map) { attrs.PutInt("fi.usage.contribution", 1) },
		"bool": func(attrs pcommon.Map) { attrs.PutBool("fi.usage.contribution", true) },
	} {
		t.Run(name, func(t *testing.T) {
			td := ptrace.NewTraces()
			sp := td.ResourceSpans().AppendEmpty().ScopeSpans().AppendEmpty().Spans().AppendEmpty()
			put(sp.Attributes())
			if !RequiresAdmission(td) || IngestionHold(td) == "" {
				t.Fatal("non-string contribution was accepted")
			}
		})
	}
	for _, v := range []string{"none", "additive"} {
		t.Run(v, func(t *testing.T) {
			td := ptrace.NewTraces()
			sp := td.ResourceSpans().AppendEmpty().ScopeSpans().AppendEmpty().Spans().AppendEmpty()
			sp.Attributes().PutStr("fi.usage.contribution", v)
			if RequiresAdmission(td) || IngestionHold(td) != "" {
				t.Fatalf("supported contribution held: %s", v)
			}
			attrs := pcommon.NewMap()
			attrs.PutStr("fi.usage.contribution", v)
			attrs.PutInt("gen_ai.usage.input_tokens", 21)
			Normalize(attrs, nil)
			_, hasCanonical := attrs.Get("gen_ai.usage.input_tokens")
			_, hasSummary := attrs.Get("fi.source.summary.gen_ai.usage.input_tokens")
			if v == "none" && (hasCanonical || !hasSummary) {
				t.Fatal("none contribution did not move canonical usage")
			}
			if v == "additive" && (!hasCanonical || hasSummary) {
				t.Fatal("additive contribution did not preserve canonical usage")
			}
		})
	}
}

func TestLegacyEventNamesAreNotTruncated(t *testing.T) {
	span := ptrace.NewSpan()
	longName := strings.Repeat("x", 5000)
	longValue := strings.Repeat("y", 5000)
	for i := 0; i < 70; i++ {
		ev := span.Events().AppendEmpty()
		ev.SetName(longName)
		ev.Attributes().PutStr("exception.stacktrace", longValue)
	}
	StoreDetails(span)
	if span.Events().Len() != 70 || span.Events().At(0).Name() != longName {
		t.Fatal("changed legacy event names")
	}
	if got, ok := span.Events().At(0).Attributes().Get("exception.stacktrace"); !ok || got.Str() != longValue {
		t.Fatal("dropped or truncated unqualified event attribute")
	}
	if span.Events().At(0).DroppedAttributesCount() != 0 || span.DroppedEventsCount() != 0 {
		t.Fatal("unexpected dropped counts on unqualified span")
	}
	if _, ok := span.Attributes().Get("fi.otel.dropped_events_count"); ok {
		t.Fatal("unexpected dropped_events_count attribute on unqualified span")
	}
}

func TestUnqualifiedSpanKeepsAllEventAttributes(t *testing.T) {
	span := ptrace.NewSpan()
	stacktrace := "Traceback (most recent call last):\n" + strings.Repeat("  File \"app.py\", line 1\n", 200)
	exc := span.Events().AppendEmpty()
	exc.SetName("exception")
	exc.Attributes().PutStr("exception.type", "RuntimeError")
	exc.Attributes().PutStr("exception.message", "Inventory DB connection refused")
	exc.Attributes().PutStr("exception.stacktrace", stacktrace)
	exc.Attributes().PutStr("exception.escaped", "False")

	custom := span.Events().AppendEmpty()
	custom.SetName("inventory_query_started")
	custom.Attributes().PutStr("sku", "SKU-1042")
	custom.Attributes().PutInt("units", 42)
	custom.Attributes().PutDouble("latency_ms", 12.5)
	custom.Attributes().PutBool("in_stock", true)
	custom.Attributes().PutEmptySlice("tags").AppendEmpty().SetStr("primary")
	custom.Attributes().PutEmptyMap("meta").PutStr("db", "inventory-primary")

	wantExc := exc.Attributes().AsRaw()
	wantCustom := custom.Attributes().AsRaw()

	StoreDetails(span)
	StoreDetails(span)

	if span.Events().Len() != 2 {
		t.Fatalf("events len = %d, want 2", span.Events().Len())
	}
	if !reflect.DeepEqual(span.Events().At(0).Attributes().AsRaw(), wantExc) {
		t.Fatalf("exception attrs = %#v, want %#v", span.Events().At(0).Attributes().AsRaw(), wantExc)
	}
	if !reflect.DeepEqual(span.Events().At(1).Attributes().AsRaw(), wantCustom) {
		t.Fatalf("custom attrs = %#v, want %#v", span.Events().At(1).Attributes().AsRaw(), wantCustom)
	}
	if span.Events().At(0).DroppedAttributesCount() != 0 || span.Events().At(1).DroppedAttributesCount() != 0 {
		t.Fatalf("dropped attributes = %d/%d, want 0/0", span.Events().At(0).DroppedAttributesCount(), span.Events().At(1).DroppedAttributesCount())
	}
}
