package gemini

import (
	"encoding/json"
	"testing"
)

func TestBuildThinkingConfig_ZeroBudgetDisablesIncludeThoughts(t *testing.T) {
	tc := buildThinkingConfig(map[string]json.RawMessage{
		"thinking_budget": json.RawMessage(`0`),
	}, true)
	if tc == nil || tc.ThinkingBudget == nil || *tc.ThinkingBudget != 0 {
		t.Fatalf("expected ThinkingBudget=0, got %+v", tc)
	}
	if tc.IncludeThoughts {
		t.Fatalf("IncludeThoughts = true with budget 0, want false")
	}
}

func TestBuildThinkingConfig_CanonicalThinkingObject(t *testing.T) {
	t.Run("disabled maps to none and includeThoughts false", func(t *testing.T) {
		tc := buildThinkingConfig(map[string]json.RawMessage{
			"thinking": json.RawMessage(`{"type":"disabled"}`),
		}, true)
		if tc == nil || tc.ThinkingLevel != "none" || tc.ThinkingBudget != nil || tc.IncludeThoughts {
			t.Fatalf("got %+v, want level=none budget=nil includeThoughts=false", tc)
		}
	})

	t.Run("enabled with budget_tokens maps to bounded level", func(t *testing.T) {
		tc := buildThinkingConfig(map[string]json.RawMessage{
			"thinking": json.RawMessage(`{"type":"enabled","budget_tokens":4096}`),
		}, true)
		if tc == nil || tc.ThinkingLevel != "medium" || tc.ThinkingBudget != nil || !tc.IncludeThoughts {
			t.Fatalf("got %+v, want level=medium budget=nil includeThoughts=true", tc)
		}
	})

	t.Run("adaptive maps to medium thinkingLevel", func(t *testing.T) {
		tc := buildThinkingConfig(map[string]json.RawMessage{
			"thinking": json.RawMessage(`{"type":"adaptive"}`),
		}, true)
		if tc == nil || tc.ThinkingLevel != "medium" || !tc.IncludeThoughts {
			t.Fatalf("got %+v, want level=medium includeThoughts=true", tc)
		}
	})

	for _, tc := range []struct {
		name, raw, level string
		include          bool
	}{
		{"negative budget disables", `{"type":"enabled","budget_tokens":-1}`, "none", false},
		{"small budget low", `{"type":"enabled","budget_tokens":2048}`, "low", true},
		{"large budget high", `{"type":"enabled","budget_tokens":64000}`, "high", true},
	} {
		t.Run(tc.name, func(t *testing.T) {
			got := buildThinkingConfig(map[string]json.RawMessage{"thinking": json.RawMessage(tc.raw)}, true)
			if got == nil || got.ThinkingLevel != tc.level || got.ThinkingBudget != nil || got.IncludeThoughts != tc.include {
				t.Fatalf("got %+v, want level=%q budget=nil includeThoughts=%v", got, tc.level, tc.include)
			}
		})
	}
}

func TestMapRoleToGemini_DeveloperMapsToUser(t *testing.T) {
	if got := mapRoleToGemini("developer"); got != "user" {
		t.Fatalf("mapRoleToGemini(\"developer\") = %q, want \"user\"", got)
	}
}
