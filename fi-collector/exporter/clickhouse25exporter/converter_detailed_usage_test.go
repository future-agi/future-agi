package clickhouse25exporter

import (
	"context"
	"testing"
)

func TestConverterDetailedUsageOpenInferenceAliasesMarkUnknown(t *testing.T) {
	keys := []string{
		"llm.token_count.prompt_tokens_details.cached",
		"llm.token_count.prompt_tokens_details.cache_write",
		"llm.token_count.prompt_details.cache_read",
		"llm.token_count.prompt_details.cache_write",
		"llm.token_count.completion_details.reasoning",
	}
	for _, key := range keys {
		for _, asString := range []bool{false, true} {
			name := key
			if asString {
				name += "_string"
			}
			t.Run(name, func(t *testing.T) {
				td := buildOTLPSpan()
				span := td.ResourceSpans().At(0).ScopeSpans().At(0).Spans().At(0)
				attrs := span.Attributes()
				attrs.PutStr("fi.normalization.profile", "synthetic")
				if asString {
					attrs.PutStr(key, "120")
				} else {
					attrs.PutInt(key, 120)
				}
				pr := &timePricer{}
				rows, _, err := ConvertWithIdentities(context.Background(), td, pr)
				if err != nil {
					t.Fatal(err)
				}
				if len(rows) != 1 {
					t.Fatalf("got %d rows, want 1", len(rows))
				}
				if len(pr.at) != 0 {
					t.Fatalf("pricer called %d times for %s, want 0", len(pr.at), key)
				}
				if got := rows[0]["cost"]; got != 0.0 {
					t.Fatalf("cost = %v, want 0", got)
				}
				attrsStr, _ := rows[0]["attrs_string"].(map[string]string)
				if got := attrsStr["fi.cost.kind"]; got != "unknown" {
					t.Fatalf("fi.cost.kind = %q, want %q", got, "unknown")
				}
			})
		}
	}
}
func TestConverterDetailedUsageNestedMapParity(t *testing.T) {
	cases := []struct {
		name       string
		path       []string
		strVal     string
		useInt     bool
		wantUnk    bool
	}{
		{
			name:    "nested_gen_ai_cache_read_string",
			path:    []string{"gen_ai", "usage", "cache_read_tokens"},
			strVal:  "120",
			wantUnk: true,
		},
		{
			name:    "nested_openinference_prompt_details_int",
			path:    []string{"llm", "token_count", "prompt_details", "cache_read"},
			useInt:  true,
			wantUnk: true,
		},
		{
			name:    "nested_blank_string_ignored",
			path:    []string{"gen_ai", "usage", "cache_read_tokens"},
			strVal:  "   ",
			wantUnk: false,
		},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			td := buildOTLPSpan()
			span := td.ResourceSpans().At(0).ScopeSpans().At(0).Spans().At(0)
			attrs := span.Attributes()
			attrs.PutStr("fi.normalization.profile", "synthetic")
			cur := attrs
			for i, part := range tc.path {
				if i == len(tc.path)-1 {
					if tc.useInt {
						cur.PutInt(part, 120)
					} else {
						cur.PutStr(part, tc.strVal)
					}
				} else {
					cur = cur.PutEmptyMap(part)
				}
			}
			pr := &timePricer{}
			rows, _, err := ConvertWithIdentities(context.Background(), td, pr)
			if err != nil {
				t.Fatal(err)
			}
			attrsStr, _ := rows[0]["attrs_string"].(map[string]string)
			if tc.wantUnk {
				if len(pr.at) != 0 {
					t.Fatalf("pricer called %d times, want 0", len(pr.at))
				}
				if got := attrsStr["fi.cost.kind"]; got != "unknown" {
					t.Fatalf("fi.cost.kind = %q, want %q", got, "unknown")
				}
			} else {
				if len(pr.at) != 1 {
					t.Fatalf("pricer called %d times, want 1", len(pr.at))
				}
				if got := attrsStr["fi.cost.kind"]; got != "estimated" {
					t.Fatalf("fi.cost.kind = %q, want %q", got, "estimated")
				}
			}
		})
	}
}
