package trajectdbexporter

import (
	"bytes"
	"context"
	"crypto/hmac"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"math"
	"reflect"
	"strings"
	"testing"
	"time"

	"github.com/future-agi/future-agi/fi-collector/pkg/detid"
	"go.opentelemetry.io/collector/pdata/pcommon"
	"go.opentelemetry.io/collector/pdata/ptrace"
)

// buildOTLPSpan constructs a minimal but representative LLM span: GenAI
// semconv attributes (so the hot-key derivation fires), an OpenInference
// span.kind tag, and a few overflow-class attributes.
func buildOTLPSpan() ptrace.Traces {
	traces := ptrace.NewTraces()
	rs := traces.ResourceSpans().AppendEmpty()
	rs.Resource().Attributes().PutStr("service.name", "my-llm-app")
	rs.Resource().Attributes().PutStr("fi.project_id", "11111111-1111-4111-8111-111111111111")
	rs.Resource().Attributes().PutStr("fi.org_id", "22222222-2222-4222-8222-222222222222")
	rs.Resource().Attributes().PutStr("fi.semconv", "openinference")

	ss := rs.ScopeSpans().AppendEmpty()
	sp := ss.Spans().AppendEmpty()
	tid := [16]byte{1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12, 13, 14, 15, 16}
	sid := [8]byte{9, 8, 7, 6, 5, 4, 3, 2}
	sp.SetTraceID(tid)
	sp.SetSpanID(sid)
	sp.SetName("llm.chat.completion")
	sp.SetStartTimestamp(pcommon.NewTimestampFromTime(time.Unix(1700000000, 0)))
	sp.SetEndTimestamp(pcommon.NewTimestampFromTime(time.Unix(1700000001, 500_000_000)))
	sp.Status().SetCode(ptrace.StatusCodeOk)
	a := sp.Attributes()
	a.PutStr("openinference.span.kind", "LLM")
	a.PutStr("gen_ai.system", "openai")
	a.PutStr("gen_ai.request.model", "gpt-4o-mini")
	a.PutStr("gen_ai.operation.name", "chat")
	a.PutInt("gen_ai.usage.input_tokens", 120)
	a.PutInt("gen_ai.usage.output_tokens", 38)
	a.PutInt("gen_ai.usage.total_tokens", 158)
	a.PutStr("input.value", "Hello, world!")
	a.PutStr("output.value", "Hi there.")
	// Goes to overflow because key starts with llm.prompt
	a.PutStr("llm.prompt.template", "{question}")
	// Goes to attrs_bool
	a.PutBool("user.is_premium", true)
	return traces
}

func TestConvertFileReadEvidence(t *testing.T) {
	const prefix = "fi.skill.files_read."
	for _, size := range []int{32, 33} {
		traces := buildOTLPSpan()
		rs := traces.ResourceSpans().At(0)
		span := rs.ScopeSpans().At(0).Spans().At(0)
		attrs := span.Attributes()
		attrs.PutStr(prefix+"sha256", "private-value")
		attrs.PutEmptyMap("fi.skill.files_read").PutStr("path", "private-value")
		rs.Resource().Attributes().PutStr(prefix+"path", "private-value")
		span.Events().AppendEmpty().Attributes().PutStr(prefix+"ordinal", "private-value")
		attrs.PutInt(prefix+"unmanaged_count", 2)
		attrs.PutStr(prefix+"dropped_count", "private-value")
		items := attrs.PutEmptySlice(prefix + "ordinal")
		for i := 0; i < size; i++ {
			items.AppendEmpty().SetInt(int64(i))
		}
		rows, err := Convert(traces)
		if err != nil {
			t.Fatal(err)
		}
		wire, err := json.Marshal(rows[0])
		if err != nil || strings.Contains(string(wire), "private-value") {
			t.Fatal("rejected file evidence reached storage")
		}
		ordinals, present := rows[0]["attributes_extra"].(map[string]any)[prefix+"ordinal"]
		if present != (size == 32) || rows[0]["attrs_number"].(map[string]float64)[prefix+"unmanaged_count"] != 2 {
			t.Fatal("incorrect stored ordinal/count evidence")
		}
		if present && !reflect.DeepEqual(ordinals, items.AsRaw()) {
			t.Fatal("stored ordinals differ from the accepted batch")
		}
	}
}

// Resource attributes keep no file evidence nested in a container (fi or
// fi.skill, a map or JSON text, matched with NUL characters removed); the rest
// of the container is stored. Event attributes reach storage only through the
// registry's event keys (normalization), so they are checked directly below.
func TestConvertFileReadEvidenceNestedInContainers(t *testing.T) {
	traces := buildOTLPSpan()
	rs := traces.ResourceSpans().At(0)
	resource := rs.Resource().Attributes()
	skill := resource.PutEmptyMap("fi").PutEmptyMap("skill")
	skill.PutEmptyMap("files_read").PutStr("path", "private-value")
	skill.PutStr("load", "resource-kept")
	resource.PutStr("fi.sk\x00ill", `{"files_read": {"path": "private-value"}, "other": "text-kept"}`)
	rows, err := Convert(traces)
	if err != nil {
		t.Fatal(err)
	}
	wire, err := json.Marshal(rows[0])
	if err != nil {
		t.Fatal(err)
	}
	if strings.Contains(string(wire), "private-value") {
		t.Fatalf("file evidence nested in a container reached storage: %s", wire)
	}
	for _, kept := range []string{"resource-kept", "text-kept"} {
		if !strings.Contains(string(wire), kept) {
			t.Errorf("%s was not stored", kept)
		}
	}
}

func appendConverterNestedEvidence(items pcommon.Slice, count int) {
	for i := 0; i < count; i++ {
		item := items.AppendEmpty().SetEmptyMap()
		item.PutEmptyMap("files_read").PutStr("path", "private-value")
		item.PutStr("kept", "kept")
	}
}

func appendConverterScaleSpan(spans ptrace.SpanSlice, index int) {
	span := spans.AppendEmpty()
	var traceID pcommon.TraceID
	id := index + 1
	traceID[14] = byte(id >> 8)
	traceID[15] = byte(id)
	var spanID pcommon.SpanID
	spanID[6] = byte(id >> 8)
	spanID[7] = byte(id)
	span.SetTraceID(traceID)
	span.SetSpanID(spanID)
	span.SetName("scale")
	span.SetStartTimestamp(pcommon.NewTimestampFromTime(time.Unix(1700000000, 0)))
	span.SetEndTimestamp(pcommon.NewTimestampFromTime(time.Unix(1700000001, 0)))

	attrs := span.Attributes()
	ordinals := attrs.PutEmptySlice("fi.skill.files_read.ordinal")
	for i := 0; i < 32; i++ {
		ordinals.AppendEmpty().SetInt(int64(i))
	}
	attrs.PutInt("fi.skill.files_read.unmanaged_count", 2_147_483_647)
	attrs.PutInt("fi.skill.files_read.dropped_count", 2_147_483_647)

	eval := attrs.PutEmptyMap("eval_attributes")
	appendConverterNestedEvidence(eval.PutEmptyMap("fi").PutEmptySlice("skill"), 32)
	appendConverterNestedEvidence(eval.PutEmptySlice("fi.skill"), 32)
	evalOrdinals := eval.PutEmptySlice("fi.skill.files_read.ordinal")
	for i := 0; i < 32; i++ {
		evalOrdinals.AppendEmpty().SetInt(int64(i))
	}
	eval.PutInt("fi.skill.files_read.unmanaged_count", 2_147_483_647)
	eval.PutInt("fi.skill.files_read.dropped_count", 2_147_483_647)
}

func appendConverterBoundarySpan(
	spans ptrace.SpanSlice,
	index, entries int,
	ordinal, unmanaged, dropped int64,
	holders int,
) {
	span := spans.AppendEmpty()
	var traceID pcommon.TraceID
	id := index + 1
	traceID[14] = byte(id >> 8)
	traceID[15] = byte(id)
	var spanID pcommon.SpanID
	spanID[6] = byte(id >> 8)
	spanID[7] = byte(id)
	span.SetTraceID(traceID)
	span.SetSpanID(spanID)
	span.SetName("scale-boundary")
	span.SetStartTimestamp(pcommon.NewTimestampFromTime(time.Unix(1700000000, 0)))
	span.SetEndTimestamp(pcommon.NewTimestampFromTime(time.Unix(1700000001, 0)))

	attrs := span.Attributes()
	ordinals := attrs.PutEmptySlice("fi.skill.files_read.ordinal")
	for i := 0; i < entries; i++ {
		value := int64(i)
		if i == 0 {
			value = ordinal
		}
		ordinals.AppendEmpty().SetInt(value)
	}
	attrs.PutInt("fi.skill.files_read.unmanaged_count", unmanaged)
	attrs.PutInt("fi.skill.files_read.dropped_count", dropped)

	eval := attrs.PutEmptyMap("eval_attributes")
	appendConverterNestedEvidence(eval.PutEmptyMap("fi").PutEmptySlice("skill"), holders)
	appendConverterNestedEvidence(eval.PutEmptySlice("fi.skill"), holders)
	evalOrdinals := eval.PutEmptySlice("fi.skill.files_read.ordinal")
	for i := 0; i < entries; i++ {
		value := int64(i)
		if i == 0 {
			value = ordinal
		}
		evalOrdinals.AppendEmpty().SetInt(value)
	}
	eval.PutInt("fi.skill.files_read.unmanaged_count", unmanaged)
	eval.PutInt("fi.skill.files_read.dropped_count", dropped)
}

func TestConvertFileReadEvidenceAtBoundaryScale(t *testing.T) {
	const maxCount = int64(2_147_483_647)
	cases := []struct {
		name          string
		entries       int
		ordinal       int64
		unmanaged     int64
		dropped       int64
		holders       int
		wantOrdinals  bool
		wantUnmanaged bool
		wantDropped   bool
	}{
		{"all limits", 32, 999999, maxCount, maxCount, 32, true, true, true},
		{"one past entries", 33, 31, maxCount, maxCount, 33, false, true, true},
		{"one past ordinal", 1, 1000000, maxCount, maxCount, 32, false, true, true},
		{"one past unmanaged", 1, 31, maxCount + 1, maxCount, 32, true, false, true},
		{"one past dropped", 1, 31, maxCount, maxCount + 1, 32, true, true, false},
	}

	for index, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			traces := ptrace.NewTraces()
			rs := traces.ResourceSpans().AppendEmpty()
			rs.Resource().Attributes().PutStr("fi.project_id", "11111111-1111-4111-8111-111111111111")
			rs.Resource().Attributes().PutStr("fi.org_id", "22222222-2222-4222-8222-222222222222")
			spans := rs.ScopeSpans().AppendEmpty().Spans()
			appendConverterBoundarySpan(
				spans, index, tc.entries, tc.ordinal, tc.unmanaged, tc.dropped, tc.holders,
			)

			rows, err := Convert(traces)
			if err != nil {
				t.Fatal(err)
			}
			row := rows[0]
			wire, err := json.Marshal(row)
			if err != nil {
				t.Fatal(err)
			}
			if strings.Contains(string(wire), "private-value") {
				t.Fatalf("row retained reported file text: %s", wire)
			}

			extra := row["attributes_extra"].(map[string]any)
			ordinals, present := extra["fi.skill.files_read.ordinal"]
			if present != tc.wantOrdinals {
				t.Fatalf("top-level ordinal presence=%v, want %v: %#v", present, tc.wantOrdinals, extra)
			}
			if present {
				values := ordinals.([]any)
				if len(values) != tc.entries {
					t.Fatalf("top-level ordinal count=%d, want %d", len(values), tc.entries)
				}
				if got := values[0].(int64); got != tc.ordinal {
					t.Fatalf("top-level first ordinal=%d, want %d", got, tc.ordinal)
				}
			}
			numbers := row["attrs_number"].(map[string]float64)
			if _, present := numbers["fi.skill.files_read.unmanaged_count"]; present != tc.wantUnmanaged {
				t.Fatalf("top-level unmanaged presence=%v, want %v", present, tc.wantUnmanaged)
			}
			if _, present := numbers["fi.skill.files_read.dropped_count"]; present != tc.wantDropped {
				t.Fatalf("top-level dropped presence=%v, want %v", present, tc.wantDropped)
			}

			eval, ok := extra["eval_attributes"].(map[string]any)
			if !ok {
				t.Fatalf("eval_attributes was not retained as a map: %#v", extra)
			}
			evalOrdinals, present := eval["fi.skill.files_read.ordinal"]
			if present != tc.wantOrdinals {
				t.Fatalf("nested ordinal presence=%v, want %v: %#v", present, tc.wantOrdinals, eval)
			}
			if present {
				values := evalOrdinals.([]any)
				if len(values) != tc.entries {
					t.Fatalf("nested ordinal count=%d, want %d", len(values), tc.entries)
				}
				if got := values[0].(int64); got != tc.ordinal {
					t.Fatalf("nested first ordinal=%d, want %d", got, tc.ordinal)
				}
			}
			if _, present := eval["fi.skill.files_read.unmanaged_count"]; present != tc.wantUnmanaged {
				t.Fatalf("nested unmanaged presence=%v, want %v", present, tc.wantUnmanaged)
			}
			if _, present := eval["fi.skill.files_read.dropped_count"]; present != tc.wantDropped {
				t.Fatalf("nested dropped presence=%v, want %v", present, tc.wantDropped)
			}
			if _, ok := eval["fi"]; ok {
				t.Fatalf("nested fi list with evidence was retained: %#v", eval)
			}
			if _, ok := eval["fi.skill"]; ok {
				t.Fatalf("direct fi.skill list with evidence was retained: %#v", eval)
			}
		})
	}
}

func TestConvertFileReadEvidenceAtBatchScale(t *testing.T) {
	const batchSize = 512

	traces := ptrace.NewTraces()
	rs := traces.ResourceSpans().AppendEmpty()
	rs.Resource().Attributes().PutStr("fi.project_id", "11111111-1111-4111-8111-111111111111")
	rs.Resource().Attributes().PutStr("fi.org_id", "22222222-2222-4222-8222-222222222222")
	ss := rs.ScopeSpans().AppendEmpty().Spans()
	for i := 0; i < batchSize; i++ {
		appendConverterScaleSpan(ss, i)
	}

	rows, err := Convert(traces)
	if err != nil {
		t.Fatal(err)
	}
	if len(rows) != batchSize {
		t.Fatalf("rows=%d want %d", len(rows), batchSize)
	}
	for i, row := range rows {
		wire, err := json.Marshal(row)
		if err != nil {
			t.Fatal(err)
		}
		if strings.Contains(string(wire), "private-value") {
			t.Fatalf("row %d retained reported file text", i)
		}
		numbers := row["attrs_number"].(map[string]float64)
		for _, key := range []string{
			"fi.skill.files_read.unmanaged_count",
			"fi.skill.files_read.dropped_count",
		} {
			if got := numbers[key]; got != 2_147_483_647 {
				t.Errorf("row %d %s=%v want 2147483647", i, key, got)
			}
		}
		ordinals, ok := row["attributes_extra"].(map[string]any)["fi.skill.files_read.ordinal"].([]any)
		if !ok || len(ordinals) != 32 {
			t.Errorf("row %d top-level ordinals=%#v want 32 entries", i, row["attributes_extra"])
		}
		eval, ok := row["attributes_extra"].(map[string]any)["eval_attributes"].(map[string]any)
		if !ok {
			t.Fatalf("row %d eval_attributes was not retained as a map", i)
		}
		evalOrdinals, ok := eval["fi.skill.files_read.ordinal"].([]any)
		if !ok || len(evalOrdinals) != 32 {
			t.Errorf("row %d nested ordinals=%#v want 32 entries", i, eval)
		}
		for _, key := range []string{
			"fi.skill.files_read.unmanaged_count",
			"fi.skill.files_read.dropped_count",
		} {
			if got := eval[key]; got != int64(2_147_483_647) {
				t.Errorf("row %d nested %s=%#v want 2147483647", i, key, got)
			}
		}
	}
}

// Event attributes keep no file evidence nested in a container either, as a
// map or as JSON text; the rest of the container is stored.
func TestSpanEventsCheckContainers(t *testing.T) {
	events := ptrace.NewSpanEventSlice()
	attrs := events.AppendEmpty().Attributes()
	held := attrs.PutEmptyMap("fi.skill")
	held.PutEmptyMap("files_read").PutStr("path", "private-value")
	held.PutStr("load", "map-kept")
	attrs.PutStr("fi", `{"skill": {"files_read": {"path": "private-value"}}, "other": "text-kept"}`)
	got := string(spanEvents(events))
	if strings.Contains(got, "private-value") {
		t.Fatalf("file evidence nested in an event container was stored: %s", got)
	}
	for _, kept := range []string{"map-kept", "text-kept"} {
		if !strings.Contains(got, kept) {
			t.Errorf("%s was not stored: %s", kept, got)
		}
	}
}

