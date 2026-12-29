package models

import (
	"encoding/json"
	"testing"
)

func TestExtractContentParts_MistralThinkingAndText(t *testing.T) {
	raw := json.RawMessage(`[
		{"type":"thinking","thinking":[{"type":"text","text":"Step 1. "},{"type":"text","text":"Step 2."}]},
		{"type":"text","text":"Final answer"}
	]`)
	ex := ExtractContentParts(raw)
	if !ex.IsArray {
		t.Fatal("expected IsArray=true")
	}
	if ex.Reasoning != "Step 1. Step 2." {
		t.Fatalf("Reasoning = %q, want %q", ex.Reasoning, "Step 1. Step 2.")
	}
	if ex.Text != "Final answer" {
		t.Fatalf("Text = %q, want %q", ex.Text, "Final answer")
	}
	if len(ex.NonTextParts) != 0 {
		t.Fatalf("NonTextParts = %d, want 0", len(ex.NonTextParts))
	}
}

func TestExtractContentParts_TextBesideNonTextParts(t *testing.T) {
	raw := json.RawMessage(`[
		{"type":"text","text":"Look at this: "},
		{"type":"reference","reference_ids":[1]},
		{"type":"image_url","image_url":{"url":"data:image/png;base64,AAAA"}},
		{"type":"output_text","text":"Done."}
	]`)
	ex := ExtractContentParts(raw)
	if ex.Text != "Look at this: Done." {
		t.Fatalf("Text = %q, want %q", ex.Text, "Look at this: Done.")
	}
	if len(ex.NonTextParts) != 2 {
		t.Fatalf("NonTextParts = %d, want 2", len(ex.NonTextParts))
	}
}

func TestDeltaUnmarshalJSON_MistralArrayContent(t *testing.T) {
	raw := []byte(`{"role":"assistant","content":[{"type":"thinking","thinking":"Reasoning text"},{"type":"text","text":"Visible text"}]}`)
	var d Delta
	if err := json.Unmarshal(raw, &d); err != nil {
		t.Fatalf("Unmarshal: %v", err)
	}
	if d.Content == nil || *d.Content != "Visible text" {
		t.Fatalf("Content = %v, want Visible text", d.Content)
	}
	if d.ReasoningContent == nil || *d.ReasoningContent != "Reasoning text" {
		t.Fatalf("ReasoningContent = %v, want Reasoning text", d.ReasoningContent)
	}
}

func TestIsLegacyCompletionModel(t *testing.T) {
	for _, tc := range []struct {
		model string
		want  bool
	}{
		{"gpt-3.5-turbo-instruct", true},
		{"openai/gpt-3.5-turbo-instruct", true},
		{"openai/davinci-002", true},
		{"babbage-002", true},
		{"gpt-4o-mini", false},
		{"openai/gpt-4o", false},
	} {
		if got := IsLegacyCompletionModel(tc.model); got != tc.want {
			t.Errorf("IsLegacyCompletionModel(%q) = %v, want %v", tc.model, got, tc.want)
		}
	}
}
