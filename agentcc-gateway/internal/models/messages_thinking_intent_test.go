package models

import (
	"encoding/json"
	"testing"
)

func TestRequestContextReleaseZerosMessagesThinkingIntent(t *testing.T) {
	want := MessagesThinkingIntent{
		Active:               true,
		AskedLow:             true,
		SentThinking:         true,
		NonGemini3Level:      "high",
		FirstHadThinkingDrop: true,
	}

	orig := AcquireRequestContext()
	orig.MessagesThinkingIntent = want
	orig.TranslationDrops = []string{"thinking_unsupported"}
	orig.Request = &ChatCompletionRequest{
		Model:          "gemini-3.8-flash",
		TranslatedFrom: "anthropic",
		Extra:          map[string]json.RawMessage{"reasoning_effort": json.RawMessage(`"low"`)},
	}

	cp := orig.CloneRequest()
	if cp.MessagesThinkingIntent != want {
		t.Fatalf("CloneRequest did not copy MessagesThinkingIntent: got %+v, want %+v", cp.MessagesThinkingIntent, want)
	}

	cp.Release()
	if cp.MessagesThinkingIntent != (MessagesThinkingIntent{}) {
		t.Fatalf("Release on clone kept stale MessagesThinkingIntent: %+v", cp.MessagesThinkingIntent)
	}
	if len(cp.TranslationDrops) != 0 {
		t.Fatalf("Release on clone kept TranslationDrops: %v", cp.TranslationDrops)
	}
	if cp.Request != nil {
		t.Fatalf("Release on clone kept Request: %+v", cp.Request)
	}

	orig.Release()
	if orig.MessagesThinkingIntent != (MessagesThinkingIntent{}) {
		t.Fatalf("Release on original kept stale MessagesThinkingIntent: %+v", orig.MessagesThinkingIntent)
	}
	if len(orig.TranslationDrops) != 0 {
		t.Fatalf("Release on original kept TranslationDrops: %v", orig.TranslationDrops)
	}
	if orig.Request != nil {
		t.Fatalf("Release on original kept Request: %+v", orig.Request)
	}
}