// A key whose own name is in the namespace is evidence under any outer key,
// in span, resource and event attributes: fi.skill holding
// fi.skill.files_read.path, the same one level deeper, in a list item, in
// eval_attributes and in container text. Keys outside the namespace stay.
func TestConvertFileReadEvidenceNamedUnderAnOuterKey(t *testing.T) {
	traces := buildOTLPSpan()
	rs := traces.ResourceSpans().At(0)
	resource := rs.Resource().Attributes()
	resource.PutEmptyMap("fi.skill").PutStr("fi.skill.files_read.path", "private-value")
	resourceMeta := resource.PutEmptyMap("custom.meta")
	resourceMeta.PutStr("fi.skill.files_read.path", "private-value")
	resourceMeta.PutStr("note", "resource-kept")
	resource.PutStr("fi", `{"fi.skill.files_read.path": "private-value", "other": "text-kept"}`)

	attrs := rs.ScopeSpans().At(0).Spans().At(0).Attributes()
	held := attrs.PutEmptyMap("fi.skill")
	held.PutStr("fi.skill.files_read.path", "private-value")
	held.PutStr("load", "skill-kept")
	deeper := attrs.PutEmptyMap("fi").PutEmptyMap("skill").PutEmptyMap("fi.skill")
	deeper.PutEmptyMap("fi.skill.files_read").PutStr("path", "private-value")
	deeper.PutStr("load", "deep-kept")
	item := attrs.PutEmptySlice("custom.items").AppendEmpty().SetEmptyMap()
	item.PutStr("fi.skill.files_read.path", "private-value")
	item.PutStr("name", "item-kept")
	eval := attrs.PutEmptyMap("eval_attributes")
	eval.PutEmptyMap("fi.skill").PutStr("fi.skill.files_read.path", "private-value")
	eval.PutStr("kept", "eval-kept")
	control := attrs.PutEmptyMap("custom.control")
	control.PutEmptyMap("files_read").PutStr("path", "control-kept")
	control.PutStr("other.files_read.path", "control-kept")

	rows, err := Convert(traces)
	if err != nil {
		t.Fatal(err)
	}
	wire, err := json.Marshal(rows[0])
	if err != nil {
		t.Fatal(err)
	}
	if strings.Contains(string(wire), "private-value") {
		t.Fatalf("file evidence named under an outer key reached storage: %s", wire)
	}
	for _, kept := range []string{"resource-kept", "text-kept", "skill-kept", "deep-kept", "item-kept", "eval-kept"} {
		if !strings.Contains(string(wire), kept) {
			t.Errorf("%s was not stored", kept)
		}
	}

	resourceAttrs := rows[0]["resource_attrs"].(map[string]any)
	if value, ok := resourceAttrs["fi.skill"]; ok {
		t.Errorf("a resource container holding only evidence was stored: %#v", value)
	}
	extra := rows[0]["attributes_extra"].(map[string]any)
	wantExtra := map[string]any{
		"fi.skill":     map[string]any{"load": "skill-kept"},
		"fi":           map[string]any{"skill": map[string]any{"fi.skill": map[string]any{"load": "deep-kept"}}},
		"custom.items": []any{map[string]any{"name": "item-kept"}},
		"custom.control": map[string]any{
			"files_read":            map[string]any{"path": "control-kept"},
			"other.files_read.path": "control-kept",
		},
	}
	for key, want := range wantExtra {
		if got := extra[key]; !reflect.DeepEqual(got, want) {
			t.Errorf("attributes_extra[%q] = %#v, want %#v", key, got, want)
		}
	}
	if got, ok := extra["eval_attributes"].(map[string]any); !ok || !reflect.DeepEqual(got, map[string]any{"kept": "eval-kept"}) {
		t.Errorf("eval_attributes = %#v, want only the kept value", extra["eval_attributes"])
	}
}

func TestSpanEventsCheckKeysNamedUnderAnOuterKey(t *testing.T) {
	events := ptrace.NewSpanEventSlice()
	attrs := events.AppendEmpty().Attributes()
	held := attrs.PutEmptyMap("fi.skill")
	held.PutStr("fi.skill.files_read.path", "private-value")
	held.PutStr("load", "map-kept")
	item := attrs.PutEmptySlice("custom.items").AppendEmpty().SetEmptyMap()
	item.PutStr("fi.skill.files_read.path", "private-value")
	item.PutStr("name", "item-kept")
	control := attrs.PutEmptyMap("custom.control")
	control.PutEmptyMap("files_read").PutStr("path", "control-kept")

	got := string(spanEvents(events))
	if strings.Contains(got, "private-value") {
		t.Fatalf("file evidence named under an outer key was stored: %s", got)
	}
	var decoded []map[string]any
	if err := json.Unmarshal([]byte(got), &decoded); err != nil || len(decoded) != 1 {
		t.Fatalf("events = %s (%v)", got, err)
	}
	stored, _ := decoded[0]["attributes"].(map[string]any)
	want := map[string]any{
		"fi.skill":       map[string]any{"load": "map-kept"},
		"custom.items":   []any{map[string]any{"name": "item-kept"}},
		"custom.control": map[string]any{"files_read": map[string]any{"path": "control-kept"}},
	}
	if !reflect.DeepEqual(stored, want) {
		t.Fatalf("event attributes = %#v, want %#v", stored, want)
	}
}

// JSON text under an ordinary key that names the namespace is checked in
// resource and span attributes: cleaned when it reads as an object or a list,
// dropped when it only looks like JSON, and kept as sent when it is prose. A
// key holding the namespace after a prefix is dropped; a near miss is kept.
func TestConvertChecksJSONTextUnderOrdinaryKeys(t *testing.T) {
	const evidence = `{"fi.skill.files_read.path": "private-value", "load": "text-kept"}`
	const cut = `{"fi.skill.files_read.path": "private-value`
	const prose = "files_read = []"
	traces := buildOTLPSpan()
	rs := traces.ResourceSpans().At(0)
	resource := rs.Resource().Attributes()
	resource.PutStr("x", `{"fi.skill.files_read.path":"private-value"}`)
	resource.PutStr("custom.note", evidence)
	resource.PutStr("custom.cut", cut)
	resource.PutStr("custom.prose", prose)
	resource.PutStr("x.fi.skill.files_read.path", "private-value")
	resource.PutStr("x.fi.skill.files_reader", "resource-kept")

	attrs := rs.ScopeSpans().At(0).Spans().At(0).Attributes()
	attrs.PutStr("x", `{"fi.skill.files_read.path":"private-value"}`)
	attrs.PutStr("custom.note", evidence)
	attrs.PutStr("custom.cut", cut)
	attrs.PutStr("custom.prose", prose)
	attrs.PutStr("x.fi.skill.files_read", "private-value")

	rows, err := Convert(traces)
	if err != nil {
		t.Fatal(err)
	}
	wire, err := json.Marshal(rows[0])
	if err != nil {
		t.Fatal(err)
	}
	if strings.Contains(string(wire), "private-value") {
		t.Fatalf("file evidence in JSON text under an ordinary key reached storage: %s", wire)
	}

	resourceAttrs := rows[0]["resource_attrs"].(map[string]any)
	if got := resourceAttrs["custom.note"]; got != `{"load":"text-kept"}` {
		t.Errorf("resource custom.note = %#v, want the cleaned text", got)
	}
	if got := resourceAttrs["custom.prose"]; got != prose {
		t.Errorf("resource custom.prose = %#v, want it as sent", got)
	}
	if got := resourceAttrs["x.fi.skill.files_reader"]; got != "resource-kept" {
		t.Errorf("resource x.fi.skill.files_reader = %#v, want it as sent", got)
	}
	for _, key := range []string{"x", "custom.cut", "x.fi.skill.files_read.path"} {
		if value, ok := resourceAttrs[key]; ok {
			t.Errorf("resource %s was stored: %#v", key, value)
		}
	}

	extra := rows[0]["attributes_extra"].(map[string]any)
	attrsString := rows[0]["attrs_string"].(map[string]string)
	if got := extra["custom.note"]; got != `{"load":"text-kept"}` {
		t.Errorf("attributes_extra[custom.note] = %#v, want the cleaned text", got)
	}
	if got := attrsString["custom.prose"]; got != prose {
		t.Errorf("attrs_string[custom.prose] = %q, want it as sent", got)
	}
	for _, key := range []string{"x", "custom.cut", "x.fi.skill.files_read"} {
		if value, ok := extra[key]; ok {
			t.Errorf("attributes_extra[%s] was stored: %#v", key, value)
		}
		if value, ok := attrsString[key]; ok {
			t.Errorf("attrs_string[%s] was stored: %q", key, value)
		}
	}
}

// An input written as a Python repr, or an output cut short, keeps its place in
// the row when its files_read key is the sender's own.
func TestConvertKeepsContentWithAFilesReadKeyOfItsOwn(t *testing.T) {
	const input = `{'files_read': ['a.py'], 'query': 'x'}`
	const output = `{"answer": "done", "files_read": ["a.py", "b.p`
	traces := buildOTLPSpan()
	attrs := traces.ResourceSpans().At(0).ScopeSpans().At(0).Spans().At(0).Attributes()
	attrs.PutStr("input.value", input)
	attrs.PutStr("output.value", output)

	rows, err := Convert(traces)
	if err != nil {
		t.Fatal(err)
	}
	if got := rows[0]["input"]; got != input {
		t.Errorf("input = %#v, want it as sent", got)
	}
	if got := rows[0]["output"]; got != output {
		t.Errorf("output = %#v, want it as sent", got)
	}
}

// Event attributes are checked the same way, list items included: a cleaned
// item stays in its place as text, and an item that only looks like JSON
// becomes null.
func TestSpanEventsJSONChecksJSONTextUnderOrdinaryKeys(t *testing.T) {
	events := ptrace.NewSpanEventSlice()
	attrs := events.AppendEmpty().Attributes()
	attrs.PutStr("x", `{"fi.skill.files_read.path":"private-value"}`)
	attrs.PutStr("custom.note", `{"fi.skill.files_read.path": "private-value", "load": "event-kept"}`)
	attrs.PutStr("custom.cut", `{"fi.skill.files_read.path": "private-value`)
	attrs.PutStr("custom.prose", "files_read = []")
	items := attrs.PutEmptySlice("custom.items")
	items.AppendEmpty().SetStr(`{"fi.skill.files_read.path": "private-value", "name": "item-kept"}`)
	items.AppendEmpty().SetStr(`["cut", {"fi.skill.files_read.path": "private-value"`)
	items.AppendEmpty().SetStr("plain")
	attrs.PutStr("x.fi.skill.files_read", "private-value")
	attrs.PutStr("x.fi.skill.files_reader", "event-kept")

	got := string(spanEvents(events))
	if strings.Contains(got, "private-value") {
		t.Fatalf("file evidence in event JSON text was stored: %s", got)
	}
	var decoded []map[string]any
	if err := json.Unmarshal([]byte(got), &decoded); err != nil || len(decoded) != 1 {
		t.Fatalf("events = %s (%v)", got, err)
	}
	stored, _ := decoded[0]["attributes"].(map[string]any)
	want := map[string]any{
		"custom.note":             `{"load":"event-kept"}`,
		"custom.prose":            "files_read = []",
		"custom.items":            []any{`{"name":"item-kept"}`, nil, "plain"},
		"x.fi.skill.files_reader": "event-kept",
	}
	if !reflect.DeepEqual(stored, want) {
		t.Fatalf("event attributes = %#v, want %#v", stored, want)
	}
}

func TestConvertMinimalGenAISpan(t *testing.T) {
	rows, err := Convert(buildOTLPSpan())
	if err != nil {
		t.Fatal(err)
	}
	if len(rows) != 1 {
		t.Fatalf("rows=%d want 1", len(rows))
	}
	r := rows[0]

	expect := map[string]any{
		"project_id":       "11111111-1111-4111-8111-111111111111",
		"observation_type": "llm",
		"service_name":     "my-llm-app",
		// trace_id is emitted as the 36-char DASHED UUID (not 32-char hex) so it
		// matches PG tracer_trace.id, the migration backfill and the ids in
		// deleted_traces. span id stays 16-char hex.
		"trace_id":          "01020304-0506-0708-090a-0b0c0d0e0f10",
		"id":                "0908070605040302",
		"name":              "llm.chat.completion",
		"latency_ms":        int32(1500),
		"status":            "OK",
		"model":             "gpt-4o-mini",
		"provider":          "openai",
		"gen_ai_system":     "openai",
		"gen_ai_operation":  "chat",
		"prompt_tokens":     int32(120),
		"completion_tokens": int32(38),
		"total_tokens":      int32(158),
		"input":             "Hello, world!",
		"output":            "Hi there.",
		"semconv_source":    "openinference",
		"is_deleted":        uint8(0),
	}
	for k, want := range expect {
		got, ok := r[k]
		if !ok {
			t.Errorf("missing key %q", k)
			continue
		}
		if got != want {
			t.Errorf("%s: got %#v want %#v", k, got, want)
		}
	}

	// attrs_string must contain the GenAI scalar attributes (not the
	// overflow ones) — sanity-check shape.
	as := r["attrs_string"].(map[string]string)
	if as["gen_ai.request.model"] != "gpt-4o-mini" {
		t.Errorf("attrs_string missing gen_ai.request.model: %#v", as)
	}
	if _, present := as["llm.prompt.template"]; present {
		t.Errorf("llm.prompt.* should overflow, not land in attrs_string")
	}
	// attrs_bool: user.is_premium=true → 1
	ab := r["attrs_bool"].(map[string]uint8)
	if ab["user.is_premium"] != 1 {
		t.Errorf("attrs_bool[user.is_premium]=%d want 1", ab["user.is_premium"])
	}
	// overflow: llm.prompt.template
	of := r["attributes_extra"].(map[string]any)
	if _, ok := of["llm.prompt.template"]; !ok {
		t.Errorf("overflow missing llm.prompt.template: %#v", of)
	}

	// start_time must use the DateTime64(6) text shape.
	st := r["start_time"].(string)
	if !strings.HasPrefix(st, "2023-11-14 22:13:20") {
		t.Errorf("start_time format: got %q", st)
	}
	// _version is non-zero (used by ReplacingMergeTree).
	if r["_version"].(uint64) == 0 {
		t.Errorf("_version must be non-zero (used for dedup)")
	}
}

// Pin the runtime skill schema without introducing a new observation type.
// tdbwriter serializes these maps directly as JSONEachRow; dotted list keys
// must stay flat even after that JSON round trip (migration 013 stores text).
func TestConvertSkillAttributes(t *testing.T) {
	const version = "11111111-1111-4111-8111-111111111111"
	const second = "22222222-2222-4222-8222-222222222222"
	// The zero-value source is the original shape (no via/evidence keys); the
	// host rows lock the contract values added in SKILL-LOAD-EMITTER §1.4.
	sources := []struct{ via, evidence string }{
		{},
		{via: "host.claude-code", evidence: "agent_read"},
		{via: "host.codex", evidence: "agent_read"},
	}
	for _, source := range sources {
		for _, cached := range []bool{false, true} {
			traces := buildOTLPSpan()
			sp := traces.ResourceSpans().At(0).ScopeSpans().At(0).Spans().At(0)
			sp.SetName("skill.load")
			sp.SetKind(ptrace.SpanKindInternal)
			a := sp.Attributes()
			a.Clear()
			a.PutStr("fi.skill.version_id", version)
			a.PutInt("fi.skill.version", 3)
			a.PutInt("fi.skill.requested_version", 3)
			a.PutBool("fi.skill.load.cached", cached)
			a.PutBool("fi.skill.load.root_file", !cached)
			wantStrings := map[string]string{"fi.skill.version_id": version, RootMark: "1", TagsMark: "[]"}
			if source.via != "" {
				a.PutStr("fi.skill.load.via", source.via)
				a.PutStr("fi.skill.load.evidence", source.evidence)
				wantStrings["fi.skill.load.via"] = source.via
				wantStrings["fi.skill.load.evidence"] = source.evidence
			}
			versions := a.PutEmptySlice("fi.skills.version_ids")
			versions.AppendEmpty().SetStr(version)
			versions.AppendEmpty().SetStr(second)
			rows, err := Convert(traces)
			if err != nil || len(rows) != 1 {
				t.Fatalf("convert skill load (via=%q): rows=%d err=%v", source.via, len(rows), err)
			}
			r := rows[0]
			if r["name"] != "skill.load" || r["observation_type"] != "unknown" {
				t.Fatalf("skill.load must keep the existing observation type: %#v", r)
			}
			if got := r["attrs_string"].(map[string]string); !reflect.DeepEqual(got, wantStrings) {
				t.Fatalf("skill strings (via=%q): %#v", source.via, got)
			}
			if got := r["attrs_number"].(map[string]float64); !reflect.DeepEqual(got, map[string]float64{"fi.skill.version": 3, "fi.skill.requested_version": 3}) {
				t.Fatalf("skill numbers (via=%q): %#v", source.via, got)
			}
			var cachedByte uint8
			if cached {
				cachedByte = 1
			}
			if got := r["attrs_bool"].(map[string]uint8); !reflect.DeepEqual(got, map[string]uint8{"fi.skill.load.cached": cachedByte, "fi.skill.load.root_file": 1 - cachedByte}) {
				t.Fatalf("skill booleans (via=%q): %#v", source.via, got)
			}
			encoded, err := json.Marshal(r)
			if err != nil {
				t.Fatal(err)
			}
			var wire map[string]any
			if err := json.Unmarshal(encoded, &wire); err != nil {
				t.Fatal(err)
			}
			extra := wire["attributes_extra"].(map[string]any)
			if !reflect.DeepEqual(extra["fi.skills.version_ids"], []any{version, second}) {
				t.Fatalf("flat dotted array did not survive JSONEachRow encoding: %#v", extra)
			}
			if _, nested := extra["fi"]; nested {
				t.Fatal("skill attribute names must not become nested JSON paths")
			}
			for _, key := range []string{"fi.skill.load.via", "fi.skill.load.evidence"} {
				if _, inExtra := extra[key]; inExtra {
					t.Fatalf("%s must stay a typed string, not overflow: %#v", key, extra)
				}
			}
		}
	}
}

