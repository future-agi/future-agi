package anthropic

import (
	"encoding/json"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/models"
)

func TestIsGemini3TextModel(t *testing.T) {
	cases := []struct {
		model string
		want  bool
	}{
		{"gemini-3.8-flash", true},
		{"gemini-3.7-flash", true},
		{"gemini-3-flash-preview", true},
		{"gemini-3.1-pro-preview", true},
		{"gemini-3.1-flash-lite", true},
		{"vertex_ai/gemini-3.7-flash", true},
		{"vertex_ai/gemini-3.8-flash", true},
		{"google/gemini-3-flash-preview", true},
		{"perplexity/google/gemini-3.8-flash", true},
		{"publishers/google/models/gemini-3-pro", true},
		{"  VERTEX_AI/GEMINI-3.8-FLASH  ", true},
		{"gemini-3-pro-image", false},
		{"gemini-3.1-flash-image-preview", false},
		{"vertex_ai/gemini-3-pro-image", false},
		{"gemini-3-flash-tts", false},
		{"vertex_ai/gemini-3-pro-tts", false},
		{"gemini-3-flash-transcribe", false},
		{"gemini-3.8-live", false},
		{"gemini-3.1-flash-live-preview", false},
		{"gemini-3.8-live-extended-thinking", false},
		{"perplexity/google/gemini-3.8-live", false},
		{"gemini-3", false},
		{"gemini-30-flash", false},
		{"gemini-2.5-flash", false},
		{"gemini-4-hydrogen", false},
		{"gpt-4o", false},
		{"claude-sonnet-4-6", false},
		{"", false},
	}
	for _, tc := range cases {
		if got := IsGemini3TextModel(tc.model); got != tc.want {
			t.Errorf("IsGemini3TextModel(%q) = %v, want %v", tc.model, got, tc.want)
		}
	}
}

func TestRequestToCanonical_Gemini3LowEffortOnly(t *testing.T) {
	tr := New()

	cases := []struct {
		name      string
		body      string
		wantLevel string
		wantDrop  bool
	}{
		{
			name:      "gemini-3.8-flash effort low forwarded",
			body:      `{"model":"gemini-3.8-flash","max_tokens":64,"output_config":{"effort":"low"},"messages":[{"role":"user","content":"hi"}]}`,
			wantLevel: "low",
			wantDrop:  false,
		},
		{
			name:      "vertex_ai/gemini-3.7-flash effort LOW case-normalized",
			body:      `{"model":"vertex_ai/gemini-3.7-flash","max_tokens":64,"output_config":{"effort":" LOW "},"messages":[{"role":"user","content":"hi"}]}`,
			wantLevel: "low",
			wantDrop:  false,
		},
		{
			name:      "multi-segment gemini-3 effort low forwarded",
			body:      `{"model":"perplexity/google/gemini-3.8-flash","max_tokens":64,"output_config":{"effort":"low"},"messages":[{"role":"user","content":"hi"}]}`,
			wantLevel: "low",
			wantDrop:  false,
		},
		{
			name:      "gemini-3 effort low with thinking keeps thinking_unsupported drop",
			body:      `{"model":"gemini-3.8-flash","max_tokens":64,"thinking":{"type":"disabled"},"output_config":{"effort":"low"},"messages":[{"role":"user","content":"hi"}]}`,
			wantLevel: "low",
			wantDrop:  true,
		},
		{
			name:      "gemini-3 effort high dropped",
			body:      `{"model":"gemini-3.8-flash","max_tokens":64,"output_config":{"effort":"high"},"messages":[{"role":"user","content":"hi"}]}`,
			wantLevel: "",
			wantDrop:  false,
		},
		{
			name:      "gemini-3 effort medium dropped",
			body:      `{"model":"gemini-3.8-flash","max_tokens":64,"output_config":{"effort":"medium"},"messages":[{"role":"user","content":"hi"}]}`,
			wantLevel: "",
			wantDrop:  false,
		},
		{
			name:      "gemini-3 thinking disabled without effort dropped",
			body:      `{"model":"gemini-3.8-flash","max_tokens":64,"thinking":{"type":"disabled"},"messages":[{"role":"user","content":"hi"}]}`,
			wantLevel: "",
			wantDrop:  true,
		},
		{
			name:      "gemini-3 image effort low dropped",
			body:      `{"model":"gemini-3-pro-image","max_tokens":64,"output_config":{"effort":"low"},"messages":[{"role":"user","content":"hi"}]}`,
			wantLevel: "",
			wantDrop:  false,
		},
		{
			name:      "gemini-3 live effort low dropped",
			body:      `{"model":"gemini-3.8-live","max_tokens":64,"output_config":{"effort":"low"},"messages":[{"role":"user","content":"hi"}]}`,
			wantLevel: "",
			wantDrop:  false,
		},
		{
			name:      "gemini-2.5 effort low dropped",
			body:      `{"model":"gemini-2.5-flash","max_tokens":64,"output_config":{"effort":"low"},"messages":[{"role":"user","content":"hi"}]}`,
			wantLevel: "",
			wantDrop:  false,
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
			if gotDrop := hasDrop(drops, "thinking_unsupported"); gotDrop != tc.wantDrop {
				t.Fatalf("hasDrop(thinking_unsupported) = %v, want %v (drops=%v)", gotDrop, tc.wantDrop, drops)
			}
		})
	}
}

