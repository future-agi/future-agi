package auth

import (
	"bytes"
	"context"
	"encoding/json"
	"fmt"
	"log/slog"
	"math"
	"reflect"
	"strings"
	"testing"

	"go.opentelemetry.io/collector/pdata/pcommon"
	"go.opentelemetry.io/collector/pdata/ptrace"
)

func TestParseEvalTagsValueSDKJSON(t *testing.T) {
	raw := `[
		{
			"eval_name": "factual_accuracy",
			"custom_eval_name": "fact-check",
			"type": "OBSERVATION_SPAN_TYPE",
			"value": "LLM",
			"mapping": {"input": "input.value", "output": "output.value", "context": null},
			"model": "turing_flash"
		},
		{
			"eval_name": "groundedness",
			"custom_eval_name": "ground-check",
			"mapping": "{\"input\":\"input.value\"}",
			"value": 1e400
		}
	]`
	tags, skipped := parseEvalTagsValue(pcommon.NewValueStr(raw))
	if skipped != 0 {
		t.Fatalf("skipped = %d, want 0", skipped)
	}
	if len(tags) != 2 {
		t.Fatalf("len(tags) = %d, want 2", len(tags))
	}

	first := tags[0]
	if first.EvalName != "factual_accuracy" || first.CustomEvalName != "fact-check" {
		t.Errorf("first names = (%q, %q), want (factual_accuracy, fact-check)", first.EvalName, first.CustomEvalName)
	}
	if first.Model == nil || *first.Model != "turing_flash" {
		t.Errorf("first.Model = %v, want turing_flash", first.Model)
	}
	wantMapping0 := map[string]any{"input": "input.value", "output": "output.value", "context": nil}
	if !reflect.DeepEqual(first.Mapping, wantMapping0) {
		t.Errorf("first.Mapping = %#v, want %#v", first.Mapping, wantMapping0)
	}
	if first.Type != "OBSERVATION_SPAN_TYPE" || first.Value != "LLM" {
		t.Errorf("first type/value = (%#v, %#v), want (OBSERVATION_SPAN_TYPE, LLM)", first.Type, first.Value)
	}

	second := tags[1]
	if second.EvalName != "groundedness" || second.CustomEvalName != "ground-check" {
		t.Errorf("second names = (%q, %q), want (groundedness, ground-check)", second.EvalName, second.CustomEvalName)
	}
	if second.Model != nil {
		t.Errorf("second.Model = %v, want nil", second.Model)
	}
	wantMapping1 := map[string]any{"input": "input.value"}
	if !reflect.DeepEqual(second.Mapping, wantMapping1) {
		t.Errorf("second.Mapping = %#v, want %#v", second.Mapping, wantMapping1)
	}
	if second.Type != nil || second.Value != nil {
		t.Errorf("second type/value = (%#v, %#v), want (nil, nil)", second.Type, second.Value)
	}
}

func TestParseEvalTagsValueStructuredOTLPSlice(t *testing.T) {
	v := pcommon.NewValueSlice()
	s := v.Slice()

	e0 := s.AppendEmpty().SetEmptyMap()
	e0.PutStr("eval_name", "factual_accuracy")
	e0.PutStr("custom_eval_name", "slice-eval-1")
	e0.PutStr("type", "OBSERVATION_SPAN_TYPE")
	e0.PutDouble("value", math.NaN())
	e0.PutStr("model", "turing_small")
	m0 := e0.PutEmptyMap("mapping")
	m0.PutStr("input", "input.value")
	m0.PutEmpty("optional")

	e1 := s.AppendEmpty().SetEmptyMap()
	e1.PutStr("eval_name", "groundedness")
	e1.PutStr("custom_eval_name", "slice-eval-2")
	e1.PutStr("type", "OBSERVATION_SPAN_TYPE")
	e1.PutDouble("value", math.Inf(1))

	tags, skipped := parseEvalTagsValue(v)
	if skipped != 0 || len(tags) != 2 {
		t.Fatalf("got %d tags, skipped %d; want 2 tags, 0 skipped", len(tags), skipped)
	}
	if tags[0].Value != nil || tags[1].Value != nil {
		t.Errorf("non-finite OTLP double values were not sanitized to nil: %#v, %#v", tags[0].Value, tags[1].Value)
	}
	if tags[0].Model == nil || *tags[0].Model != "turing_small" {
		t.Errorf("tags[0].Model = %v, want turing_small", tags[0].Model)
	}
	wantMapping := map[string]any{"input": "input.value", "optional": nil}
	if !reflect.DeepEqual(tags[0].Mapping, wantMapping) {
		t.Errorf("tags[0].Mapping = %#v, want %#v", tags[0].Mapping, wantMapping)
	}
	if tags[1].Mapping != nil {
		t.Errorf("tags[1].Mapping = %#v, want nil", tags[1].Mapping)
	}
}