func TestConvertFailedSkillAttributes(t *testing.T) {
	// The host.codex/local_modification row locks the SKILL-LOAD-EMITTER §1.4
	// failure values: a digest mismatch on disk is a failed load with no identity.
	cases := []struct{ via, errorType string }{
		{via: "sdk.read_file", errorType: "integrity"},
		{via: "host.codex", errorType: "local_modification"},
	}
	for _, tc := range cases {
		traces := buildOTLPSpan()
		sp := traces.ResourceSpans().At(0).ScopeSpans().At(0).Spans().At(0)
		sp.SetName("skill.load")
		sp.Status().SetCode(ptrace.StatusCodeError)
		a := sp.Attributes()
		a.Clear()
		want := map[string]string{
			"fi.skill.name":            "policy",
			"fi.skill.requested_label": "production",
			"fi.skill.load.via":        tc.via,
			"error.type":               tc.errorType,
			"gen_ai.agent.name":        "reviewer",
			"fi.context.id":            "11111111-1111-4111-8111-111111111111",
			"fi.context.version_id":    "22222222-2222-4222-8222-222222222222",
		}
		for key, value := range want {
			a.PutStr(key, value)
		}
		want[RootMark], want[TagsMark] = "1", "[]"
		rows, err := Convert(traces)
		if err != nil || len(rows) != 1 {
			t.Fatalf("convert failed load (error.type=%q): rows=%d err=%v", tc.errorType, len(rows), err)
		}
		if rows[0]["status"] != "ERROR" || !reflect.DeepEqual(rows[0]["attrs_string"], want) {
			t.Fatalf("failure must preserve scope without manufacturing verified identity: %#v", rows[0])
		}
		extra := rows[0]["attributes_extra"].(map[string]any)
		for _, key := range []string{"fi.skill.id", "fi.skill.version_id", "fi.skill.digest"} {
			if _, fabricated := extra[key]; fabricated {
				t.Fatalf("failed load (error.type=%q) must not carry %s: %#v", tc.errorType, key, extra)
			}
		}
	}
}

func TestConvertHandlesMissingProjectID(t *testing.T) {
	traces := buildOTLPSpan()
	// Drop the project_id from resource attrs; fall-through must produce a
	// non-empty UUID (random) so CH's non-nullable column stays satisfied.
	traces.ResourceSpans().At(0).Resource().Attributes().Remove("fi.project_id")
	rows, err := Convert(traces)
	if err != nil {
		t.Fatal(err)
	}
	pid := rows[0]["project_id"].(string)
	if len(pid) != 36 || pid[14] != '4' {
		t.Errorf("expected v4 UUID, got %q", pid)
	}
}

func TestConvertParentSpan(t *testing.T) {
	traces := buildOTLPSpan()
	sp := traces.ResourceSpans().At(0).ScopeSpans().At(0).Spans().At(0)
	sp.SetParentSpanID([8]byte{0xa, 0xb, 0xc, 0xd, 0xe, 0xf, 0x1, 0x2})
	rows, _ := Convert(traces)
	if rows[0]["parent_span_id"] != "0a0b0c0d0e0f0102" {
		t.Errorf("parent_span_id: got %q", rows[0]["parent_span_id"])
	}
}

// traces: collector derives a CH `traces` row from the ROOT span so trace_dict
// resolves project_id/name for direct-to-collector SDK traffic. The app's OTLP
// ingest (the only other `traces` writer) is disabled CDC-off, so no double-write.

func TestConvertWithIdentities_TraceFromRootSpan(t *testing.T) {
	rows, ids, err := ConvertWithIdentities(context.Background(), buildOTLPSpan(), nil)
	if err != nil {
		t.Fatal(err)
	}
	ts := ids.Traces()
	if len(ts) != 1 {
		t.Fatalf("root span must yield exactly 1 trace; got %d", len(ts))
	}
	tr := ts[0]
	r := rows[0]
	// Trace columns are byte-identical to the span's; no second derivation.
	if tr.ID != r["trace_id"] {
		t.Errorf("trace.ID=%q want span trace_id=%q", tr.ID, r["trace_id"])
	}
	if tr.ProjectID != r["project_id"] {
		t.Errorf("trace.ProjectID=%q want span project_id=%q", tr.ProjectID, r["project_id"])
	}
	if tr.Name != r["name"] {
		t.Errorf("trace.Name=%q want span name=%q", tr.Name, r["name"])
	}
	if tr.Input != r["input"] || tr.Output != r["output"] {
		t.Errorf("trace input/output mismatch: %q/%q vs %q/%q", tr.Input, tr.Output, r["input"], r["output"])
	}
	if tr.CreatedAt != r["start_time"] {
		t.Errorf("trace.CreatedAt=%q want span start_time=%q", tr.CreatedAt, r["start_time"])
	}
	if tr.Version != r["_version"].(uint64) {
		t.Errorf("trace.Version=%d want span _version=%d (so the app mirror's later ts wins)", tr.Version, r["_version"])
	}
	// No session.id on the fixture → empty (→ NULL on write).
	if tr.SessionID != "" {
		t.Errorf("trace.SessionID must be empty without session.id, got %q", tr.SessionID)
	}
}

func TestConvertWithIdentities_NoTraceFromChildSpan(t *testing.T) {
	traces := buildOTLPSpan()
	traces.ResourceSpans().At(0).ScopeSpans().At(0).Spans().At(0).
		SetParentSpanID([8]byte{0xa, 0xb, 0xc, 0xd, 0xe, 0xf, 0x1, 0x2})
	_, ids, err := ConvertWithIdentities(context.Background(), traces, nil)
	if err != nil {
		t.Fatal(err)
	}
	if got := len(ids.Traces()); got != 0 {
		t.Errorf("a non-root span must NOT produce a trace row; got %d", got)
	}
}

func TestConvertWithIdentities_NoTraceWhenTraceIDZero(t *testing.T) {
	traces := buildOTLPSpan()
	// Zero trace id formats to all-zeros UUID (never ""); skip it, else every
	// malformed trace collapses onto one all-zeros trace_dict row (wrong project).
	traces.ResourceSpans().At(0).ScopeSpans().At(0).Spans().At(0).
		SetTraceID(pcommon.NewTraceIDEmpty())
	rows, ids, err := ConvertWithIdentities(context.Background(), traces, nil)
	if err != nil {
		t.Fatal(err)
	}
	if rows[0]["trace_id"] != "00000000-0000-0000-0000-000000000000" {
		t.Fatalf("precondition: zero trace id should format all-zeros, got %v", rows[0]["trace_id"])
	}
	if got := len(ids.Traces()); got != 0 {
		t.Errorf("a zero-trace-id root span must NOT produce a trace row; got %d", got)
	}
}

func TestConvertWithIdentities_NoTraceWhenProjectInvalid(t *testing.T) {
	traces := buildOTLPSpan()
	// No fi.project_id → coalesceUUID stamps a RANDOM project; skip (trace would
	// key on a meaningless project).
	traces.ResourceSpans().At(0).Resource().Attributes().Remove("fi.project_id")
	_, ids, err := ConvertWithIdentities(context.Background(), traces, nil)
	if err != nil {
		t.Fatal(err)
	}
	if got := len(ids.Traces()); got != 0 {
		t.Errorf("orphan (no valid project) span must NOT produce a trace row; got %d", got)
	}
}

func TestConvertWithIdentities_NoTraceWhenStartTimeZero(t *testing.T) {
	traces := buildOTLPSpan()
	// No StartTimestamp → _version 0 and a created_at that is only a guess. Skip.
	traces.ResourceSpans().At(0).ScopeSpans().At(0).Spans().At(0).
		SetStartTimestamp(pcommon.Timestamp(0))
	rows, ids, err := ConvertWithIdentities(context.Background(), traces, nil)
	if err != nil {
		t.Fatal(err)
	}
	if rows[0]["_version"].(uint64) != 0 {
		t.Fatalf("precondition: zero start should yield _version 0, got %v", rows[0]["_version"])
	}
	if got := len(ids.Traces()); got != 0 {
		t.Errorf("a zero-start-time root span must NOT produce a trace row; got %d", got)
	}
}

func TestConvertWithIdentities_VersionIsIngestTimeNotFutureStart(t *testing.T) {
	traces := buildOTLPSpan()
	// Producer clock skewed 24h ahead: _version is ingest wall-clock, not the
	// span start, so a future start can't outrank the app mirror's time.time_ns().
	future := time.Now().Add(24 * time.Hour)
	traces.ResourceSpans().At(0).ScopeSpans().At(0).Spans().At(0).
		SetStartTimestamp(pcommon.NewTimestampFromTime(future))
	before := uint64(time.Now().UTC().UnixNano())
	rows, ids, err := ConvertWithIdentities(context.Background(), traces, nil)
	if err != nil {
		t.Fatal(err)
	}
	if len(ids.Traces()) != 1 {
		t.Fatalf("expected 1 trace, got %d", len(ids.Traces()))
	}
	version := rows[0]["_version"].(uint64)
	futureNs := uint64(future.UTC().UnixNano())
	if version >= futureNs {
		t.Errorf("_version=%d must be ingest wall-clock, not the future start=%d", version, futureNs)
	}
	if version < before {
		t.Errorf("_version=%d must be >= ingest time captured before convert (%d)", version, before)
	}
	if ts := ids.Traces(); ts[0].Version != version {
		t.Errorf("trace.Version=%d must equal span _version=%d", ts[0].Version, version)
	}
}

func TestConvertWithIdentities_VersionAdvancesAcrossRePolls(t *testing.T) {
	// Same deterministic id re-polled later must get a STRICTLY newer _version so
	// the completed / recording-bearing row wins RMT dedup over the earlier poll.
	convertOnce := func() uint64 {
		rows, _, err := ConvertWithIdentities(context.Background(), buildOTLPSpan(), nil)
		if err != nil {
			t.Fatal(err)
		}
		return rows[0]["_version"].(uint64)
	}
	first := convertOnce()
	time.Sleep(time.Millisecond)
	second := convertOnce()
	if second <= first {
		t.Errorf("re-poll _version must advance: first=%d second=%d", first, second)
	}
}

func TestConvertWithIdentities_TraceProjectCanonicalized(t *testing.T) {
	traces := buildOTLPSpan()
	// Uppercase project id must land canonical (lowercase-dashed), matching the
	// app mirror, else co-owned traces split to two keys. UUID needs hex LETTERS
	// so ToUpper isn't a no-op (all-digit would make the assertion vacuous).
	canonical := "a1b2c3d4-e5f6-4a7b-8c9d-0e1f2a3b4c5d"
	upper := strings.ToUpper(canonical)
	if upper == canonical {
		t.Fatal("test fixture bug: uppercase form must differ from canonical")
	}
	traces.ResourceSpans().At(0).Resource().Attributes().PutStr("fi.project_id", upper)
	_, ids, err := ConvertWithIdentities(context.Background(), traces, nil)
	if err != nil {
		t.Fatal(err)
	}
	if got := ids.Traces()[0].ProjectID; got != canonical {
		t.Errorf("trace.ProjectID must be canonical lowercase-dashed; got %q", got)
	}
}

func TestConvertWithIdentities_RootAndChild_OneTrace(t *testing.T) {
	traces := buildOTLPSpan() // span[0] is the root
	// Append a child span sharing the same trace_id with a parent set.
	child := traces.ResourceSpans().At(0).ScopeSpans().At(0).Spans().AppendEmpty()
	child.SetTraceID(traces.ResourceSpans().At(0).ScopeSpans().At(0).Spans().At(0).TraceID())
	child.SetSpanID([8]byte{1, 1, 1, 1, 1, 1, 1, 1})
	child.SetParentSpanID([8]byte{9, 8, 7, 6, 5, 4, 3, 2}) // == root's span id
	child.SetName("child.tool.call")
	child.SetStartTimestamp(pcommon.NewTimestampFromTime(time.Unix(1700000000, 200_000_000)))
	_, ids, err := ConvertWithIdentities(context.Background(), traces, nil)
	if err != nil {
		t.Fatal(err)
	}
	ts := ids.Traces()
	if len(ts) != 1 {
		t.Fatalf("root+child of ONE trace must yield exactly 1 trace row; got %d", len(ts))
	}
	if ts[0].Name != "llm.chat.completion" {
		t.Errorf("the trace row must come from the ROOT span; got name %q", ts[0].Name)
	}
}

func TestConvertErrorStatus(t *testing.T) {
	traces := buildOTLPSpan()
	sp := traces.ResourceSpans().At(0).ScopeSpans().At(0).Spans().At(0)
	sp.Status().SetCode(ptrace.StatusCodeError)
	sp.Status().SetMessage("boom")
	rows, _ := Convert(traces)
	if rows[0]["status"] != "ERROR" {
		t.Errorf("status: got %v", rows[0]["status"])
	}
	if rows[0]["status_message"] != "boom" {
		t.Errorf("status_message: got %v", rows[0]["status_message"])
	}
}

func TestConvertLatencyClampedForOverflow(t *testing.T) {
	traces := buildOTLPSpan()
	sp := traces.ResourceSpans().At(0).ScopeSpans().At(0).Spans().At(0)
	sp.SetStartTimestamp(pcommon.NewTimestampFromTime(time.Unix(1, 0)))
	sp.SetEndTimestamp(pcommon.NewTimestampFromTime(time.Unix(1_000_000_000, 0))) // 31y
	rows, _ := Convert(traces)
	// Int32 max ≈ 2.14e9 ms ≈ 24.8 days
	if got := rows[0]["latency_ms"].(int32); got != math.MaxInt32 {
		t.Errorf("latency_ms = %d, want it clamped to %d", got, math.MaxInt32)
	}
}

// TrajectDB refuses a whole insert, other spans included, for one start_time
// outside its range. Such a span takes its end as its start, else the arrival
// time; it keeps _version 0, as a span without a start always had.
func TestConvertReplacesTimesTrajectDBRefuses(t *testing.T) {
	const past2262 = pcommon.Timestamp(math.MaxInt64) + 1
	end := time.Date(2026, 12, 1, 10, 0, 1, 123456000, time.UTC)
	good := pcommon.NewTimestampFromTime(end)
	const endText = "2026-12-01 10:00:01.123456"
	for name, tc := range map[string]struct {
		start, end pcommon.Timestamp
		wantStart  string // "" means the arrival time
		wantEnd    any
	}{
		"no start":                  {0, good, endText, endText},
		"start below a microsecond": {999, good, endText, endText},
		"start past 2262":           {past2262, good, endText, endText},
		"no end":                    {good, 0, endText, nil},
		"end past 2262":             {good, past2262, endText, nil},
		"neither":                   {0, 0, "", nil},
		"both past 2262":            {past2262, math.MaxUint64, "", nil},
	} {
		t.Run(name, func(t *testing.T) {
			traces := buildOTLPSpan()
			sp := traces.ResourceSpans().At(0).ScopeSpans().At(0).Spans().At(0)
			sp.SetStartTimestamp(tc.start)
			sp.SetEndTimestamp(tc.end)
			before := formatDateTime64(time.Now())
			rows, err := Convert(traces)
			if err != nil {
				t.Fatal(err)
			}
			row := rows[0]
			start := row["start_time"].(string)
			if tc.wantStart == "" {
				if after := formatDateTime64(time.Now()); start < before || start > after {
					t.Errorf("start_time = %s, want the arrival time (%s to %s)", start, before, after)
				}
			} else if start != tc.wantStart {
				t.Errorf("start_time = %s, want %s", start, tc.wantStart)
			}
			if row["end_time"] != tc.wantEnd {
				t.Errorf("end_time = %v, want %v", row["end_time"], tc.wantEnd)
			}
			if row["latency_ms"] != int32(0) {
				t.Errorf("latency_ms = %v, want 0 without both times", row["latency_ms"])
			}
			if hasStart := tc.start == good; (row["_version"].(uint64) != 0) != hasStart {
				t.Errorf("_version = %v with a stored start = %v", row["_version"], hasStart)
			}
		})
	}
}

// TrajectDB keeps an event's name, timestamp_ns and attributes and drops any
// other field, a text timestamp included.
func TestSpanEventsAreNativeEvents(t *testing.T) {
	events := ptrace.NewSpanEventSlice()
	first := events.AppendEmpty()
	first.SetName("a")
	first.SetTimestamp(1_767_000_000_123_456_789)
	first.Attributes().PutInt("units", 42)
	first.SetDroppedAttributesCount(3)
	late := events.AppendEmpty()
	late.SetName("b")
	late.SetTimestamp(math.MaxUint64)

	// b has a time TrajectDB would refuse the insert for: it is left out.
	// DroppedAttributesCount must not pollute event attributes with a synthetic key.
	const want = `[{"attributes":{"units":42},"name":"a","timestamp_ns":1767000000123456789},` +
		`{"attributes":{},"name":"b"}]`
	before := DroppedEventAttributes()
	if got := string(spanEvents(events)); got != want {
		t.Fatalf("events = %s, want %s", got, want)
	}
	if delta := DroppedEventAttributes() - before; delta != 3 {
		t.Fatalf("dropped event attributes increased by %d, want 3", delta)
	}
	if got := string(spanEvents(ptrace.NewSpanEventSlice())); got != "[]" {
		t.Fatalf("no events = %s, want []", got)
	}
}

