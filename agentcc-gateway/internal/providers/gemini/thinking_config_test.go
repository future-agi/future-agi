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
	t.Run("disabled forces zero budget and includeThoughts false", func(t *testing.T) {
		tc := buildThinkingConfig(map[string]json.RawMessage{
			"thinking": json.RawMessage(`{"type":"disabled"}`),
		}, true)
		if tc == nil || tc.ThinkingBudget == nil || *tc.ThinkingBudget != 0 || tc.IncludeThoughts {
			t.Fatalf("got %+v, want budget=0 includeThoughts=false", tc)
		}
	})

	t.Run("enabled with budget_tokens maps to thinkingBudget", func(t *testing.T) {
		tc := buildThinkingConfig(map[string]json.RawMessage{
			"thinking": json.RawMessage(`{"type":"enabled","budget_tokens":4096}`),
		}, true)
		if tc == nil || tc.ThinkingBudget == nil || *tc.ThinkingBudget != 4096 || !tc.IncludeThoughts {
			t.Fatalf("got %+v, want budget=4096 includeThoughts=true", tc)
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
}

func TestMapRoleToGemini_DeveloperMapsToUser(t *testing.T) {
	if got := mapRoleToGemini("developer"); got != "user" {
		t.Fatalf("mapRoleToGemini(\"developer\") = %q, want \"user\"", got)
	}
}
