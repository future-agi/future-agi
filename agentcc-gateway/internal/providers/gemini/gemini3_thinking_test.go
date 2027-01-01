package gemini

import (
	"encoding/json"
	"strings"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/models"
)

func TestTranslateRequest_Gemini3MessagesSuppressesThoughtSummaries(t *testing.T) {
	msgs := []models.Message{{Role: "user", Content: json.RawMessage(`"hi"`)}}

	cases := []struct {
		name            string
		model           string
		translatedFrom  string
		wantLevel       string
		wantBudget      *int
		wantIncludeFlag bool
	}{
		{
			name:            "bare gemini-3 text from messages omits includeThoughts",
			model:           "gemini-3.8-flash",
			translatedFrom:  "anthropic",
			wantLevel:       "low",
			wantIncludeFlag: false,
		},
		{
			name:            "vertex prefixed gemini-3 text from messages omits includeThoughts",
			model:           "vertex_ai/gemini-3.7-flash",
			translatedFrom:  "anthropic",
			wantLevel:       "low",
			wantIncludeFlag: false,
		},
		{
			name:            "multi-segment gemini-3 text from messages omits includeThoughts",
			model:           "perplexity/google/gemini-3.8-flash",
			translatedFrom:  "anthropic",
			wantLevel:       "low",
			wantIncludeFlag: false,
		},
		{
			name:            "gemini-3 dash preview from messages omits includeThoughts",
			model:           "google/gemini-3-flash-preview",
			translatedFrom:  "anthropic",
			wantLevel:       "low",
			wantIncludeFlag: false,
		},
		{
			name:            "gemini-4 from messages keeps includeThoughts",
			model:           "gemini-4-hydrogen",
			translatedFrom:  "anthropic",
			wantLevel:       "low",
			wantIncludeFlag: true,
		},
		{
			name:            "native chat gemini-3 keeps includeThoughts",
			model:           "gemini-3.8-flash",
			translatedFrom:  "",
			wantLevel:       "low",
			wantIncludeFlag: true,
		},
		{
			name:            "gemini-2.5 from messages keeps includeThoughts",
			model:           "gemini-2.5-flash",
			translatedFrom:  "anthropic",
			wantBudget:      func() *int { n := 1024; return &n }(),
			wantIncludeFlag: true,
		},
	}

	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			req := &models.ChatCompletionRequest{
				Model:          tc.model,
				TranslatedFrom: tc.translatedFrom,
				Messages:       msgs,
				Extra: map[string]json.RawMessage{
					"reasoning_effort": json.RawMessage(`"low"`),
				},
			}
			gr, _, _ := translateRequest(req)
			if gr.GenerationConfig == nil || gr.GenerationConfig.ThinkingConfig == nil {
				t.Fatalf("expected thinkingConfig, got nil")
			}
			gotTC := gr.GenerationConfig.ThinkingConfig
			if gotTC.ThinkingLevel != tc.wantLevel {
				t.Fatalf("ThinkingLevel = %q, want %q", gotTC.ThinkingLevel, tc.wantLevel)
			}
			if tc.wantBudget == nil {
				if gotTC.ThinkingBudget != nil {
					t.Fatalf("ThinkingBudget = %v, want nil", *gotTC.ThinkingBudget)
				}
			} else if gotTC.ThinkingBudget == nil || *gotTC.ThinkingBudget != *tc.wantBudget {
				t.Fatalf("ThinkingBudget = %v, want %d", gotTC.ThinkingBudget, *tc.wantBudget)
			}
			if gotTC.IncludeThoughts != tc.wantIncludeFlag {
				t.Fatalf("IncludeThoughts = %v, want %v", gotTC.IncludeThoughts, tc.wantIncludeFlag)
			}
			raw, err := json.Marshal(gr)
			if err != nil {
				t.Fatalf("marshal geminiRequest: %v", err)
			}
			hasInclude := strings.Contains(string(raw), `"includeThoughts"`)
			if hasInclude != tc.wantIncludeFlag {
				t.Fatalf("wire JSON includeThoughts present = %v, want %v (json=%s)", hasInclude, tc.wantIncludeFlag, raw)
			}
		})
	}
}