// The spans table no longer computes environment and release, so the row
// carries them, by the backend's order (env_release_sql.py): the span's own
// attributes, then the resource's, in key order, blank values skipped.
func TestConvertStampsEnvironmentAndRelease(t *testing.T) {
	for name, tc := range map[string]struct {
		span, resource map[string]string
		env, release   string
	}{
		"neither": {env: "default"},
		"span before resource": {
			span:     map[string]string{"environment": "span-env", "service.version": "span-v"},
			resource: map[string]string{"langfuse.environment": "res-env", "langfuse.release": "res-v"},
			env:      "span-env", release: "span-v",
		},
		"key order": {
			resource: map[string]string{
				"environment": "last", "deployment.environment": "third", "deployment.environment.name": "second",
				"service.version": "3", "release": "2",
			},
			env: "second", release: "2",
		},
		"blank skipped, value trimmed": {
			span:     map[string]string{"langfuse.environment": " \t\n", "release": ""},
			resource: map[string]string{"deployment.environment": " prod\r\n", "service.version": "\v1.2 "},
			env:      "prod", release: "1.2",
		},
	} {
		t.Run(name, func(t *testing.T) {
			traces := buildOTLPSpan()
			rs := traces.ResourceSpans().At(0)
			for k, v := range tc.resource {
				rs.Resource().Attributes().PutStr(k, v)
			}
			for k, v := range tc.span {
				rs.ScopeSpans().At(0).Spans().At(0).Attributes().PutStr(k, v)
			}
			rows, err := Convert(traces)
			if err != nil {
				t.Fatal(err)
			}
			if rows[0]["environment"] != tc.env || rows[0]["release"] != tc.release {
				t.Fatalf("environment, release = %q, %q, want %q, %q", rows[0]["environment"], rows[0]["release"], tc.env, tc.release)
			}
		})
	}
}

// TrajectDB compares ids as text, so one id has one spelling.
func TestConvertCanonicalizesIDs(t *testing.T) {
	traces := buildOTLPSpan()
	res := traces.ResourceSpans().At(0).Resource().Attributes()
	res.PutStr("fi.project_id", "A1B2C3D4-E5F6-4A7B-8C9D-0E1F2A3B4C5D")
	res.PutStr("fi.org_id", "{B1B2C3D4-E5F6-4A7B-8C9D-0E1F2A3B4C5D}")
	rows, err := Convert(traces)
	if err != nil {
		t.Fatal(err)
	}
	if rows[0]["project_id"] != "a1b2c3d4-e5f6-4a7b-8c9d-0e1f2a3b4c5d" || rows[0]["org_id"] != "b1b2c3d4-e5f6-4a7b-8c9d-0e1f2a3b4c5d" {
		t.Fatalf("project_id, org_id = %v, %v, want them canonical", rows[0]["project_id"], rows[0]["org_id"])
	}
}

// ─── CH-derived dimensions (P3b step2): deterministic id stamping ──────────
//
// These tests pin the CONVERTER's extraction + gating. The id BYTES are
// covered by pkg/detid's parity gate; here we verify the converter pulls the
// right OTLP keys, applies the same gates as Django, and lands NULL when it
// should. We assert exact ids by re-deriving with detid (same formula) — the
// detid package separately proves detid == Python.

const (
	stampProject = "11111111-1111-4111-8111-111111111111" // matches buildOTLPSpan
	stampOrg     = "22222222-2222-4222-8222-222222222222"
)

// buildObserveSpanWith builds an LLM span tagged as an observe project with the
// given user.id / user.id.type / session.id span attributes. `set*` flags
// distinguish ABSENT from present (present-empty has different semantics).
func buildObserveSpanWith(userID string, setUser bool, userType string, setType bool, sessionID string, setSession bool) ptrace.Traces {
	traces := buildOTLPSpan()
	rs := traces.ResourceSpans().At(0)
	rs.Resource().Attributes().PutStr("project_type", "observe")
	a := rs.ScopeSpans().At(0).Spans().At(0).Attributes()
	if setUser {
		a.PutStr("user.id", userID)
	}
	if setType {
		a.PutStr("user.id.type", userType)
	}
	if setSession {
		a.PutStr("session.id", sessionID)
	}
	return traces
}

func TestStampEndUserAndSession_ObserveProject(t *testing.T) {
	traces := buildObserveSpanWith("sarthak@futureagi.com", true, "", false, "sess-123", true)
	rows, err := Convert(traces)
	if err != nil {
		t.Fatal(err)
	}
	r := rows[0]

	// end_user_id: type absent → "" sentinel → detid.EndUserID(..., "").
	wantEU := detid.EndUserID(stampProject, stampOrg, "sarthak@futureagi.com", "").String()
	if r["end_user_id"] != wantEU {
		t.Errorf("end_user_id: got %#v want %s", r["end_user_id"], wantEU)
	}
	// trace_session_id: present session.id → detid.TraceSessionID.
	wantSess := detid.TraceSessionID(stampProject, "sess-123").String()
	if r["trace_session_id"] != wantSess {
		t.Errorf("trace_session_id: got %#v want %s", r["trace_session_id"], wantSess)
	}
}

func TestStampEndUser_NonObserveProject_NullEndUser(t *testing.T) {
	// experiment project (the default buildOTLPSpan has NO project_type) must
	// NOT stamp end_user_id, but session is not observe-gated so it still
	// stamps.
	traces := buildOTLPSpan() // no project_type resource attr
	a := traces.ResourceSpans().At(0).ScopeSpans().At(0).Spans().At(0).Attributes()
	a.PutStr("user.id", "u1")
	a.PutStr("session.id", "s1")
	rows, _ := Convert(traces)
	r := rows[0]
	if r["end_user_id"] != nil {
		t.Errorf("end_user_id must be nil for non-observe project, got %#v", r["end_user_id"])
	}
	wantSess := detid.TraceSessionID(stampProject, "s1").String()
	if r["trace_session_id"] != wantSess {
		t.Errorf("trace_session_id must stamp regardless of project_type: got %#v want %s", r["trace_session_id"], wantSess)
	}
}

func TestStampEndUser_AbsentUserID_Null(t *testing.T) {
	traces := buildObserveSpanWith("", false, "", false, "", false) // nothing set
	rows, _ := Convert(traces)
	r := rows[0]
	if r["end_user_id"] != nil {
		t.Errorf("end_user_id must be nil when user.id absent, got %#v", r["end_user_id"])
	}
	if r["trace_session_id"] != nil {
		t.Errorf("trace_session_id must be nil when session.id absent, got %#v", r["trace_session_id"])
	}
}

func TestStampEndUser_EmptyUserID_Null(t *testing.T) {
	// Present-but-empty user.id is FALSY in Python (`if attributes.get(USER_ID):`)
	// → no end_user. Mirror that: empty user.id → NULL.
	traces := buildObserveSpanWith("", true, "", false, "", false)
	rows, _ := Convert(traces)
	if rows[0]["end_user_id"] != nil {
		t.Errorf("empty user.id must yield nil end_user_id, got %#v", rows[0]["end_user_id"])
	}
}

func TestStampEndUser_PresentEmptyType_IsCustom(t *testing.T) {
	// PRESENT empty user.id.type → get_user_id_type("") → "custom" (NOT the ""
	// sentinel). So it must differ from the absent-type id and equal the
	// "custom"-typed id.
	withEmptyType := buildObserveSpanWith("u1", true, "", true, "", false)
	rows, _ := Convert(withEmptyType)
	gotEmpty := rows[0]["end_user_id"]

	wantCustom := detid.EndUserID(stampProject, stampOrg, "u1", "custom").String()
	if gotEmpty != wantCustom {
		t.Errorf("present-empty type must normalize to \"custom\": got %#v want %s", gotEmpty, wantCustom)
	}
	// And must NOT equal the absent-type ("" sentinel) id.
	wantSentinel := detid.EndUserID(stampProject, stampOrg, "u1", "").String()
	if gotEmpty == wantSentinel {
		t.Error("present-empty type must NOT collapse to the absent/None sentinel id")
	}
}

func TestStampEndUser_KnownType_Passthrough(t *testing.T) {
	traces := buildObserveSpanWith("u1", true, "email", true, "", false)
	rows, _ := Convert(traces)
	want := detid.EndUserID(stampProject, stampOrg, "u1", "email").String()
	if rows[0]["end_user_id"] != want {
		t.Errorf("email type: got %#v want %s", rows[0]["end_user_id"], want)
	}
}

func TestStampSession_PresentEmptyName_Null(t *testing.T) {
	// A present but empty session.id ("") means no session on every writer:
	// no trace_session_id is stamped. See session_gate_test.go for the other
	// no-session values.
	traces := buildObserveSpanWith("", false, "", false, "", true) // session.id = ""
	rows, _ := Convert(traces)
	if rows[0]["trace_session_id"] != nil {
		t.Errorf("present-empty session.id must yield nil trace_session_id, got %#v", rows[0]["trace_session_id"])
	}
}

func TestStampEndUser_UppercaseProjectID_CanonicalizesToLowercaseKey(t *testing.T) {
	// The frozen ids were derived from str(uuid.UUID) (lowercase). If a producer
	// sends an UPPERCASE project_id/org_id, the stamp must still key on the
	// lowercase-canonical form — i.e. equal the lowercase-derived id.
	traces := buildOTLPSpan()
	rs := traces.ResourceSpans().At(0)
	rs.Resource().Attributes().PutStr("project_type", "observe")
	rs.Resource().Attributes().PutStr("fi.project_id", strings.ToUpper(stampProject))
	rs.Resource().Attributes().PutStr("fi.org_id", strings.ToUpper(stampOrg))
	rs.ScopeSpans().At(0).Spans().At(0).Attributes().PutStr("user.id", "u1")
	rows, _ := Convert(traces)

	// Must equal the id keyed on the LOWERCASE canonical project/org.
	want := detid.EndUserID(stampProject, stampOrg, "u1", "").String()
	if rows[0]["end_user_id"] != want {
		t.Errorf("uppercase project/org must canonicalize to lowercase key: got %#v want %s", rows[0]["end_user_id"], want)
	}
	// project_id COLUMN keeps its own contract (unchanged by this); we only
	// assert the deterministic-id key canonicalized.
}

func TestStampEndUser_UnparseableProjectID_Null(t *testing.T) {
	// A non-UUID project_id must NOT produce a malformed-key id — decline to
	// stamp (NULL is backfillable; a bad-key id is corruption).
	traces := buildOTLPSpan()
	rs := traces.ResourceSpans().At(0)
	rs.Resource().Attributes().PutStr("project_type", "observe")
	rs.Resource().Attributes().PutStr("fi.project_id", "not-a-uuid")
	rs.ScopeSpans().At(0).Spans().At(0).Attributes().PutStr("user.id", "u1")
	rs.ScopeSpans().At(0).Spans().At(0).Attributes().PutStr("session.id", "s1")
	rows, _ := Convert(traces)
	if rows[0]["end_user_id"] != nil {
		t.Errorf("unparseable project_id must yield nil end_user_id, got %#v", rows[0]["end_user_id"])
	}
	if rows[0]["trace_session_id"] != nil {
		t.Errorf("unparseable project_id must yield nil trace_session_id, got %#v", rows[0]["trace_session_id"])
	}
}

func TestStampEndUser_NumericUserID_StringCoerced(t *testing.T) {
	// A numeric user.id must coerce via AsString() (matching Python's f-string
	// str()), NOT route through the float64 attrs_number tier.
	traces := buildOTLPSpan()
	rs := traces.ResourceSpans().At(0)
	rs.Resource().Attributes().PutStr("project_type", "observe")
	rs.ScopeSpans().At(0).Spans().At(0).Attributes().PutInt("user.id", 12345)
	rows, _ := Convert(traces)
	want := detid.EndUserID(stampProject, stampOrg, "12345", "").String()
	if rows[0]["end_user_id"] != want {
		t.Errorf("numeric user.id must str()-coerce to \"12345\": got %#v want %s", rows[0]["end_user_id"], want)
	}
}

// ─── CH-derived dimensions (P3b step2 HALF 2): curated identity collection ──
//
// These tests pin ConvertWithIdentities: the per-batch DISTINCT end_users /
// trace_sessions the curated dual-write mirrors. The load-bearing invariant is
// ID-CONSISTENCY: the curated row's end_user_id / trace_session_id are
// BYTE-IDENTICAL to the ids the SAME converter stamped onto the span columns
// (one derivation, reused) — so the row keys line up with the span and the live
// dict read resolves. We also pin the curated-field extraction (user_id /
// normalized user_id_type / hash / metadata / external_session_id) and the
// within-batch dedup (N spans across M identities → exactly M rows).

func TestConvertWithIdentities_EndUserMatchesSpanColumn(t *testing.T) {
	// An observe span carrying user.id + curated hash/metadata + session.id.
	traces := buildObserveSpanWith("u@example.com", true, "email", true, "sess-9", true)
	a := traces.ResourceSpans().At(0).ScopeSpans().At(0).Spans().At(0).Attributes()
	a.PutStr("user.id.hash", "hash-abc")
	a.PutStr("user.metadata", `{"tier":"gold"}`)

	rows, ids, err := ConvertWithIdentities(context.Background(), traces, nil)
	if err != nil {
		t.Fatal(err)
	}
	if len(rows) != 1 {
		t.Fatalf("rows=%d want 1", len(rows))
	}
	if len(ids.EndUsers()) != 1 {
		t.Fatalf("end_users=%d want 1", len(ids.EndUsers()))
	}
	if len(ids.Sessions()) != 1 {
		t.Fatalf("sessions=%d want 1", len(ids.Sessions()))
	}

	eu := ids.EndUsers()[0]
	// ID-CONSISTENCY: curated row id == span column id (no second derivation).
	if eu.EndUserID != rows[0]["end_user_id"] {
		t.Errorf("curated end_user_id %q != span column %q", eu.EndUserID, rows[0]["end_user_id"])
	}
	// And it equals the detid formula keyed on the SAME normalized type.
	wantEU := detid.EndUserID(stampProject, stampOrg, "u@example.com", "email").String()
	if eu.EndUserID != wantEU {
		t.Errorf("end_user_id: got %q want %q", eu.EndUserID, wantEU)
	}
	// Curated fields.
	if eu.ProjectID != stampProject || eu.OrganizationID != stampOrg {
		t.Errorf("project/org: got %q/%q", eu.ProjectID, eu.OrganizationID)
	}
	if eu.UserID != "u@example.com" {
		t.Errorf("user_id: got %q", eu.UserID)
	}
	if eu.UserIDType != "email" {
		t.Errorf("user_id_type: got %q want email (the SAME normalized value seeding the id)", eu.UserIDType)
	}
	if eu.UserIDHash != "hash-abc" {
		t.Errorf("user_id_hash: got %q want hash-abc", eu.UserIDHash)
	}
	if eu.Metadata != `{"tier":"gold"}` {
		t.Errorf("metadata: got %q", eu.Metadata)
	}

	s := ids.Sessions()[0]
	if s.TraceSessionID != rows[0]["trace_session_id"] {
		t.Errorf("curated trace_session_id %q != span column %q", s.TraceSessionID, rows[0]["trace_session_id"])
	}
	wantSess := detid.TraceSessionID(stampProject, "sess-9").String()
	if s.TraceSessionID != wantSess || s.ExternalSessionID != "sess-9" || s.ProjectID != stampProject {
		t.Errorf("session row mismatch: %+v", s)
	}
}

func TestConvertWithIdentities_UntypedUser_EmptySentinelType(t *testing.T) {
	// Absent user.id.type → the "" sentinel on the curated row (consolidates
	// with NULL-typed history), and absent hash/metadata coerce to ""/"{}".
	traces := buildObserveSpanWith("u1", true, "", false, "", false)
	rows, ids, err := ConvertWithIdentities(context.Background(), traces, nil)
	if err != nil {
		t.Fatal(err)
	}
	if len(ids.EndUsers()) != 1 {
		t.Fatalf("end_users=%d want 1", len(ids.EndUsers()))
	}
	eu := ids.EndUsers()[0]
	if eu.UserIDType != "" {
		t.Errorf("absent type must be the \"\" sentinel, got %q", eu.UserIDType)
	}
	if eu.UserIDHash != "" {
		t.Errorf("absent user.id.hash must coerce to empty, got %q", eu.UserIDHash)
	}
	if eu.Metadata != "{}" {
		t.Errorf("absent user.metadata must coerce to \"{}\", got %q", eu.Metadata)
	}
	// Consistency with the span column once more.
	if eu.EndUserID != rows[0]["end_user_id"] {
		t.Errorf("id-consistency: %q != %q", eu.EndUserID, rows[0]["end_user_id"])
	}
}

func TestConvertWithIdentities_NonObserve_NoEndUser_ButSession(t *testing.T) {
	// Non-observe project: no end_user collected (observe-gated), but the
	// session IS collected (not observe-gated) — mirroring the span columns.
	traces := buildOTLPSpan() // no project_type
	a := traces.ResourceSpans().At(0).ScopeSpans().At(0).Spans().At(0).Attributes()
	a.PutStr("user.id", "u1")
	a.PutStr("session.id", "s1")
	rows, ids, err := ConvertWithIdentities(context.Background(), traces, nil)
	if err != nil {
		t.Fatal(err)
	}
	if len(ids.EndUsers()) != 0 {
		t.Errorf("non-observe must collect 0 end_users, got %d", len(ids.EndUsers()))
	}
	if rows[0]["end_user_id"] != nil {
		t.Errorf("span end_user_id must be nil for non-observe")
	}
	if len(ids.Sessions()) != 1 {
		t.Fatalf("session must be collected regardless of project_type, got %d", len(ids.Sessions()))
	}
	if ids.Sessions()[0].TraceSessionID != rows[0]["trace_session_id"] {
		t.Errorf("session id-consistency: %q != %q", ids.Sessions()[0].TraceSessionID, rows[0]["trace_session_id"])
	}
}