func TestParseEvalTagsValueEmptyAndAbsent(t *testing.T) {
	cases := []struct {
		name string
		val  pcommon.Value
	}{
		{"empty_value", pcommon.NewValueEmpty()},
		{"empty_string", pcommon.NewValueStr("")},
		{"whitespace_string", pcommon.NewValueStr("   \t\n  ")},
		{"empty_json_array", pcommon.NewValueStr("[]")},
		{"spaced_json_array", pcommon.NewValueStr("[ ]")},
		{"json_null", pcommon.NewValueStr("null")},
		{"empty_slice", pcommon.NewValueSlice()},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			tags, skipped := parseEvalTagsValue(tc.val)
			if len(tags) != 0 || skipped != 0 {
				t.Fatalf("parseEvalTagsValue(%s) = (%d tags, %d skipped), want (0, 0)", tc.name, len(tags), skipped)
			}
		})
	}
}

func TestParseEvalTagsValueMalformedAndInvalidMappings(t *testing.T) {
	overlongName := strings.Repeat("a", maxCustomEvalNameRunes+1)
	overlongTpl := strings.Repeat("t", maxEvalTemplateNameRunes+1)
	overlongModel := strings.Repeat("m", maxCustomEvalModelRunes+1)

	mapVal := pcommon.NewValueMap()
	mapVal.Map().PutStr("eval_name", "factual_accuracy")

	bytesVal := pcommon.NewValueBytes()
	bytesVal.Bytes().FromRaw([]byte("[]"))

	cases := []struct {
		name string
		val  pcommon.Value
	}{
		{"invalid_json", pcommon.NewValueStr("{not-json")},
		{"trailing_tokens", pcommon.NewValueStr(`[] {}`)},
		{"json_object", pcommon.NewValueStr(`{"eval_name":"factual_accuracy"}`)},
		{"json_number", pcommon.NewValueStr(`123`)},
		{"json_bool", pcommon.NewValueStr(`true`)},
		{"json_string", pcommon.NewValueStr(`"factual_accuracy"`)},
		{"int_attr", pcommon.NewValueInt(42)},
		{"bool_attr", pcommon.NewValueBool(true)},
		{"double_attr", pcommon.NewValueDouble(3.14)},
		{"map_attr", mapVal},
		{"bytes_attr", bytesVal},
		{"non_object_entry", pcommon.NewValueStr(`["not-an-object"]`)},
		{"null_entry", pcommon.NewValueStr(`[null]`)},
		{"missing_eval_name", pcommon.NewValueStr(`[{"custom_eval_name":"c"}]`)},
		{"empty_eval_name", pcommon.NewValueStr(`[{"eval_name":"","custom_eval_name":"c"}]`)},
		{"non_string_eval_name", pcommon.NewValueStr(`[{"eval_name":123,"custom_eval_name":"c"}]`)},
		{"overlong_eval_name", pcommon.NewValueStr(fmt.Sprintf(`[{"eval_name":%q,"custom_eval_name":"c"}]`, overlongTpl))},
		{"nul_eval_name", pcommon.NewValueStr(`[{"eval_name":"bad\u0000name","custom_eval_name":"c"}]`)},
		{"missing_custom_eval_name", pcommon.NewValueStr(`[{"eval_name":"t"}]`)},
		{"empty_custom_eval_name", pcommon.NewValueStr(`[{"eval_name":"t","custom_eval_name":""}]`)},
		{"non_string_custom_eval_name", pcommon.NewValueStr(`[{"eval_name":"t","custom_eval_name":99}]`)},
		{"overlong_custom_eval_name", pcommon.NewValueStr(fmt.Sprintf(`[{"eval_name":"t","custom_eval_name":%q}]`, overlongName))},
		{"nul_custom_eval_name", pcommon.NewValueStr(`[{"eval_name":"t","custom_eval_name":"bad\u0000cfg"}]`)},
		{"non_string_model", pcommon.NewValueStr(`[{"eval_name":"t","custom_eval_name":"c","model":123}]`)},
		{"overlong_model", pcommon.NewValueStr(fmt.Sprintf(`[{"eval_name":"t","custom_eval_name":"c","model":%q}]`, overlongModel))},
		{"nul_model", pcommon.NewValueStr(`[{"eval_name":"t","custom_eval_name":"c","model":"m\u00001"}]`)},
		{"list_mapping", pcommon.NewValueStr(`[{"eval_name":"t","custom_eval_name":"c","mapping":["input","output"]}]`)},
		{"object_mapping_value", pcommon.NewValueStr(`[{"eval_name":"t","custom_eval_name":"c","mapping":{"input":{"path":"input"}}}]`)},
		{"numeric_mapping_value", pcommon.NewValueStr(`[{"eval_name":"t","custom_eval_name":"c","mapping":{"input":123}}]`)},
		{"bool_mapping_value", pcommon.NewValueStr(`[{"eval_name":"t","custom_eval_name":"c","mapping":{"input":true}}]`)},
		{"malformed_string_mapping", pcommon.NewValueStr(`[{"eval_name":"t","custom_eval_name":"c","mapping":"{bad"}]`)},
		{"string_mapping_with_object_value", pcommon.NewValueStr(`[{"eval_name":"t","custom_eval_name":"c","mapping":"{\"input\":{\"path\":\"input\"}}"}]`)},
		{"double_encoded_string_mapping", pcommon.NewValueStr(`[{"eval_name":"t","custom_eval_name":"c","mapping":"\"input.value\""}]`)},
		{"nul_in_mapping_key", pcommon.NewValueStr(`[{"eval_name":"t","custom_eval_name":"c","mapping":{"in\u0000put":"input.value"}}]`)},
		{"nul_in_mapping_value", pcommon.NewValueStr(`[{"eval_name":"t","custom_eval_name":"c","mapping":{"input":"in\u0000put"}}]`)},
		{"nul_in_type", pcommon.NewValueStr(`[{"eval_name":"t","custom_eval_name":"c","type":"bad\u0000type"}]`)},
		{"nul_in_value", pcommon.NewValueStr(`[{"eval_name":"t","custom_eval_name":"c","value":"bad\u0000val"}]`)},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			tags, skipped := parseEvalTagsValue(tc.val)
			if len(tags) != 0 || skipped == 0 {
				t.Fatalf("case %s: got (%d tags, %d skipped), want (0 tags, skipped >= 1)", tc.name, len(tags), skipped)
			}
		})
	}
}