func TestSettleMessagesThinking_IntentAndAliasReconciliation(t *testing.T) {
	tr := New()

	t.Run("gemini-3 primary with effort low records empty NonGemini3Level", func(t *testing.T) {
		body := []byte(`{"model":"gemini-3.8-flash","max_tokens":64,"thinking":{"type":"disabled"},"output_config":{"effort":"low"},"messages":[{"role":"user","content":"hi"}]}`)
		req, drops, err := tr.RequestToCanonical(body)
		if err != nil {
			t.Fatal(err)
		}
		drops, intent := SettleMessagesThinking(body, "vertex_ai/gemini-3.8-flash", req, drops)
		want := models.MessagesThinkingIntent{
			Active:               true,
			AskedLow:             true,
			SentThinking:         true,
			NonGemini3Level:      "",
			SentEffort:           true,
			FirstHadThinkingDrop: true,
		}
		if intent != want {
			t.Fatalf("intent = %+v, want %+v", intent, want)
		}
		if !hasDrop(drops, "thinking_unsupported") {
			t.Fatalf("expected thinking_unsupported kept, got %v", drops)
		}
		if string(req.Extra["reasoning_effort"]) != `"low"` {
			t.Fatalf("reasoning_effort = %s, want \"low\"", req.Extra["reasoning_effort"])
		}
	})

	t.Run("gemini-4 primary with thinking disabled records minimal NonGemini3Level and cleared drop", func(t *testing.T) {
		body := []byte(`{"model":"gemini-4-hydrogen","max_tokens":64,"thinking":{"type":"disabled"},"messages":[{"role":"user","content":"hi"}]}`)
		req, drops, err := tr.RequestToCanonical(body)
		if err != nil {
			t.Fatal(err)
		}
		drops, intent := SettleMessagesThinking(body, "gemini-4-hydrogen", req, drops)
		want := models.MessagesThinkingIntent{
			Active:               true,
			AskedLow:             false,
			SentThinking:         true,
			NonGemini3Level:      "minimal",
			FirstHadThinkingDrop: false,
		}
		if intent != want {
			t.Fatalf("intent = %+v, want %+v", intent, want)
		}
		if hasDrop(drops, "thinking_unsupported") {
			t.Fatalf("unexpected thinking_unsupported for gemini-4, got %v", drops)
		}
	})

	t.Run("gemini-4 request rerouted to gemini-3 drops minimal and restores thinking_unsupported", func(t *testing.T) {
		body := []byte(`{"model":"gemini-4-hydrogen","max_tokens":64,"thinking":{"type":"disabled"},"messages":[{"role":"user","content":"hi"}]}`)
		req, drops, err := tr.RequestToCanonical(body)
		if err != nil {
			t.Fatal(err)
		}
		drops, intent := SettleMessagesThinking(body, "gemini-3.8-flash", req, drops)
		if req.Extra != nil {
			t.Fatalf("expected req.Extra nil after clearing reasoning_effort, got %v", req.Extra)
		}
		if !hasDrop(drops, "thinking_unsupported") {
			t.Fatalf("expected thinking_unsupported restored, got %v", drops)
		}
		if !intent.Active || intent.AskedLow || !intent.SentThinking || intent.NonGemini3Level != "" || !intent.FirstHadThinkingDrop {
			t.Fatalf("unexpected intent: %+v", intent)
		}
	})

	t.Run("alias routed to gemini-3 forwards effort low and clears nothing on thinking drop", func(t *testing.T) {
		body := []byte(`{"model":"claude-sonnet-4-6","max_tokens":64,"thinking":{"type":"enabled","budget_tokens":1024},"output_config":{"effort":"low"},"messages":[{"role":"user","content":"hi"}]}`)
		req, drops, err := tr.RequestToCanonical(body)
		if err != nil {
			t.Fatal(err)
		}
		drops, intent := SettleMessagesThinking(body, "vertex_ai/gemini-3.7-flash", req, drops)
		if string(req.Extra["reasoning_effort"]) != `"low"` {
			t.Fatalf("reasoning_effort = %s, want \"low\"", req.Extra["reasoning_effort"])
		}
		if !hasDrop(drops, "thinking_unsupported") {
			t.Fatalf("expected thinking_unsupported kept, got %v", drops)
		}
		if !intent.Active || !intent.AskedLow || !intent.SentThinking || intent.NonGemini3Level != "" || !intent.FirstHadThinkingDrop {
			t.Fatalf("unexpected intent: %+v", intent)
		}
	})
}