func TestConvertWithIdentities_DedupAcrossSpans(t *testing.T) {
	// Build ONE payload with 4 spans across 2 distinct end_users and 2 distinct
	// sessions (user A in session X twice, user B in session Y twice). The
	// per-batch collector must dedup to exactly M=2 end_users and M'=2 sessions,
	// each keyed by the deterministic id that the corresponding span carries.
	traces := ptrace.NewTraces()
	rs := traces.ResourceSpans().AppendEmpty()
	rs.Resource().Attributes().PutStr("service.name", "svc")
	rs.Resource().Attributes().PutStr("fi.project_id", stampProject)
	rs.Resource().Attributes().PutStr("fi.org_id", stampOrg)
	rs.Resource().Attributes().PutStr("project_type", "observe")
	ss := rs.ScopeSpans().AppendEmpty()

	addSpan := func(idx byte, user, sess string) {
		sp := ss.Spans().AppendEmpty()
		var tid [16]byte
		var sid [8]byte
		tid[0], sid[0] = idx, idx
		sp.SetTraceID(tid)
		sp.SetSpanID(sid)
		sp.SetName("llm.chat")
		sp.SetStartTimestamp(pcommon.NewTimestampFromTime(time.Unix(1700000000, 0)))
		sp.SetEndTimestamp(pcommon.NewTimestampFromTime(time.Unix(1700000001, 0)))
		a := sp.Attributes()
		a.PutStr("user.id", user)
		a.PutStr("session.id", sess)
	}
	addSpan(1, "userA", "sessX")
	addSpan(2, "userA", "sessX") // dup identity
	addSpan(3, "userB", "sessY")
	addSpan(4, "userB", "sessY") // dup identity

	rows, ids, err := ConvertWithIdentities(context.Background(), traces, nil)
	if err != nil {
		t.Fatal(err)
	}
	if len(rows) != 4 {
		t.Fatalf("rows=%d want 4 (every span still emitted)", len(rows))
	}
	if len(ids.EndUsers()) != 2 {
		t.Fatalf("end_users dedup: got %d want 2", len(ids.EndUsers()))
	}
	if len(ids.Sessions()) != 2 {
		t.Fatalf("sessions dedup: got %d want 2", len(ids.Sessions()))
	}
	// Each collected id must be one of the deterministic ids stamped on a span.
	spanEU := map[any]bool{rows[0]["end_user_id"]: true, rows[2]["end_user_id"]: true}
	for _, eu := range ids.EndUsers() {
		if !spanEU[eu.EndUserID] {
			t.Errorf("collected end_user_id %q not present on any span column", eu.EndUserID)
		}
	}
	wantA := detid.EndUserID(stampProject, stampOrg, "userA", "").String()
	wantB := detid.EndUserID(stampProject, stampOrg, "userB", "").String()
	gotIDs := map[string]bool{ids.EndUsers()[0].EndUserID: true, ids.EndUsers()[1].EndUserID: true}
	if !gotIDs[wantA] || !gotIDs[wantB] {
		t.Errorf("expected end_users {%s,%s}, got %v", wantA, wantB, gotIDs)
	}
}

func TestConvertWithIdentities_NonStringMetadata_JSONEncoded(t *testing.T) {
	// A map-valued user.metadata span attribute must render as JSON text (the CH
	// metadata String column holds JSON), not a Go-map string form.
	traces := buildObserveSpanWith("u1", true, "", false, "", false)
	a := traces.ResourceSpans().At(0).ScopeSpans().At(0).Spans().At(0).Attributes()
	md := a.PutEmptyMap("user.metadata")
	md.PutStr("k", "v")
	_, ids, err := ConvertWithIdentities(context.Background(), traces, nil)
	if err != nil {
		t.Fatal(err)
	}
	got := ids.EndUsers()[0].Metadata
	if got != `{"k":"v"}` {
		t.Errorf("map metadata must JSON-encode to {\"k\":\"v\"}, got %q", got)
	}
}

func TestConvertWithIdentities_EmptyValueHashAndMetadataAsAbsent(t *testing.T) {
	// An empty OTLP value is dropped by the Python ingest, so it must coerce to
	// ""/"{}" here too, not the "null" text that would count as carried metadata.
	traces := buildObserveSpanWith("u1", true, "", false, "", false)
	a := traces.ResourceSpans().At(0).ScopeSpans().At(0).Spans().At(0).Attributes()
	a.PutEmpty("user.id.hash")
	a.PutEmpty("user.metadata")
	_, ids, err := ConvertWithIdentities(context.Background(), traces, nil)
	if err != nil {
		t.Fatal(err)
	}
	eu := ids.EndUsers()[0]
	if eu.UserIDHash != "" || eu.Metadata != "{}" {
		t.Errorf("empty values: got hash=%q metadata=%q want \"\" and \"{}\"", eu.UserIDHash, eu.Metadata)
	}
}

func TestConvertWithIdentities_MetadataHTMLNotEscaped(t *testing.T) {
	// A map metadata value containing <, >, & must stay LITERAL (byte-parity
	// with Python json.dumps(ensure_ascii=False) in curated_writer), NOT become
	// < / & from Go's default HTML-escaping.
	traces := buildObserveSpanWith("u1", true, "", false, "", false)
	a := traces.ResourceSpans().At(0).ScopeSpans().At(0).Spans().At(0).Attributes()
	md := a.PutEmptyMap("user.metadata")
	md.PutStr("html", "<a>&</a>")
	_, ids, err := ConvertWithIdentities(context.Background(), traces, nil)
	if err != nil {
		t.Fatal(err)
	}
	got := ids.EndUsers()[0].Metadata
	if got != `{"html":"<a>&</a>"}` {
		t.Errorf("metadata must keep <,>,& literal (no HTML escaping); got %q", got)
	}
}

// TestResolveObservationType pins multi-convention span-kind resolution (mirror
// of Python get_observation_type ∘ normalize_span_kind). Regression guard:
// OTEL-GenAI / OpenLLMetry spans used to land "unknown" because the converter
// only read openinference/fi span.kind.
func TestResolveObservationType(t *testing.T) {
	cases := []struct {
		name  string
		attrs map[string]string
		want  string
	}{
		{"fi.span.kind", map[string]string{"fi.span.kind": "LLM"}, "llm"},
		{"openinference.span.kind", map[string]string{"openinference.span.kind": "Retriever"}, "retriever"},
		{"otel_genai gen_ai.span.kind", map[string]string{"gen_ai.span.kind": "LLM"}, "llm"},
		{"otel_genai operation chat", map[string]string{"gen_ai.operation.name": "chat"}, "llm"},
		{"otel_genai operation embeddings", map[string]string{"gen_ai.operation.name": "embeddings"}, "embedding"},
		{"openllmetry llm.request.type chat", map[string]string{"llm.request.type": "chat"}, "llm"},
		{"synonym execute_tool", map[string]string{"fi.span.kind": "execute_tool"}, "tool"},
		{"synonym invoke", map[string]string{"gen_ai.operation.name": "invoke"}, "chain"},
		{"conversation passes through", map[string]string{"fi.span.kind": "conversation"}, "conversation"},
		{"span-kind wins over operation", map[string]string{"fi.span.kind": "tool", "gen_ai.operation.name": "chat"}, "tool"},
		{"openllmetry llm.request.type completion", map[string]string{"llm.request.type": "completion"}, "llm"},
		{"openllmetry llm.request.type rerank", map[string]string{"llm.request.type": "rerank"}, "reranker"},
		{"traceloop.span.kind workflow", map[string]string{"traceloop.span.kind": "workflow"}, "chain"},
		{"traceloop.span.kind task", map[string]string{"traceloop.span.kind": "task"}, "chain"},
		{"traceloop.span.kind tool", map[string]string{"traceloop.span.kind": "tool"}, "tool"},
		{"fi.span.kind wins over traceloop", map[string]string{"fi.span.kind": "LLM", "traceloop.span.kind": "workflow"}, "llm"},
		{"unmapped value -> unknown", map[string]string{"llm.request.type": "image_generation"}, "unknown"},
		{"empty -> unknown", map[string]string{}, "unknown"},
	}
	for _, c := range cases {
		if got := resolveObservationType(c.attrs); got != c.want {
			t.Errorf("%s: resolveObservationType=%q want %q", c.name, got, c.want)
		}
	}
}

// TestConvertOpenLLMetryObservationTypes stores a Traceloop SDK trace (workflow
// root, completion and rerank children) with the types the Python OpenLLMetry
// adapter gives them, and labels the completion call's cost.
func TestConvertOpenLLMetryObservationTypes(t *testing.T) {
	traces := buildOTLPSpan()
	spans := traces.ResourceSpans().At(0).ScopeSpans().At(0).Spans()
	root := spans.At(0)
	root.SetName("wf.workflow")
	ra := root.Attributes()
	ra.Clear()
	ra.PutStr("traceloop.span.kind", "workflow")
	ra.PutStr("traceloop.entity.name", "wf")

	completion := spans.AppendEmpty()
	root.CopyTo(completion)
	completion.SetName("openai.completion")
	completion.SetSpanID([8]byte{1, 1, 1, 1, 1, 1, 1, 1})
	ca := completion.Attributes()
	ca.Clear()
	ca.PutStr("llm.request.type", "completion")
	ca.PutStr("gen_ai.system", "openai")
	ca.PutStr("gen_ai.request.model", "gpt-3.5-turbo-instruct")
	ca.PutInt("gen_ai.usage.prompt_tokens", 10)
	ca.PutInt("gen_ai.usage.completion_tokens", 5)

	rerank := spans.AppendEmpty()
	root.CopyTo(rerank)
	rerank.SetName("cohere.rerank")
	rerank.SetSpanID([8]byte{2, 2, 2, 2, 2, 2, 2, 2})
	rka := rerank.Attributes()
	rka.Clear()
	rka.PutStr("llm.request.type", "rerank")
	rka.PutStr("gen_ai.system", "cohere")

	rows, err := Convert(traces)
	if err != nil || len(rows) != 3 {
		t.Fatalf("convert: rows=%d err=%v", len(rows), err)
	}
	want := map[string]string{"wf.workflow": "chain", "openai.completion": "llm", "cohere.rerank": "reranker"}
	for _, r := range rows {
		name := r["name"].(string)
		if r["observation_type"] != want[name] {
			t.Errorf("%s: observation_type=%v want %q", name, r["observation_type"], want[name])
		}
		costKind := r["attrs_string"].(map[string]string)["fi.cost.kind"]
		if name == "openai.completion" && costKind == "" {
			t.Errorf("%s: fi.cost.kind must be set on an LLM span with token usage", name)
		}
		if name != "openai.completion" && costKind != "" {
			t.Errorf("%s: fi.cost.kind=%q, want none on a non-LLM span", name, costKind)
		}
	}
}

type stubPricer struct {
	cost            float64
	ok              bool
	calls           int
	openRouterCalls int
	lastOrg         string
	lastModel       string
}

func (s *stubPricer) TokenCost(ctx context.Context, orgID, model string, p, c int32, projectID string) (float64, bool) {
	s.calls++
	s.lastOrg = orgID
	s.lastModel = model
	return s.cost, s.ok
}

func (s *stubPricer) OpenRouterTokenCost(ctx context.Context, orgID, model string, p, c int32, projectID string) (float64, bool) {
	s.openRouterCalls++
	return s.TokenCost(ctx, orgID, model, p, c, projectID)
}

// makeLLMSpanOrgID is the org UUID stamped by makeLLMSpan's resource attrs —
// exported here so tests asserting org-scoped pricer routing don't hardcode
// the literal twice.
const makeLLMSpanOrgID = "5a1b0000-0000-4000-8000-000000000002"

func makeLLMSpan(attrs map[string]any) ptrace.Traces {
	td := ptrace.NewTraces()
	rs := td.ResourceSpans().AppendEmpty()
	// Converter reads the UNDERSCORED resource keys (fi.project_id / fi.org_id —
	// see ConvertWithIdentities), matching every other fixture in this file
	// (see e.g. line 21-22 above). A dotted key here silently fails to
	// populate projectID/orgID, defeating org-scoped pricer-routing assertions.
	rs.Resource().Attributes().PutStr("fi.project_id", "3f2e0000-0000-4000-8000-000000000001")
	rs.Resource().Attributes().PutStr("fi.org_id", makeLLMSpanOrgID)
	span := rs.ScopeSpans().AppendEmpty().Spans().AppendEmpty()
	span.SetName("llm-call")
	span.SetTraceID([16]byte{1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12, 13, 14, 15, 16})
	span.SetSpanID([8]byte{1, 2, 3, 4, 5, 6, 7, 8})
	for k, v := range attrs {
		switch t := v.(type) {
		case string:
			span.Attributes().PutStr(k, t)
		case float64:
			span.Attributes().PutDouble(k, t)
		case int:
			span.Attributes().PutInt(k, int64(t))
		}
	}
	return td
}

func TestSpanCost_UserProvidedSkipsPricer(t *testing.T) {
	p := &stubPricer{cost: 99, ok: true}
	rows, _, err := ConvertWithIdentities(context.Background(), makeLLMSpan(map[string]any{
		"gen_ai.cost.total":          0.42,
		"gen_ai.request.model":       "gpt-4o",
		"gen_ai.usage.input_tokens":  100,
		"gen_ai.usage.output_tokens": 50,
	}), p)
	if err != nil {
		t.Fatal(err)
	}
	if got := rows[0]["cost"].(float64); got != 0.42 {
		t.Fatalf("user cost must win, got %v", got)
	}
	if p.calls != 0 {
		t.Fatal("pricer must not be called when user provided cost")
	}
}

func TestSpanCost_TokenPricedWhenNoUserCost(t *testing.T) {
	p := &stubPricer{cost: 0.0075, ok: true}
	rows, _, err := ConvertWithIdentities(context.Background(), makeLLMSpan(map[string]any{
		"gen_ai.request.model":       "gpt-4o",
		"gen_ai.usage.input_tokens":  1000,
		"gen_ai.usage.output_tokens": 500,
	}), p)
	if err != nil {
		t.Fatal(err)
	}
	if got := rows[0]["cost"].(float64); got != 0.0075 {
		t.Fatalf("want pricer cost 0.0075, got %v", got)
	}
	if rows[0]["prompt_tokens"].(int32) != 1000 || rows[0]["total_tokens"].(int32) != 1500 {
		t.Fatalf("token columns wrong: %+v", rows[0])
	}
	// Org-scoped routing: the orgID the pricer receives must be the fixture's
	// resource-stamped org, not empty/wrong — proves ConvertWithIdentities
	// plumbs fi.org_id (not e.g. project_id) through to Pricer.TokenCost.
	if p.lastOrg != makeLLMSpanOrgID {
		t.Fatalf("pricer received orgID %q, want %q (fixture org)", p.lastOrg, makeLLMSpanOrgID)
	}
}

// TestSpanCost_ExplicitZeroUserCostNotOverwritten pins a named coverage gap
// (Task 8 review): a user who explicitly sets gen_ai.cost.total=0 means it —
// the row cost must stay 0 even with a LIVE pricer that would return a
// non-zero value, and the pricer must NOT be called (hot.CostUserSet gates
// on presence, not truthiness/non-zero-ness of the attribute).
func TestSpanCost_ExplicitZeroUserCostNotOverwritten(t *testing.T) {
	p := &stubPricer{cost: 55.5, ok: true}
	rows, _, err := ConvertWithIdentities(context.Background(), makeLLMSpan(map[string]any{
		"gen_ai.cost.total":          0.0,
		"gen_ai.request.model":       "gpt-4o",
		"gen_ai.usage.input_tokens":  100,
		"gen_ai.usage.output_tokens": 50,
	}), p)
	if err != nil {
		t.Fatal(err)
	}
	if got := rows[0]["cost"].(float64); got != 0 {
		t.Fatalf("explicit-zero user cost must stay 0, got %v", got)
	}
	if p.calls != 0 {
		t.Fatalf("pricer must not be called when user explicitly set cost=0, got %d calls", p.calls)
	}
}

func TestSpanCost_NilPricerAndUnpriceable(t *testing.T) {
	rows, _, err := ConvertWithIdentities(context.Background(), makeLLMSpan(map[string]any{
		"gen_ai.request.model":      "mystery",
		"gen_ai.usage.input_tokens": 10,
	}), nil)
	if err != nil {
		t.Fatal(err)
	}
	if got := rows[0]["cost"].(float64); got != 0 {
		t.Fatalf("nil pricer must leave cost 0, got %v", got)
	}
}

// simulationMarkKey is spelled out here rather than read from the converter,
// so a typo in the converter's constant fails these tests.
const simulationMarkKey = "fi.simulation.origin"