func TestParseEvalTagsValuePartialValidityAndCap(t *testing.T) {
	mixed := `[
		{"eval_name":"tpl-1","custom_eval_name":"good-1","mapping":{"input":"input.value"},"type":"OBSERVATION_SPAN_TYPE","value":"LLM"},
		{"eval_name":"tpl-bad","custom_eval_name":"bad-map","mapping":{"input":{"path":"input"}}},
		{"custom_eval_name":"missing-tpl"},
		{"eval_name":"tpl-2","custom_eval_name":"good-2","type":"OBSERVATION_SPAN_TYPE","value":"TOOL"}
	]`
	tags, skipped := parseEvalTagsValue(pcommon.NewValueStr(mixed))
	if skipped != 2 || len(tags) != 2 {
		t.Fatalf("mixed: got (%d tags, %d skipped), want (2, 2)", len(tags), skipped)
	}
	if tags[0].CustomEvalName != "good-1" || tags[1].CustomEvalName != "good-2" {
		t.Errorf("mixed tags = %+v, want good-1 then good-2", tags)
	}

	raw := make([]map[string]any, MaxEvalTagsPerProjectVersion+5)
	for i := range raw {
		raw[i] = map[string]any{
			"eval_name":        "tpl",
			"custom_eval_name": fmt.Sprintf("cfg-%03d", i),
			"type":             "OBSERVATION_SPAN_TYPE",
			"value":            "LLM",
		}
	}
	b, err := json.Marshal(raw)
	if err != nil {
		t.Fatal(err)
	}
	capped, capSkipped := parseEvalTagsValue(pcommon.NewValueStr(string(b)))
	if len(capped) != MaxEvalTagsPerProjectVersion || capSkipped != 5 {
		t.Fatalf("capped: got (%d tags, %d skipped), want (%d, 5)", len(capped), capSkipped, MaxEvalTagsPerProjectVersion)
	}
}

