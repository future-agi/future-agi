package anthropicfmt

import (
	"testing"
)

func TestExtractUsageEvidenceIncludesCacheTokens(t *testing.T) {
	body := []byte(`{
		"id": "msg_01",
		"type": "message",
		"usage": {
			"input_tokens": 120,
			"cache_read_input_tokens": 800,
			"cache_creation_input_tokens": 200,
			"output_tokens": 45
		}
	}`)
	u := ExtractUsageEvidence(body)
	if u == nil {
		t.Fatal("expected non-nil usage")
	}
	if u.PromptTokens != 1120 {
		t.Fatalf("PromptTokens = %d, want 1120 (120 + 800 + 200)", u.PromptTokens)
	}
	if u.CompletionTokens != 45 {
		t.Fatalf("CompletionTokens = %d, want 45", u.CompletionTokens)
	}
	if u.PromptDetails.CachedTokens != 800 {
		t.Fatalf("CachedTokens = %d, want 800", u.PromptDetails.CachedTokens)
	}
	if u.PromptDetails.CacheWriteTokens != 200 {
		t.Fatalf("CacheWriteTokens = %d, want 200", u.PromptDetails.CacheWriteTokens)
	}
	if u.PromptTokensDetails == nil {
		t.Fatal("expected PromptTokensDetails JSON to be populated")
	}
}

func TestStreamUsageScannerUsageEvidenceIncludesCacheTokens(t *testing.T) {
	var scanner StreamUsageScanner
	scanner.Write([]byte("event: message_start\n"))
	scanner.Write([]byte(`data: {"type":"message_start","message":{"id":"msg_1","model":"claude-sonnet-4","usage":{"input_tokens":50,"cache_read_input_tokens":1500,"cache_creation_input_tokens":300,"output_tokens":1}}}` + "\n\n"))
	scanner.Write([]byte("event: message_delta\n"))
	scanner.Write([]byte(`data: {"type":"message_delta","delta":{"stop_reason":"end_turn"},"usage":{"output_tokens":90}}` + "\n\n"))

	u := scanner.UsageEvidence()
	if u == nil {
		t.Fatal("expected non-nil stream usage")
	}
	if u.PromptTokens != 1850 {
		t.Fatalf("PromptTokens = %d, want 1850 (50 + 1500 + 300)", u.PromptTokens)
	}
	if u.CompletionTokens != 90 {
		t.Fatalf("CompletionTokens = %d, want 90", u.CompletionTokens)
	}
	if u.PromptDetails.CachedTokens != 1500 {
		t.Fatalf("CachedTokens = %d, want 1500", u.PromptDetails.CachedTokens)
	}
	if u.PromptDetails.CacheWriteTokens != 300 {
		t.Fatalf("CacheWriteTokens = %d, want 300", u.PromptDetails.CacheWriteTokens)
	}
}