// addChildAndSecondTrace appends to the fixture's one scope a child of its root
// span and the root of a second trace, both carrying user.id and session.id, so
// a skip that only covers root spans or the first trace is caught.
func addChildAndSecondTrace(traces ptrace.Traces, user, sess string) {
	spans := traces.ResourceSpans().At(0).ScopeSpans().At(0).Spans()
	rootTrace, rootSpan := spans.At(0).TraceID(), spans.At(0).SpanID()
	child := spans.AppendEmpty()
	child.SetTraceID(rootTrace)
	child.SetSpanID(pcommon.SpanID([8]byte{0x71, 1}))
	child.SetParentSpanID(rootSpan)
	second := spans.AppendEmpty()
	second.SetTraceID(pcommon.TraceID([16]byte{0x72, 2}))
	second.SetSpanID(pcommon.SpanID([8]byte{0x72, 2}))
	for _, sp := range []ptrace.Span{child, second} {
		sp.SetName("agent.turn")
		sp.SetStartTimestamp(pcommon.NewTimestampFromTime(time.Unix(1700000000, 0)))
		sp.SetEndTimestamp(pcommon.NewTimestampFromTime(time.Unix(1700000001, 0)))
		sp.Attributes().PutStr("user.id", user)
		sp.Attributes().PutStr("session.id", sess)
	}
}

func TestMarkedResourceWritesNoIdentityRows(t *testing.T) {
	const user, sess = "sim-user@example.test", "sim-session-1"
	wantEU := detid.EndUserID(stampProject, stampOrg, user, "").String()
	wantSess := detid.TraceSessionID(stampProject, sess).String()

	// The unmarked twin stamps both ids on every span and adds both rows, so
	// the fixture would stamp if the mark were ignored.
	twin := buildObserveSpanWith(user, true, "", false, sess, true)
	addChildAndSecondTrace(twin, user, sess)
	twinRows, twinIDs, err := ConvertWithIdentities(context.Background(), twin, nil)
	if err != nil {
		t.Fatal(err)
	}
	if len(twinRows) != 3 {
		t.Fatalf("unmarked twin: rows=%d want 3", len(twinRows))
	}
	for i, r := range twinRows {
		if r["end_user_id"] != wantEU || r["trace_session_id"] != wantSess {
			t.Fatalf("unmarked twin row %d: end_user_id=%#v trace_session_id=%#v, want %s and %s",
				i, r["end_user_id"], r["trace_session_id"], wantEU, wantSess)
		}
	}
	if len(twinIDs.EndUsers()) != 1 || len(twinIDs.Sessions()) != 1 || len(twinIDs.Traces()) != 2 {
		t.Fatalf("unmarked twin: end_users=%d sessions=%d traces=%d, want 1, 1 and 2",
			len(twinIDs.EndUsers()), len(twinIDs.Sessions()), len(twinIDs.Traces()))
	}

	cases := []struct {
		name string
		mark func(pcommon.Map)
		want any // the mark's value as resource_attrs keeps it
	}{
		{"string value", func(m pcommon.Map) { m.PutStr(simulationMarkKey, "simulation") }, "simulation"},
		{"empty string", func(m pcommon.Map) { m.PutStr(simulationMarkKey, "") }, ""},
		{"int value", func(m pcommon.Map) { m.PutInt(simulationMarkKey, 7) }, int64(7)},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			traces := buildObserveSpanWith(user, true, "", false, sess, true)
			addChildAndSecondTrace(traces, user, sess)
			tc.mark(traces.ResourceSpans().At(0).Resource().Attributes())

			rows, ids, err := ConvertWithIdentities(context.Background(), traces, nil)
			if err != nil {
				t.Fatal(err)
			}
			if len(rows) != 3 {
				t.Fatalf("rows=%d want 3", len(rows))
			}
			for i, r := range rows {
				for _, col := range []string{"end_user_id", "trace_session_id"} {
					if v, ok := r[col]; !ok || v != nil {
						t.Errorf("row %d: %s = %#v (present %v), want untyped nil", i, col, v, ok)
					}
				}
				attrs := r["attrs_string"].(map[string]string)
				if attrs["user.id"] != user || attrs["session.id"] != sess {
					t.Errorf("row %d: attrs_string must keep the span's identity attributes: user.id=%q session.id=%q",
						i, attrs["user.id"], attrs["session.id"])
				}
				res := r["resource_attrs"].(map[string]any)
				if got, ok := res[simulationMarkKey]; !ok || got != tc.want {
					t.Errorf("row %d: resource_attrs[%q] = %#v (present %v), want %#v", i, simulationMarkKey, got, ok, tc.want)
				}
			}
			if n := len(ids.EndUsers()); n != 0 {
				t.Errorf("end_users=%d want 0", n)
			}
			if n := len(ids.Sessions()); n != 0 {
				t.Errorf("sessions=%d want 0", n)
			}
			trs := ids.Traces()
			if len(trs) != 2 {
				t.Fatalf("traces=%d want 2 (each root span still writes its trace)", len(trs))
			}
			for _, tr := range trs {
				if tr.SessionID != "" {
					t.Errorf("trace %s SessionID = %q, want empty", tr.ID, tr.SessionID)
				}
			}
		})
	}
}

func TestMarkedResourceOnlyIdentityDiffers(t *testing.T) {
	const user, sess = "sim-user@example.test", "sim-session-2"
	unmarked := buildObserveSpanWith(user, true, "email", true, sess, true)
	marked := buildObserveSpanWith(user, true, "email", true, sess, true)
	marked.ResourceSpans().At(0).Resource().Attributes().PutStr(simulationMarkKey, "simulation")

	uRows, _, err := ConvertWithIdentities(context.Background(), unmarked, nil)
	if err != nil {
		t.Fatal(err)
	}
	mRows, _, err := ConvertWithIdentities(context.Background(), marked, nil)
	if err != nil {
		t.Fatal(err)
	}
	if len(uRows) != 1 || len(mRows) != 1 {
		t.Fatalf("rows: unmarked=%d marked=%d, want 1 and 1", len(uRows), len(mRows))
	}
	u, m := uRows[0], mRows[0]

	// Same key set: equal counts here, and every unmarked key found below.
	if len(u) != len(m) {
		t.Errorf("key count: unmarked=%d marked=%d", len(u), len(m))
	}

	// Every other column is identical.
	differ := map[string]bool{"end_user_id": true, "trace_session_id": true, "resource_attrs": true, "_version": true}
	for k, uv := range u {
		mv, ok := m[k]
		if !ok {
			t.Errorf("marked row lacks key %q", k)
			continue
		}
		if differ[k] {
			continue
		}
		if !reflect.DeepEqual(uv, mv) {
			t.Errorf("%s: marked %#v, unmarked %#v", k, mv, uv)
		}
	}

	// The identity columns are the one difference: set on the unmarked row, nil on the marked one.
	for _, col := range []string{"end_user_id", "trace_session_id"} {
		if u[col] == nil {
			t.Errorf("unmarked %s is nil, want a stamped id", col)
		}
		if m[col] != nil {
			t.Errorf("marked %s = %#v, want nil", col, m[col])
		}
	}

	// resource_attrs: the unmarked map plus exactly the mark.
	uRes := u["resource_attrs"].(map[string]any)
	mRes := m["resource_attrs"].(map[string]any)
	if _, ok := uRes[simulationMarkKey]; ok {
		t.Fatalf("unmarked twin must not carry the mark: %#v", uRes)
	}
	wantRes := make(map[string]any, len(uRes)+1)
	for k, v := range uRes {
		wantRes[k] = v
	}
	wantRes[simulationMarkKey] = "simulation"
	if !reflect.DeepEqual(mRes, wantRes) {
		t.Errorf("marked resource_attrs = %#v, want %#v", mRes, wantRes)
	}

	for name, r := range map[string]map[string]any{"unmarked": u, "marked": m} {
		if v, _ := r["_version"].(uint64); v == 0 {
			t.Errorf("%s _version must be nonzero, got %#v", name, r["_version"])
		}
	}
}

// appendIdentityResource appends an observe resource holding one root span
// with user.id and session.id, marked or not, and returns the span's row id.
func appendIdentityResource(traces ptrace.Traces, idx byte, user, sess string, marked bool) string {
	rs := traces.ResourceSpans().AppendEmpty()
	ra := rs.Resource().Attributes()
	ra.PutStr("service.name", "sim-agent")
	ra.PutStr("fi.project_id", stampProject)
	ra.PutStr("fi.org_id", stampOrg)
	ra.PutStr("project_type", "observe")
	if marked {
		ra.PutStr(simulationMarkKey, "simulation")
	}
	sp := rs.ScopeSpans().AppendEmpty().Spans().AppendEmpty()
	var tid [16]byte
	var sid [8]byte
	tid[0], tid[15], sid[0], sid[7] = idx, idx, idx, idx
	sp.SetTraceID(tid)
	sp.SetSpanID(sid)
	sp.SetName("agent.turn")
	sp.SetStartTimestamp(pcommon.NewTimestampFromTime(time.Unix(1700000000, 0)))
	sp.SetEndTimestamp(pcommon.NewTimestampFromTime(time.Unix(1700000001, 0)))
	sp.Attributes().PutStr("user.id", user)
	sp.Attributes().PutStr("session.id", sess)
	return pcommon.SpanID(sid).String()
}

func TestMarkedAndUnmarkedResourcesInOneBatch(t *testing.T) {
	const (
		markedUser, markedSess = "sim-user-m@example.test", "sim-session-m"
		plainUser, plainSess   = "plain-user-u@example.test", "plain-session-u"
	)
	wantEU := detid.EndUserID(stampProject, stampOrg, plainUser, "").String()
	wantSess := detid.TraceSessionID(stampProject, plainSess).String()

	for _, markedFirst := range []bool{true, false} {
		name := "unmarked first"
		if markedFirst {
			name = "marked first"
		}
		t.Run(name, func(t *testing.T) {
			traces := ptrace.NewTraces()
			var markedSpan, plainSpan string
			if markedFirst {
				markedSpan = appendIdentityResource(traces, 0x31, markedUser, markedSess, true)
				plainSpan = appendIdentityResource(traces, 0x32, plainUser, plainSess, false)
			} else {
				plainSpan = appendIdentityResource(traces, 0x32, plainUser, plainSess, false)
				markedSpan = appendIdentityResource(traces, 0x31, markedUser, markedSess, true)
			}

			rows, ids, err := ConvertWithIdentities(context.Background(), traces, nil)
			if err != nil {
				t.Fatal(err)
			}
			if len(rows) != 2 {
				t.Fatalf("rows=%d want 2", len(rows))
			}
			byID := make(map[string]map[string]any, len(rows))
			for _, r := range rows {
				id, _ := r["id"].(string)
				byID[id] = r
			}
			m, u := byID[markedSpan], byID[plainSpan]
			if m == nil || u == nil {
				t.Fatalf("rows by span id: marked %s found %v, unmarked %s found %v",
					markedSpan, m != nil, plainSpan, u != nil)
			}

			// Per row: only the unmarked resource's span is stamped.
			for _, col := range []string{"end_user_id", "trace_session_id"} {
				if v := m[col]; v != nil {
					t.Errorf("marked span %s = %#v, want nil", col, v)
				}
			}
			if u["end_user_id"] != wantEU {
				t.Errorf("unmarked span end_user_id = %#v, want %s", u["end_user_id"], wantEU)
			}
			if u["trace_session_id"] != wantSess {
				t.Errorf("unmarked span trace_session_id = %#v, want %s", u["trace_session_id"], wantSess)
			}

			// Per batch: exactly the unmarked resource's identities.
			if eus := ids.EndUsers(); len(eus) != 1 || eus[0].EndUserID != wantEU || eus[0].UserID != plainUser {
				t.Errorf("end_users = %+v, want exactly the unmarked user %s", eus, wantEU)
			}
			if ss := ids.Sessions(); len(ss) != 1 || ss[0].TraceSessionID != wantSess || ss[0].ExternalSessionID != plainSess {
				t.Errorf("sessions = %+v, want exactly the unmarked session %s", ss, wantSess)
			}

			// Both roots write their trace; only the unmarked one has a session.
			mTrace, _ := m["trace_id"].(string)
			uTrace, _ := u["trace_id"].(string)
			trs := ids.Traces()
			if len(trs) != 2 {
				t.Fatalf("traces=%d want 2", len(trs))
			}
			for _, tr := range trs {
				switch tr.ID {
				case mTrace:
					if tr.SessionID != "" {
						t.Errorf("marked trace SessionID = %q, want empty", tr.SessionID)
					}
				case uTrace:
					if tr.SessionID != wantSess {
						t.Errorf("unmarked trace SessionID = %q, want %s", tr.SessionID, wantSess)
					}
				default:
					t.Errorf("unexpected trace %q", tr.ID)
				}
			}
		})
	}
}

func TestSpanAttributeIsNotTheResourceMark(t *testing.T) {
	const user, sess = "attr-user@example.test", "attr-session-1"
	traces := buildObserveSpanWith(user, true, "", false, sess, true)
	traces.ResourceSpans().At(0).ScopeSpans().At(0).Spans().At(0).Attributes().PutStr(simulationMarkKey, "simulation")

	rows, ids, err := ConvertWithIdentities(context.Background(), traces, nil)
	if err != nil {
		t.Fatal(err)
	}
	if len(rows) != 1 {
		t.Fatalf("rows=%d want 1", len(rows))
	}
	wantEU := detid.EndUserID(stampProject, stampOrg, user, "").String()
	wantSess := detid.TraceSessionID(stampProject, sess).String()
	if rows[0]["end_user_id"] != wantEU {
		t.Errorf("end_user_id = %#v, want %s", rows[0]["end_user_id"], wantEU)
	}
	if rows[0]["trace_session_id"] != wantSess {
		t.Errorf("trace_session_id = %#v, want %s", rows[0]["trace_session_id"], wantSess)
	}
	if eus := ids.EndUsers(); len(eus) != 1 || eus[0].EndUserID != wantEU {
		t.Errorf("end_users = %+v, want exactly one with id %s", eus, wantEU)
	}
	if ss := ids.Sessions(); len(ss) != 1 || ss[0].TraceSessionID != wantSess {
		t.Errorf("sessions = %+v, want exactly one with id %s", ss, wantSess)
	}
}

// buildLiveKitQuickStart is the LiveKit README Quick Start shape: tracing is set
// up inside the entrypoint, so the untyped `agent_session` is the parentless
// root and an `llm_request` is its child.
func buildLiveKitQuickStart(withJobID bool) ptrace.Traces {
	traces := buildLiveKitJob("agent_session", withJobID)
	child := traces.ResourceSpans().At(0).ScopeSpans().At(0).Spans().At(1)
	child.SetName("llm_request")
	return traces
}

// buildLiveKitJob is a LiveKit worker trace: the untyped `job_entrypoint` root
// and its `agent_session` child, as the traceAI LiveKit exporter sends them.
func buildLiveKitJob(rootName string, withJobID bool) ptrace.Traces {
	traces := ptrace.NewTraces()
	rs := traces.ResourceSpans().AppendEmpty()
	rs.Resource().Attributes().PutStr("service.name", "voice-agent")
	rs.Resource().Attributes().PutStr("fi.project_id", "11111111-1111-4111-8111-111111111111")
	rs.Resource().Attributes().PutStr("fi.org_id", "22222222-2222-4222-8222-222222222222")
	spans := rs.ScopeSpans().AppendEmpty().Spans()
	tid := [16]byte{1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12, 13, 14, 15, 16}
	root := spans.AppendEmpty()
	root.SetTraceID(tid)
	root.SetSpanID([8]byte{1, 1, 1, 1, 1, 1, 1, 1})
	root.SetName(rootName)
	root.SetStartTimestamp(pcommon.NewTimestampFromTime(time.Unix(1700000000, 0)))
	root.SetEndTimestamp(pcommon.NewTimestampFromTime(time.Unix(1700000060, 0)))
	root.Attributes().PutStr("gen_ai.span.kind", "UNKNOWN")
	if withJobID {
		root.Attributes().PutStr("lk.job_id", "AJ_synthetic")
	}
	child := spans.AppendEmpty()
	child.SetTraceID(tid)
	child.SetSpanID([8]byte{2, 2, 2, 2, 2, 2, 2, 2})
	child.SetParentSpanID([8]byte{1, 1, 1, 1, 1, 1, 1, 1})
	child.SetName("agent_session")
	child.SetStartTimestamp(pcommon.NewTimestampFromTime(time.Unix(1700000001, 0)))
	child.SetEndTimestamp(pcommon.NewTimestampFromTime(time.Unix(1700000059, 0)))
	child.Attributes().PutStr("gen_ai.span.kind", "UNKNOWN")
	child.Attributes().PutStr("lk.job_id", "AJ_synthetic")
	return traces
}