func TestStampForwardsEvalTagsOnNewVersionAndSkipsExisting(t *testing.T) {
	resolver := newFakeVersionResolver()
	resolver.known["obs"] = ResolvedProject{ID: "id-obs", TraceType: ProjectTypeObserve}
	var logBuf bytes.Buffer
	a, result, key := newTypedAuth(resolver)
	a.log = slog.New(slog.NewTextHandler(&logBuf, nil))

	rawTags := `[{"eval_name":"factual_accuracy","custom_eval_name":"fact-check","type":"OBSERVATION_SPAN_TYPE","value":"LLM","mapping":{"input":"input.value","output":"output.value"},"model":"turing_flash"}]`

	// First resource for v-multi carries "[]" (empty); second carries the real eval_tags.
	td := ptrace.NewTraces()
	rs0 := td.ResourceSpans().AppendEmpty()
	rs0.Resource().Attributes().PutStr("project_name", "p")
	rs0.Resource().Attributes().PutStr("project_version_name", "v-multi")
	rs0.Resource().Attributes().PutStr("eval_tags", "[]")
	rs0.ScopeSpans().AppendEmpty().Spans().AppendEmpty()

	rs1 := td.ResourceSpans().AppendEmpty()
	rs1.Resource().Attributes().PutStr("project_name", "p")
	rs1.Resource().Attributes().PutStr("project_version_name", "v-multi")
	rs1.Resource().Attributes().PutStr("eval_tags", rawTags)
	rs1.ScopeSpans().AppendEmpty().Spans().AppendEmpty()

	// Explicit UUID version with eval_tags.
	explicitID := "11111111-2222-4333-8444-555555555555"
	rs2 := td.ResourceSpans().AppendEmpty()
	rs2.Resource().Attributes().PutStr("project_name", "p")
	rs2.Resource().Attributes().PutStr("project_version_id", explicitID)
	rs2.Resource().Attributes().PutStr("eval_tags", rawTags)
	rs2.ScopeSpans().AppendEmpty().Spans().AppendEmpty()

	// Observe project with eval_tags must remain unversioned and create nothing.
	rs3 := td.ResourceSpans().AppendEmpty()
	rs3.Resource().Attributes().PutStr("project_name", "obs")
	rs3.Resource().Attributes().PutStr("project_version_name", "obs-ver")
	rs3.Resource().Attributes().PutStr("eval_tags", rawTags)
	rs3.ScopeSpans().AppendEmpty().Spans().AppendEmpty()

	if dropped, err := StampResourceAttrs(context.Background(), a, key, td, result); err != nil || dropped != 0 {
		t.Fatalf("stamp: dropped %d, err %v", dropped, err)
	}
	if len(resolver.creates) != 2 {
		t.Fatalf("creates = %+v, want 2 experiment versions", resolver.creates)
	}
	kMulti := ProjectVersionKey{Project: "id-p", Name: "v-multi"}
	kExplicit := ProjectVersionKey{Project: "id-p", ID: explicitID}
	for _, k := range []ProjectVersionKey{kMulti, kExplicit} {
		got := resolver.evalTags[k]
		if len(got) != 1 || got[0].EvalName != "factual_accuracy" || got[0].CustomEvalName != "fact-check" {
			t.Fatalf("key %+v evalTags = %+v, want factual_accuracy/fact-check", k, got)
		}
	}
	if _, ok := rs3.Resource().Attributes().Get("fi.project_version_id"); ok {
		t.Fatal("observe resource was versioned")
	}

	// Second request for already-existing v-multi with different eval_tags does not re-create.
	tdExisting := ptrace.NewTraces()
	rsExisting := tdExisting.ResourceSpans().AppendEmpty()
	rsExisting.Resource().Attributes().PutStr("project_name", "p")
	rsExisting.Resource().Attributes().PutStr("project_version_name", "v-multi")
	rsExisting.Resource().Attributes().PutStr("eval_tags", `[{"eval_name":"other","custom_eval_name":"other-eval"}]`)
	rsExisting.ScopeSpans().AppendEmpty().Spans().AppendEmpty()
	if dropped, err := StampResourceAttrs(context.Background(), a, key, tdExisting, result); err != nil || dropped != 0 {
		t.Fatalf("stamp existing: dropped %d, err %v", dropped, err)
	}
	if len(resolver.creates) != 2 {
		t.Fatalf("existing version triggered re-create: %+v", resolver.creates)
	}

	// Malformed eval_tags still stamps the version, logs a count warning, and leaks no payload text.
	canary := "secret-canary-do-not-log"
	tdBad := ptrace.NewTraces()
	rsBad := tdBad.ResourceSpans().AppendEmpty()
	rsBad.Resource().Attributes().PutStr("project_name", "p")
	rsBad.Resource().Attributes().PutStr("project_version_name", "v-malformed")
	rsBad.Resource().Attributes().PutStr("eval_tags", "{malformed:"+canary)
	rsBad.ScopeSpans().AppendEmpty().Spans().AppendEmpty()
	if dropped, err := StampResourceAttrs(context.Background(), a, key, tdBad, result); err != nil || dropped != 0 {
		t.Fatalf("stamp malformed: dropped %d, err %v", dropped, err)
	}
	if got := getStrAttr(rsBad.Resource().Attributes(), "fi.project_version_id"); got == "" {
		t.Fatal("malformed eval_tags left version unstamped")
	}
	logged := logBuf.String()
	if !strings.Contains(logged, "project version eval_tags skipped") {
		t.Errorf("expected eval_tags skipped warning in logs, got %q", logged)
	}
	if strings.Contains(logged, canary) {
		t.Errorf("eval_tags warning leaked raw request payload: %q", logged)
	}
}
