package gemini

import (
	"encoding/json"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/models"
)

func TestBuildThinkingConfig_Gemini4SendsLevelsOnly(t *testing.T) {
	budget := func(n int) *int { return &n }
	tests := []struct {
		name   string
		model  string
		extra  map[string]any
		want   *geminiThinkingConfig
		reason string
	}{
		{"gemini-4 small budget", "gemini-4-hydrogen", map[string]any{"thinking_budget": 200},
			&geminiThinkingConfig{IncludeThoughts: true, ThinkingLevel: "low"}, "budget <= 1024 is low"},
		{"gemini-4 budget at the boundary", "gemini-4-hydrogen", map[string]any{"thinking_budget": 1024},
			&geminiThinkingConfig{IncludeThoughts: true, ThinkingLevel: "low"}, "1024 is still low"},
		{"gemini-4 zero budget", "gemini-4-hydrogen", map[string]any{"thinking_budget": 0},
			&geminiThinkingConfig{IncludeThoughts: true, ThinkingLevel: "low"}, "thinking cannot be disabled"},
		{"gemini-4 large budget", "gemini-4-hydrogen", map[string]any{"thinking_budget": 4096},
			&geminiThinkingConfig{IncludeThoughts: true, ThinkingLevel: "medium"}, "budget > 1024 is medium"},
		{"gemini-4 budget wins over effort", "gemini-4-hydrogen", map[string]any{"thinking_budget": 4096, "reasoning_effort": "high"},
			&geminiThinkingConfig{IncludeThoughts: true, ThinkingLevel: "medium"}, "same precedence as other models"},
		{"gemini-4 minimal", "gemini-4-hydrogen", map[string]any{"reasoning_effort": "minimal"},
			&geminiThinkingConfig{IncludeThoughts: true, ThinkingLevel: "low"}, "minimal is rejected by Gemini 4"},
		{"gemini-4 none", "gemini-4-hydrogen", map[string]any{"reasoning_effort": "none"},
			&geminiThinkingConfig{IncludeThoughts: true, ThinkingLevel: "low"}, "thinking cannot be disabled"},
		{"gemini-4 medium", "gemini-4-hydrogen", map[string]any{"reasoning_effort": "MEDIUM"},
			&geminiThinkingConfig{IncludeThoughts: true, ThinkingLevel: "medium"}, "levels pass through, lowercased"},
		{"gemini-4 high", "gemini-4-argon", map[string]any{"reasoning_effort": "high"},
			&geminiThinkingConfig{IncludeThoughts: true, ThinkingLevel: "high"}, "any gemini-4 model"},
		{"gemini-4 without extras", "gemini-4-hydrogen", map[string]any{"temperature_hint": 1},
			nil, "the gateway never adds a level the caller did not ask for"},
		{"gemini-4 no extras at all", "gemini-4-hydrogen", nil,
			nil, "the gateway never adds a level the caller did not ask for"},
		{"gemini-3 budget unchanged", "gemini-3.7-flash", map[string]any{"thinking_budget": 200},
			&geminiThinkingConfig{IncludeThoughts: true, ThinkingBudget: budget(200)}, "other models keep budgets"},
		{"gemini-3 minimal unchanged", "gemini-3.5-flash-lite", map[string]any{"reasoning_effort": "minimal"},
			&geminiThinkingConfig{IncludeThoughts: true, ThinkingLevel: "minimal"}, "other models keep minimal"},
		{"gemini-2.5 budget unchanged", "gemini-2.5-flash", map[string]any{"thinking_budget": 4096},
			&geminiThinkingConfig{IncludeThoughts: true, ThinkingBudget: budget(4096)}, "other models keep budgets"},
		{"gemini-3 without extras", "gemini-3.7-flash", nil, nil, "opt-in only"},
	}
	for _, tt := range tests {
		t.Run(tt.name, func(t *testing.T) {
			var extra map[string]json.RawMessage
			if tt.extra != nil {
				extra = map[string]json.RawMessage{}
				for k, v := range tt.extra {
					extra[k] = mustJSON(v)
				}
			}
			got := buildThinkingConfig(extra, tt.model)
			gotJSON, _ := json.Marshal(got)
			wantJSON, _ := json.Marshal(tt.want)
			if string(gotJSON) != string(wantJSON) {
				t.Fatalf("%s: got %s, want %s", tt.reason, gotJSON, wantJSON)
			}
		})
	}
}

func TestTranslateRequest_Gemini4ThinkingUsesResolvedModel(t *testing.T) {
	for _, model := range []string{"vertex_ai/gemini-4-hydrogen", "gemini-4-hydrogen"} {
		req := &models.ChatCompletionRequest{
			Model:    model,
			Messages: []models.Message{{Role: "user", Content: mustJSON("Hello")}},
			Extra:    map[string]json.RawMessage{"thinking_budget": mustJSON(200)},
		}
		gr, resolved := translateRequest(req)
		if resolved != "gemini-4-hydrogen" {
			t.Fatalf("resolved model = %q", resolved)
		}
		body, err := json.Marshal(gr)
		if err != nil {
			t.Fatal(err)
		}
		var decoded struct {
			GenerationConfig struct {
				ThinkingConfig map[string]any `json:"thinkingConfig"`
			} `json:"generationConfig"`
		}
		if err := json.Unmarshal(body, &decoded); err != nil {
			t.Fatal(err)
		}
		tc := decoded.GenerationConfig.ThinkingConfig
		if _, ok := tc["thinkingBudget"]; ok {
			t.Fatalf("%s: thinkingBudget sent to Gemini 4: %s", model, body)
		}
		if tc["thinkingLevel"] != "low" {
			t.Fatalf("%s: thinkingLevel = %v, want low: %s", model, tc["thinkingLevel"], body)
		}
	}
}
