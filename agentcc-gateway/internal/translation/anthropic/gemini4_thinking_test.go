package anthropic

import (
	"encoding/json"
	"testing"
)

func TestIsGemini4Model(t *testing.T) {
	cases := []struct {
		model string
		want  bool
	}{
		{"gemini-4-hydrogen", true},
		{"gemini/gemini-4-argon", true},
		{"vertex_ai/gemini-4-carbon", true},
		{"perplexity/google/gemini-4-argon", true},
		{"GEMINI-4-HYDROGEN", true},
		{"gemini-3.8-flash", false},
		{"gemini-2.5-pro", false},
		{"gpt-4o", false},
		{"claude-sonnet-4-6", false},
		{"", false},
	}
	for _, tc := range cases {
		if got := IsGemini4Model(tc.model); got != tc.want {
			t.Errorf("IsGemini4Model(%q) = %v, want %v", tc.model, got, tc.want)
		}
	}
}

func TestRequestToCanonical_Gemini4ThinkingForwarding(t *testing.T) {
	tr := New()

	cases := []struct {
		name      string
		body      string
		wantLevel string
		wantDrop  bool
	}{
		{
			name:      "gemini-4 output_config effort low",
			body:      `{"model":"gemini-4-hydrogen","max_tokens":64,"output_config":{"effort":"low"},"messages":[{"role":"user","content":"hi"}]}`,
			wantLevel: "low",
		},
		{
			name:      "gemini-4 output_config effort max maps to high",
			body:      `{"model":"gemini/gemini-4-argon","max_tokens":64,"output_config":{"effort":"max"},"messages":[{"role":"user","content":"hi"}]}`,
			wantLevel: "high",
		},
		{
			name:      "gemini-4 output_config effort overrides adaptive thinking",
			body:      `{"model":"vertex_ai/gemini-4-carbon","max_tokens":64,"thinking":{"type":"adaptive"},"output_config":{"effort":"MEDIUM"},"messages":[{"role":"user","content":"hi"}]}`,
			wantLevel: "medium",
		},
		{
			name:      "gemini-4 thinking budget low",
			body:      `{"model":"gemini-4-hydrogen","max_tokens":64,"thinking":{"type":"enabled","budget_tokens":1024},"messages":[{"role":"user","content":"hi"}]}`,
			wantLevel: "low",
		},
		{
			name:      "gemini-4 thinking budget medium",
			body:      `{"model":"gemini-4-hydrogen","max_tokens":64,"thinking":{"type":"enabled","budget_tokens":4096},"messages":[{"role":"user","content":"hi"}]}`,
			wantLevel: "medium",
		},
		{
			name:      "gemini-4 thinking budget high",
			body:      `{"model":"gemini-4-hydrogen","max_tokens":64,"thinking":{"type":"enabled","budget_tokens":16384},"messages":[{"role":"user","content":"hi"}]}`,
			wantLevel: "high",
		},
		{
			name:      "gemini-4 thinking disabled maps to minimal",
			body:      `{"model":"gemini-4-hydrogen","max_tokens":64,"thinking":{"type":"disabled"},"messages":[{"role":"user","content":"hi"}]}`,
			wantLevel: "minimal",
		},
		{
			name:      "gemini-4 unsent thinking/effort injects nothing",
			body:      `{"model":"gemini-4-hydrogen","max_tokens":64,"messages":[{"role":"user","content":"hi"}]}`,
			wantLevel: "",
		},
		{
			name:      "gemini-4 adaptive without effort injects nothing",
			body:      `{"model":"gemini-4-hydrogen","max_tokens":64,"thinking":{"type":"adaptive"},"messages":[{"role":"user","content":"hi"}]}`,
			wantLevel: "",
		},
		{
			name:      "non-gemini-4 model keeps thinking_unsupported drop and no reasoning_effort",
			body:      `{"model":"gpt-4o","max_tokens":64,"thinking":{"type":"enabled","budget_tokens":4096},"output_config":{"effort":"low"},"messages":[{"role":"user","content":"hi"}]}`,
			wantLevel: "",
			wantDrop:  true,
		},
		{
			name:      "gemini-3.8-flash stays unchanged",
			body:      `{"model":"gemini-3.8-flash","max_tokens":64,"thinking":{"type":"enabled","budget_tokens":4096},"messages":[{"role":"user","content":"hi"}]}`,
			wantLevel: "",
			wantDrop:  true,
		},
	}

	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			req, drops, err := tr.RequestToCanonical([]byte(tc.body))
			if err != nil {
				t.Fatalf("RequestToCanonical error: %v", err)
			}
			var gotLevel string
			if req.Extra != nil {
				if raw, ok := req.Extra["reasoning_effort"]; ok {
					if err := json.Unmarshal(raw, &gotLevel); err != nil {
						t.Fatalf("unmarshal reasoning_effort: %v", err)
					}
				}
			}
			if gotLevel != tc.wantLevel {
				t.Fatalf("reasoning_effort = %q, want %q", gotLevel, tc.wantLevel)
			}
			gotDrop := hasDrop(drops, "thinking_unsupported")
			if gotDrop != tc.wantDrop {
				t.Fatalf("hasDrop(thinking_unsupported) = %v, want %v (drops=%v)", gotDrop, tc.wantDrop, drops)
			}
		})
	}
}

func TestApplyGemini4Thinking_AliasReconciliation(t *testing.T) {
	tr := New()

	t.Run("alias routed to gemini-4 forwards effort and clears drop", func(t *testing.T) {
		body := []byte(`{"model":"claude-sonnet-4-6","max_tokens":64,"thinking":{"type":"enabled","budget_tokens":1024},"messages":[{"role":"user","content":"hi"}]}`)
		req, drops, err := tr.RequestToCanonical(body)
		if err != nil {
			t.Fatalf("RequestToCanonical error: %v", err)
		}
		if !hasDrop(drops, "thinking_unsupported") {
			t.Fatalf("expected initial thinking_unsupported drop before alias resolution, got %v", drops)
		}
		drops = ApplyGemini4Thinking(body, "gemini-4-hydrogen", req, drops)
		if hasDrop(drops, "thinking_unsupported") {
			t.Fatalf("expected thinking_unsupported cleared for gemini-4 target, got %v", drops)
		}
		var level string
		if err := json.Unmarshal(req.Extra["reasoning_effort"], &level); err != nil || level != "low" {
			t.Fatalf("reasoning_effort = %q (err=%v), want low", level, err)
		}
	})

	t.Run("gemini-4 name rerouted to non-gemini-4 clears reasoning_effort and restores drop", func(t *testing.T) {
		body := []byte(`{"model":"gemini-4-hydrogen","max_tokens":64,"thinking":{"type":"enabled","budget_tokens":4096},"messages":[{"role":"user","content":"hi"}]}`)
		req, drops, err := tr.RequestToCanonical(body)
		if err != nil {
			t.Fatalf("RequestToCanonical error: %v", err)
		}
		drops = ApplyGemini4Thinking(body, "gpt-4o", req, drops)
		if req.Extra != nil {
			if _, ok := req.Extra["reasoning_effort"]; ok {
				t.Fatalf("expected reasoning_effort removed for non-gemini-4 target, got %v", req.Extra)
			}
		}
		if !hasDrop(drops, "thinking_unsupported") {
			t.Fatalf("expected thinking_unsupported restored for non-gemini-4 target, got %v", drops)
		}
	})
}