// TestLiveKitJobRootIsAVoiceCallOnlyWithAttachments pins the Voice root mapping
// for LiveKit calls: only an untyped true root named job_entrypoint or
// agent_session with lk.job_id, and only with attachments enabled (default
// off = unchanged). An agent_session under job_entrypoint keeps its type.
func TestLiveKitJobRootIsAVoiceCallOnlyWithAttachments(t *testing.T) {
	previous := attachmentsEnabled
	t.Cleanup(func() { attachmentsEnabled = previous })
	types := func(traces ptrace.Traces) []string {
		rows, err := Convert(traces)
		if err != nil {
			t.Fatal(err)
		}
		out := make([]string, 0, len(rows))
		for _, row := range rows {
			out = append(out, row["observation_type"].(string))
		}
		return out
	}
	cases := []struct {
		name    string
		enabled bool
		root    string
		jobID   bool
		want    []string
	}{
		{"enabled job root", true, "job_entrypoint", true, []string{"conversation", "unknown"}},
		{"disabled is a no-op", false, "job_entrypoint", true, []string{"unknown", "unknown"}},
		{"other root name", true, "job_shutdown", true, []string{"unknown", "unknown"}},
		{"no lk.job_id", true, "job_entrypoint", false, []string{"unknown", "unknown"}},
	}
	for _, c := range cases {
		attachmentsEnabled = c.enabled
		if got := types(buildLiveKitJob(c.root, c.jobID)); !reflect.DeepEqual(got, c.want) {
			t.Errorf("%s: observation types %v want %v", c.name, got, c.want)
		}
	}
	// README Quick Start: no job_entrypoint, the parentless agent_session is
	// the call root; its children and a disabled flag are unchanged.
	quickStart := []struct {
		name    string
		enabled bool
		jobID   bool
		want    []string
	}{
		{"quick start root", true, true, []string{"conversation", "unknown"}},
		{"quick start disabled", false, true, []string{"unknown", "unknown"}},
		{"quick start no lk.job_id", true, false, []string{"unknown", "unknown"}},
	}
	for _, c := range quickStart {
		attachmentsEnabled = c.enabled
		if got := types(buildLiveKitQuickStart(c.jobID)); !reflect.DeepEqual(got, c.want) {
			t.Errorf("%s: observation types %v want %v", c.name, got, c.want)
		}
	}
	// A typed root keeps its type: the mapping only fills an untyped root.
	attachmentsEnabled = true
	typed := buildLiveKitJob("job_entrypoint", true)
	typed.ResourceSpans().At(0).ScopeSpans().At(0).Spans().At(0).Attributes().PutStr("gen_ai.span.kind", "AGENT")
	if got := types(typed); got[0] != "agent" {
		t.Errorf("typed root: observation type %q want agent", got[0])
	}
}

func testSignSimHeader(runID, secret string) string {
	id := runID
	if id == "" {
		id = simulationOriginValue
	}
	payload := signedHeaderPrefix + id
	mac := hmac.New(sha256.New, []byte(secret))
	mac.Write([]byte(payload))
	return payload + "." + hex.EncodeToString(mac.Sum(nil))[:signedHeaderHexLen]
}

func TestForwardedSimulationHeaderFailsClosedByDefault(t *testing.T) {
	t.Setenv(simulationHeaderSecretEnv, "")
	t.Setenv(simulationHeaderAllowUnsignedEnv, "")
	const user, sess = "public-endpoint-user", "public-endpoint-sess"

	traces := buildObserveSpanWith(user, true, "", false, sess, true)
	attrs := traces.ResourceSpans().At(0).ScopeSpans().At(0).Spans().At(0).Attributes()
	attrs.PutStr(headerAttrSimulation, "true")
	attrs.PutStr(headerAttrSimulationRunID, "spoofed-run")

	rows, ids, err := ConvertWithIdentities(context.Background(), traces, nil)
	if err != nil {
		t.Fatal(err)
	}
	gotAttrs := rows[0]["attrs_string"].(map[string]string)
	if _, marked := gotAttrs[resAttrSimulationOrigin]; marked {
		t.Fatalf("unsigned header must fail closed by default, got %q", gotAttrs[resAttrSimulationOrigin])
	}
	if len(ids.EndUsers()) != 1 || len(ids.Sessions()) != 1 {
		t.Fatalf("rejected unsigned header must not suppress identity rows: eu=%d sess=%d", len(ids.EndUsers()), len(ids.Sessions()))
	}
}

func TestForwardedSimulationHeaderPromotesMarkAndSkipsIdentity(t *testing.T) {
	t.Setenv(simulationHeaderSecretEnv, "")
	t.Setenv(simulationHeaderAllowUnsignedEnv, "true")
	const user, sess = "sim-endpoint-user", "sim-endpoint-sess"

	cases := []struct {
		name      string
		setAttrs  func(pcommon.Map)
		wantRunID string
	}{
		{
			name: "scalar string header",
			setAttrs: func(m pcommon.Map) {
				m.PutStr(headerAttrSimulation, "true")
				m.PutStr(headerAttrSimulationRunID, "run-scalar-1")
			},
			wantRunID: "run-scalar-1",
		},
		{
			name: "otel semconv slice header",
			setAttrs: func(m pcommon.Map) {
				sl := m.PutEmptySlice(headerAttrSimulation)
				sl.AppendEmpty().SetStr("true")
				rsl := m.PutEmptySlice(headerAttrSimulationRunID)
				rsl.AppendEmpty().SetStr("run-slice-2")
			},
			wantRunID: "run-slice-2",
		},
		{
			name: "hyphenated otel semconv header",
			setAttrs: func(m pcommon.Map) {
				sl := m.PutEmptySlice(headerAttrSimulationHyphen)
				sl.AppendEmpty().SetStr("true")
				rsl := m.PutEmptySlice(headerAttrSimulationRunIDHyphen)
				rsl.AppendEmpty().SetStr("run-hyphen-3")
			},
			wantRunID: "run-hyphen-3",
		},
		{
			name: "bool header",
			setAttrs: func(m pcommon.Map) {
				m.PutBool(headerAttrSimulation, true)
			},
			wantRunID: "",
		},
	}

	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			traces := buildObserveSpanWith(user, true, "", false, sess, true)
			tc.setAttrs(traces.ResourceSpans().At(0).ScopeSpans().At(0).Spans().At(0).Attributes())

			rows, ids, err := ConvertWithIdentities(context.Background(), traces, nil)
			if err != nil {
				t.Fatal(err)
			}
			if len(rows) != 1 {
				t.Fatalf("rows=%d want 1", len(rows))
			}
			attrs := rows[0]["attrs_string"].(map[string]string)
			if attrs[resAttrSimulationOrigin] != simulationOriginValue {
				t.Errorf("attrs_string[%q] = %q, want %q", resAttrSimulationOrigin, attrs[resAttrSimulationOrigin], simulationOriginValue)
			}
			if attrs[spanAttrSimulationRunID] != tc.wantRunID {
				t.Errorf("attrs_string[%q] = %q, want %q", spanAttrSimulationRunID, attrs[spanAttrSimulationRunID], tc.wantRunID)
			}
			if rows[0]["end_user_id"] != nil || rows[0]["trace_session_id"] != nil {
				t.Errorf("expected nil identity columns, got eu=%#v sess=%#v", rows[0]["end_user_id"], rows[0]["trace_session_id"])
			}
			if len(ids.EndUsers()) != 0 || len(ids.Sessions()) != 0 {
				t.Errorf("expected zero identity rows, got eu=%d sess=%d", len(ids.EndUsers()), len(ids.Sessions()))
			}
		})
	}
}

func TestForwardedSimulationHeaderHMACRejectsSpoofing(t *testing.T) {
	const secret = "test-sim-signing-secret"
	const user, sess = "real-prod-user", "real-prod-sess"
	t.Setenv(simulationHeaderSecretEnv, secret)
	t.Setenv(simulationHeaderAllowUnsignedEnv, "")

	// Spoofed unsigned header must be ignored when secret is configured.
	spoofed := buildObserveSpanWith(user, true, "", false, sess, true)
	spoofed.ResourceSpans().At(0).ScopeSpans().At(0).Spans().At(0).Attributes().PutStr(headerAttrSimulation, "true")
	rows, ids, err := ConvertWithIdentities(context.Background(), spoofed, nil)
	if err != nil {
		t.Fatal(err)
	}
	attrs := rows[0]["attrs_string"].(map[string]string)
	if _, marked := attrs[resAttrSimulationOrigin]; marked {
		t.Fatalf("spoofed header must not promote %q", resAttrSimulationOrigin)
	}
	if len(ids.EndUsers()) != 1 || len(ids.Sessions()) != 1 {
		t.Fatalf("spoofed header must not skip identity rows: eu=%d sess=%d", len(ids.EndUsers()), len(ids.Sessions()))
	}

	// Valid HMAC-signed slice header must be accepted and populate run_id from signed token.
	signed := buildObserveSpanWith(user, true, "", false, sess, true)
	sl := signed.ResourceSpans().At(0).ScopeSpans().At(0).Spans().At(0).Attributes().PutEmptySlice(headerAttrSimulation)
	sl.AppendEmpty().SetStr(testSignSimHeader("run-hmac-42", secret))
	rows, ids, err = ConvertWithIdentities(context.Background(), signed, nil)
	if err != nil {
		t.Fatal(err)
	}
	attrs = rows[0]["attrs_string"].(map[string]string)
	if attrs[resAttrSimulationOrigin] != simulationOriginValue {
		t.Fatalf("signed header failed to promote %q", resAttrSimulationOrigin)
	}
	if attrs[spanAttrSimulationRunID] != "run-hmac-42" {
		t.Fatalf("attrs_string[%q] = %q, want run-hmac-42", spanAttrSimulationRunID, attrs[spanAttrSimulationRunID])
	}
	if len(ids.EndUsers()) != 0 || len(ids.Sessions()) != 0 {
		t.Fatalf("signed header must suppress identity rows: eu=%d sess=%d", len(ids.EndUsers()), len(ids.Sessions()))
	}

	// Signed token without run_id must NOT fall back to unsigned X-FI-Simulation-Run-Id.
	signedNoRun := buildObserveSpanWith(user, true, "", false, sess, true)
	noRunAttrs := signedNoRun.ResourceSpans().At(0).ScopeSpans().At(0).Spans().At(0).Attributes()
	noRunAttrs.PutStr(headerAttrSimulation, testSignSimHeader("", secret))
	noRunAttrs.PutStr(headerAttrSimulationRunID, "forged-run-id")
	rows, _, err = ConvertWithIdentities(context.Background(), signedNoRun, nil)
	if err != nil {
		t.Fatal(err)
	}
	attrs = rows[0]["attrs_string"].(map[string]string)
	if attrs[resAttrSimulationOrigin] != simulationOriginValue {
		t.Fatalf("signed origin-only header failed to promote %q", resAttrSimulationOrigin)
	}
	if got := attrs[spanAttrSimulationRunID]; got != "" {
		t.Fatalf("signed mode must ignore unsigned run-id header, got %q", got)
	}
}

func TestForwardedSimulationHeaderPropagatesAcrossTraceSpansInBatch(t *testing.T) {
	const secret = "test-batch-sim-secret"
	t.Setenv(simulationHeaderSecretEnv, secret)
	t.Setenv(simulationHeaderAllowUnsignedEnv, "")

	traces := ptrace.NewTraces()
	rs := traces.ResourceSpans().AppendEmpty()
	rs.Resource().Attributes().PutStr("fi.project_id", stampProject)
	rs.Resource().Attributes().PutStr("fi.org_id", stampOrg)
	rs.Resource().Attributes().PutStr("project_type", "observe")
	ss := rs.ScopeSpans().AppendEmpty().Spans()

	simTraceID := pcommon.TraceID([16]byte{1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12, 13, 14, 15, 16})
	prodTraceID := pcommon.TraceID([16]byte{16, 15, 14, 13, 12, 11, 10, 9, 8, 7, 6, 5, 4, 3, 2, 1})

	// Simulated HTTP SERVER root span carries signed hyphenated header, no user/session.
	httpRoot := ss.AppendEmpty()
	httpRoot.SetTraceID(simTraceID)
	httpRoot.SetSpanID(pcommon.SpanID([8]byte{1, 0, 0, 0, 0, 0, 0, 1}))
	httpRoot.SetName("POST /chat")
	httpRoot.Attributes().PutStr(headerAttrSimulationHyphen, testSignSimHeader("run-multi-1", secret))

	// Child LLM span inside route handler carries user.id + session.id, NO HTTP header.
	llmChild := ss.AppendEmpty()
	llmChild.SetTraceID(simTraceID)
	llmChild.SetParentSpanID(pcommon.SpanID([8]byte{1, 0, 0, 0, 0, 0, 0, 1}))
	llmChild.SetSpanID(pcommon.SpanID([8]byte{1, 0, 0, 0, 0, 0, 0, 2}))
	llmChild.SetName("llm.chat")
	llmChild.Attributes().PutStr(attrUserID, "sim-child-user")
	llmChild.Attributes().PutStr(attrSessionID, "sim-child-sess")

	// Unrelated production trace in the same batch must keep its identity.
	prodSpan := ss.AppendEmpty()
	prodSpan.SetTraceID(prodTraceID)
	prodSpan.SetSpanID(pcommon.SpanID([8]byte{2, 0, 0, 0, 0, 0, 0, 1}))
	prodSpan.SetName("POST /prod")
	prodSpan.Attributes().PutStr(attrUserID, "prod-user")
	prodSpan.Attributes().PutStr(attrSessionID, "prod-sess")

	rows, ids, err := ConvertWithIdentities(context.Background(), traces, nil)
	if err != nil {
		t.Fatal(err)
	}
	if len(rows) != 3 {
		t.Fatalf("rows=%d want 3", len(rows))
	}
	// Both root and child of sim trace must carry promoted marks and nil identity.
	for _, idx := range []int{0, 1} {
		attrs := rows[idx]["attrs_string"].(map[string]string)
		if attrs[resAttrSimulationOrigin] != simulationOriginValue {
			t.Errorf("row %d missing promoted %q", idx, resAttrSimulationOrigin)
		}
		if attrs[spanAttrSimulationRunID] != "run-multi-1" {
			t.Errorf("row %d run_id = %q, want run-multi-1", idx, attrs[spanAttrSimulationRunID])
		}
		if rows[idx]["end_user_id"] != nil || rows[idx]["trace_session_id"] != nil {
			t.Errorf("row %d leaked identity columns: eu=%#v sess=%#v", idx, rows[idx]["end_user_id"], rows[idx]["trace_session_id"])
		}
	}
	// Production trace must remain unmarked and retain its identity.
	prodAttrs := rows[2]["attrs_string"].(map[string]string)
	if _, marked := prodAttrs[resAttrSimulationOrigin]; marked {
		t.Fatalf("production span unexpectedly marked simulated")
	}
	if len(ids.EndUsers()) != 1 || len(ids.Sessions()) != 1 {
		t.Fatalf("expected exactly 1 production user & session, got eu=%d sess=%d", len(ids.EndUsers()), len(ids.Sessions()))
	}
	wantProdEU := detid.EndUserID(stampProject, stampOrg, "prod-user", "").String()
	if ids.EndUsers()[0].EndUserID != wantProdEU {
		t.Fatalf("unexpected end user id: got %s want %s", ids.EndUsers()[0].EndUserID, wantProdEU)
	}
}

func TestSimulatorCallExecutionIDSkipsIdentity(t *testing.T) {
	const user, sess = "voice-sim-user", "voice-sim-sess"
	traces := buildObserveSpanWith(user, true, "", false, sess, true)
	traces.ResourceSpans().At(0).ScopeSpans().At(0).Spans().At(0).Attributes().PutStr(spanAttrSimulationCallID, "call-exec-123")

	rows, ids, err := ConvertWithIdentities(context.Background(), traces, nil)
	if err != nil {
		t.Fatal(err)
	}
	if rows[0]["end_user_id"] != nil || rows[0]["trace_session_id"] != nil {
		t.Fatalf("expected nil identity columns, got eu=%#v sess=%#v", rows[0]["end_user_id"], rows[0]["trace_session_id"])
	}
	if len(ids.EndUsers()) != 0 || len(ids.Sessions()) != 0 {
		t.Fatalf("expected zero identity rows, got eu=%d sess=%d", len(ids.EndUsers()), len(ids.Sessions()))
	}
}

// sentTags is a row's tags as they are sent. They must be a JSON array:
// TrajectDB drops tags sent as text.
func sentTags(t *testing.T, row map[string]any) string {
	t.Helper()
	var buf bytes.Buffer
	enc := json.NewEncoder(&buf)
	enc.SetEscapeHTML(false)
	if err := enc.Encode(row["tags"]); err != nil {
		t.Fatal(err)
	}
	b := bytes.TrimRight(buf.Bytes(), "\n")
	var tags []string
	if err := json.Unmarshal(b, &tags); err != nil || tags == nil {
		t.Fatalf("tags = %s, want a JSON array of strings", b)
	}
	return string(b)
}

func TestConvertTagTagsToTagsColumn(t *testing.T) {
	t.Run("absent defaults to empty JSON array", func(t *testing.T) {
		rows, err := Convert(buildOTLPSpan())
		if err != nil {
			t.Fatal(err)
		}
		if got := sentTags(t, rows[0]); got != "[]" {
			t.Fatalf("tags = %#v, want %q", got, "[]")
		}
	})

	t.Run("json encoded string array", func(t *testing.T) {
		traces := buildOTLPSpan()
		traces.ResourceSpans().At(0).ScopeSpans().At(0).Spans().At(0).Attributes().PutStr(
			"tag.tags", `["prod","canary","team:core"]`,
		)
		rows, err := Convert(traces)
		if err != nil {
			t.Fatal(err)
		}
		const want = `["prod","canary","team:core"]`
		if got := sentTags(t, rows[0]); got != want {
			t.Fatalf("tags = %#v, want %q", got, want)
		}
	})

	t.Run("native OTLP slice array", func(t *testing.T) {
		traces := buildOTLPSpan()
		slice := traces.ResourceSpans().At(0).ScopeSpans().At(0).Spans().At(0).Attributes().PutEmptySlice("tag.tags")
		slice.AppendEmpty().SetStr("alpha")
		slice.AppendEmpty().SetStr("beta")
		slice.AppendEmpty().SetInt(7)
		rows, err := Convert(traces)
		if err != nil {
			t.Fatal(err)
		}
		const want = `["alpha","beta","7"]`
		if got := sentTags(t, rows[0]); got != want {
			t.Fatalf("tags = %#v, want %q", got, want)
		}
	})

	t.Run("json array with mixed scalar values and nulls", func(t *testing.T) {
		traces := buildOTLPSpan()
		traces.ResourceSpans().At(0).ScopeSpans().At(0).Spans().At(0).Attributes().PutStr(
			"tag.tags", `["env", 42, true, null, ""]`,
		)
		rows, err := Convert(traces)
		if err != nil {
			t.Fatal(err)
		}
		const want = `["env","42","true"]`
		if got := sentTags(t, rows[0]); got != want {
			t.Fatalf("tags = %#v, want %q", got, want)
		}
	})

	t.Run("wrapped json object values array", func(t *testing.T) {
		traces := buildOTLPSpan()
		traces.ResourceSpans().At(0).ScopeSpans().At(0).Spans().At(0).Attributes().PutStr(
			"tag.tags", `{"values":["prod","canary","team:core"]}`,
		)
		rows, err := Convert(traces)
		if err != nil {
			t.Fatal(err)
		}
		const want = `["prod","canary","team:core"]`
		if got := sentTags(t, rows[0]); got != want {
			t.Fatalf("tags = %#v, want %q", got, want)
		}
		if got := rows[0]["attrs_string"].(map[string]string)[TagsMark]; got != want {
			t.Fatalf("fi.tags = %#v, want %q", got, want)
		}
	})

	t.Run("wrapped json object with mixed items nulls empties and objects", func(t *testing.T) {
		traces := buildOTLPSpan()
		traces.ResourceSpans().At(0).ScopeSpans().At(0).Spans().At(0).Attributes().PutStr(
			"tag.tags", `{"values":["env", 42, true, null, "", {"name":"red","color":"#EF4444"}, {"name":""}, "50%_<x>&"]}`,
		)
		rows, err := Convert(traces)
		if err != nil {
			t.Fatal(err)
		}
		const want = `["env","42","true","red","50%_<x>&"]`
		if got := sentTags(t, rows[0]); got != want {
			t.Fatalf("tags = %#v, want %q", got, want)
		}
		if got := rows[0]["attrs_string"].(map[string]string)[TagsMark]; got != want {
			t.Fatalf("fi.tags = %#v, want %q", got, want)
		}
	})

	t.Run("native OTLP map with values slice", func(t *testing.T) {
		traces := buildOTLPSpan()
		wrapped := traces.ResourceSpans().At(0).ScopeSpans().At(0).Spans().At(0).Attributes().PutEmptyMap("tag.tags")
		slice := wrapped.PutEmptySlice("values")
		slice.AppendEmpty().SetStr("env")
		slice.AppendEmpty().SetInt(42)
		slice.AppendEmpty().SetBool(true)
		slice.AppendEmpty() // ValueTypeEmpty (null)
		slice.AppendEmpty().SetStr("")
		named := slice.AppendEmpty().SetEmptyMap()
		named.PutStr("name", "red")
		named.PutStr("color", "#EF4444")
		blankNamed := slice.AppendEmpty().SetEmptyMap()
		blankNamed.PutStr("name", "")
		slice.AppendEmpty().SetStr("50%_<x>&")

		rows, err := Convert(traces)
		if err != nil {
			t.Fatal(err)
		}
		const want = `["env","42","true","red","50%_<x>&"]`
		if got := sentTags(t, rows[0]); got != want {
			t.Fatalf("tags = %#v, want %q", got, want)
		}
		if got := rows[0]["attrs_string"].(map[string]string)[TagsMark]; got != want {
			t.Fatalf("fi.tags = %#v, want %q", got, want)
		}
	})

	t.Run("wrapped json object with OTel AnyValue elements", func(t *testing.T) {
		traces := buildOTLPSpan()
		traces.ResourceSpans().At(0).ScopeSpans().At(0).Spans().At(0).Attributes().PutStr(
			"tag.tags",
			`{"values":[{"string_value":"prod"},{"stringValue":"canary"},{"string_value":""},{"stringValue":null},{"int_value":42},{"intValue":"7"},{"int_value":0},{"double_value":3.5},{"doubleValue":0.25},{"bool_value":true},{"boolValue":false},{"name":"red","color":"#EF4444"},{"string_value":"50%_<x>&"}]}`,
		)
		rows, err := Convert(traces)
		if err != nil {
			t.Fatal(err)
		}
		const want = `["prod","canary","42","7","0","3.5","0.25","true","false","red","50%_<x>&"]`
		if got := sentTags(t, rows[0]); got != want {
			t.Fatalf("tags = %#v, want %q", got, want)
		}
		if got := rows[0]["attrs_string"].(map[string]string)[TagsMark]; got != want {
			t.Fatalf("fi.tags = %#v, want %q", got, want)
		}
	})

	t.Run("native OTLP map with OTel AnyValue elements", func(t *testing.T) {
		traces := buildOTLPSpan()
		slice := traces.ResourceSpans().At(0).ScopeSpans().At(0).Spans().At(0).Attributes().
			PutEmptyMap("tag.tags").PutEmptySlice("values")
		slice.AppendEmpty().SetEmptyMap().PutStr("string_value", "prod")
		slice.AppendEmpty().SetEmptyMap().PutStr("stringValue", "canary")
		slice.AppendEmpty().SetEmptyMap().PutStr("string_value", "")
		slice.AppendEmpty().SetEmptyMap().PutEmpty("stringValue")
		slice.AppendEmpty().SetEmptyMap().PutInt("int_value", 42)
		slice.AppendEmpty().SetEmptyMap().PutStr("intValue", "7")
		slice.AppendEmpty().SetEmptyMap().PutInt("int_value", 0)
		slice.AppendEmpty().SetEmptyMap().PutDouble("double_value", 3.5)
		slice.AppendEmpty().SetEmptyMap().PutDouble("doubleValue", 0.25)
		slice.AppendEmpty().SetEmptyMap().PutBool("bool_value", true)
		slice.AppendEmpty().SetEmptyMap().PutBool("boolValue", false)
		named := slice.AppendEmpty().SetEmptyMap()
		named.PutStr("name", "red")
		named.PutStr("color", "#EF4444")
		slice.AppendEmpty().SetEmptyMap().PutStr("string_value", "50%_<x>&")

		rows, err := Convert(traces)
		if err != nil {
			t.Fatal(err)
		}
		const want = `["prod","canary","42","7","0","3.5","0.25","true","false","red","50%_<x>&"]`
		if got := sentTags(t, rows[0]); got != want {
			t.Fatalf("tags = %#v, want %q", got, want)
		}
		if got := rows[0]["attrs_string"].(map[string]string)[TagsMark]; got != want {
			t.Fatalf("fi.tags = %#v, want %q", got, want)
		}
	})

	t.Run("multi-key object with AnyValue key is not unwrapped", func(t *testing.T) {
		traces := buildOTLPSpan()
		traces.ResourceSpans().At(0).ScopeSpans().At(0).Spans().At(0).Attributes().PutStr(
			"tag.tags", `{"values":[{"string_value":"prod","extra":1}]}`,
		)
		rows, err := Convert(traces)
		if err != nil {
			t.Fatal(err)
		}
		const want = `["{\"extra\":1,\"string_value\":\"prod\"}"]`
		if got := sentTags(t, rows[0]); got != want {
			t.Fatalf("tags = %#v, want %q", got, want)
		}
		if got := rows[0]["attrs_string"].(map[string]string)[TagsMark]; got != want {
			t.Fatalf("fi.tags = %#v, want %q", got, want)
		}
	})

	t.Run("wrapped and unwrapped encodings match identically", func(t *testing.T) {
		const want = `["prod","50%_<x>&","a,\"b\""]`
		variants := []struct {
			name string
			set  func(pcommon.Map)
		}{
			{
				name: "json array",
				set:  func(m pcommon.Map) { m.PutStr("tag.tags", want) },
			},
			{
				name: "native slice",
				set: func(m pcommon.Map) {
					s := m.PutEmptySlice("tag.tags")
					s.AppendEmpty().SetStr("prod")
					s.AppendEmpty().SetStr("50%_<x>&")
					s.AppendEmpty().SetStr(`a,"b"`)
				},
			},
			{
				name: "json wrapped values",
				set:  func(m pcommon.Map) { m.PutStr("tag.tags", `{"values":`+want+`}`) },
			},
			{
				name: "native map wrapped values",
				set: func(m pcommon.Map) {
					s := m.PutEmptyMap("tag.tags").PutEmptySlice("values")
					s.AppendEmpty().SetStr("prod")
					s.AppendEmpty().SetStr("50%_<x>&")
					s.AppendEmpty().SetStr(`a,"b"`)
				},
			},
			{
				name: "json wrapped AnyValue elements",
				set: func(m pcommon.Map) {
					m.PutStr("tag.tags", `{"values":[{"string_value":"prod"},{"stringValue":"50%_<x>&"},{"string_value":"a,\"b\""}]}`)
				},
			},
			{
				name: "native map wrapped AnyValue elements",
				set: func(m pcommon.Map) {
					s := m.PutEmptyMap("tag.tags").PutEmptySlice("values")
					s.AppendEmpty().SetEmptyMap().PutStr("string_value", "prod")
					s.AppendEmpty().SetEmptyMap().PutStr("stringValue", "50%_<x>&")
					s.AppendEmpty().SetEmptyMap().PutStr("string_value", `a,"b"`)
				},
			},
		}
		for _, v := range variants {
			t.Run(v.name, func(t *testing.T) {
				traces := buildOTLPSpan()
				v.set(traces.ResourceSpans().At(0).ScopeSpans().At(0).Spans().At(0).Attributes())
				rows, err := Convert(traces)
				if err != nil {
					t.Fatal(err)
				}
				if got := sentTags(t, rows[0]); got != want {
					t.Fatalf("tags = %#v, want %q", got, want)
				}
				if got := rows[0]["attrs_string"].(map[string]string)[TagsMark]; got != want {
					t.Fatalf("fi.tags = %#v, want %q", got, want)
				}
			})
		}
	})

	t.Run("empty and malformed encodings stay empty array", func(t *testing.T) {
		for _, tc := range []struct {
			name string
			set  func(pcommon.Map)
			want string
		}{
			{
				name: "empty json array",
				set:  func(m pcommon.Map) { m.PutStr("tag.tags", "[]") },
				want: "[]",
			},
			{
				name: "empty slice",
				set:  func(m pcommon.Map) { m.PutEmptySlice("tag.tags") },
				want: "[]",
			},
			{
				name: "plain single tag string",
				set:  func(m pcommon.Map) { m.PutStr("tag.tags", "smoke-tag") },
				want: `["smoke-tag"]`,
			},
			{
				name: "malformed json array",
				set:  func(m pcommon.Map) { m.PutStr("tag.tags", `["unterminated`) },
				want: "[]",
			},
			{
				name: "json object ignored",
				set:  func(m pcommon.Map) { m.PutStr("tag.tags", `{"k":"v"}`) },
				want: "[]",
			},
			{
				name: "wrapped empty json values",
				set:  func(m pcommon.Map) { m.PutStr("tag.tags", `{"values":[]}`) },
				want: "[]",
			},
			{
				name: "wrapped json values all blank or null",
				set:  func(m pcommon.Map) { m.PutStr("tag.tags", `{"values":["",null]}`) },
				want: "[]",
			},
			{
				name: "wrapped json values null",
				set:  func(m pcommon.Map) { m.PutStr("tag.tags", `{"values":null}`) },
				want: "[]",
			},
			{
				name: "wrapped json values string",
				set:  func(m pcommon.Map) { m.PutStr("tag.tags", `{"values":"not-a-list"}`) },
				want: "[]",
			},
			{
				name: "wrapped json values uppercase key ignored",
				set:  func(m pcommon.Map) { m.PutStr("tag.tags", `{"VALUES":["prod"]}`) },
				want: "[]",
			},
			{
				name: "malformed wrapped json object",
				set:  func(m pcommon.Map) { m.PutStr("tag.tags", `{"values":["unterminated`) },
				want: "[]",
			},
			{
				name: "native map empty values slice",
				set:  func(m pcommon.Map) { m.PutEmptyMap("tag.tags").PutEmptySlice("values") },
				want: "[]",
			},
			{
				name: "native map values all blank or empty",
				set: func(m pcommon.Map) {
					s := m.PutEmptyMap("tag.tags").PutEmptySlice("values")
					s.AppendEmpty().SetStr("")
					s.AppendEmpty()
				},
				want: "[]",
			},
			{
				name: "native map without values key",
				set:  func(m pcommon.Map) { m.PutEmptyMap("tag.tags").PutStr("k", "v") },
				want: "[]",
			},
			{
				name: "native map with non-slice values",
				set:  func(m pcommon.Map) { m.PutEmptyMap("tag.tags").PutStr("values", "not-a-list") },
				want: "[]",
			},
		} {
			t.Run(tc.name, func(t *testing.T) {
				traces := buildOTLPSpan()
				tc.set(traces.ResourceSpans().At(0).ScopeSpans().At(0).Spans().At(0).Attributes())
				rows, err := Convert(traces)
				if err != nil {
					t.Fatal(err)
				}
				if got := sentTags(t, rows[0]); got != tc.want {
					t.Fatalf("tags = %#v, want %q", got, tc.want)
				}
				if got := rows[0]["attrs_string"].(map[string]string)[TagsMark]; got != tc.want {
					t.Fatalf("fi.tags = %#v, want %q", got, tc.want)
				}
			})
		}
	})
}

func TestConvertWrappedTagTagsPropagatesToCuratedTrace(t *testing.T) {
	projectID := "11111111-1111-4111-8111-111111111111"
	traces := buildOTLPSpan()
	rs := traces.ResourceSpans().At(0)
	rs.Resource().Attributes().PutStr("fi.project_id", projectID)
	ss := rs.ScopeSpans().At(0)
	root := ss.Spans().At(0)
	rootSlice := root.Attributes().PutEmptyMap("tag.tags").PutEmptySlice("values")
	rootSlice.AppendEmpty().SetStr("prod")
	rootSlice.AppendEmpty().SetStr("")
	rootSlice.AppendEmpty().SetStr("canary")

	child := ss.Spans().AppendEmpty()
	child.SetTraceID(root.TraceID())
	child.SetSpanID([8]byte{0, 0, 0, 0, 0, 0, 0, 2})
	child.SetParentSpanID(root.SpanID())
	child.SetName("child-span")
	child.SetStartTimestamp(root.StartTimestamp())
	child.SetEndTimestamp(root.EndTimestamp())
	child.Attributes().PutStr("tag.tags", `{"values":["canary",null,"team:core"]}`)

	rows, ids, err := ConvertWithIdentities(context.Background(), traces, nil)
	if err != nil {
		t.Fatal(err)
	}
	if got := sentTags(t, rows[0]); got != `["prod","canary"]` {
		t.Fatalf("root spans.tags = %#v, want %q", got, `["prod","canary"]`)
	}
	if got := rows[0]["attrs_string"].(map[string]string)[TagsMark]; got != `["prod","canary"]` {
		t.Fatalf("root fi.tags = %#v, want %q", got, `["prod","canary"]`)
	}
	if got := sentTags(t, rows[1]); got != `["canary","team:core"]` {
		t.Fatalf("child spans.tags = %#v, want %q", got, `["canary","team:core"]`)
	}
	if got := rows[1]["attrs_string"].(map[string]string)[TagsMark]; got != `["canary","team:core"]` {
		t.Fatalf("child fi.tags = %#v, want %q", got, `["canary","team:core"]`)
	}
	if len(ids.Traces()) != 1 {
		t.Fatalf("expected 1 curated trace, got %d", len(ids.Traces()))
	}
	const wantTraceTags = `["prod","canary","team:core"]`
	if got := ids.Traces()[0].Tags; got != wantTraceTags {
		t.Fatalf("curated trace tags = %#v, want %q", got, wantTraceTags)
	}
}

func TestConvertTagTagsPropagatesToCuratedTrace(t *testing.T) {
	projectID := "11111111-1111-4111-8111-111111111111"
	traces := buildOTLPSpan()
	rs := traces.ResourceSpans().At(0)
	rs.Resource().Attributes().PutStr("fi.project_id", projectID)
	ss := rs.ScopeSpans().At(0)
	root := ss.Spans().At(0)
	root.Attributes().PutStr("tag.tags", `["prod","canary"]`)

	// Add a child span with an additional tag and a duplicate tag.
	child := ss.Spans().AppendEmpty()
	child.SetTraceID(root.TraceID())
	child.SetSpanID([8]byte{0, 0, 0, 0, 0, 0, 0, 2})
	child.SetParentSpanID(root.SpanID())
	child.SetName("child-span")
	child.SetStartTimestamp(root.StartTimestamp())
	child.SetEndTimestamp(root.EndTimestamp())
	child.Attributes().PutStr("tag.tags", `["canary","team:core"]`)

	rows, ids, err := ConvertWithIdentities(context.Background(), traces, nil)
	if err != nil {
		t.Fatal(err)
	}
	if got := sentTags(t, rows[0]); got != `["prod","canary"]` {
		t.Fatalf("root spans.tags = %#v, want %q", got, `["prod","canary"]`)
	}
	if got := sentTags(t, rows[1]); got != `["canary","team:core"]` {
		t.Fatalf("child spans.tags = %#v, want %q", got, `["canary","team:core"]`)
	}
	if len(ids.Traces()) != 1 {
		t.Fatalf("expected 1 curated trace, got %d", len(ids.Traces()))
	}
	const wantTraceTags = `["prod","canary","team:core"]`
	if got := ids.Traces()[0].Tags; got != wantTraceTags {
		t.Fatalf("curated trace tags = %#v, want %q", got, wantTraceTags)
	}
}
