package gemini

import "testing"

// A streamed reply reports Gemini's cached count the way the non-streamed one
// does: as prompt_tokens_details.cached_tokens, with the prompt count left
// whole.
func TestStreamChunk_CarriesTheCachedCount(t *testing.T) {
	state := newStreamState("gemini-3.7-flash")
	chunk, err := state.parseStreamData(`{"candidates":[{"content":{"role":"model","parts":[{"text":"ok"}]},"finishReason":"STOP"}],` +
		`"usageMetadata":{"promptTokenCount":80000,"cachedContentTokenCount":40000,"candidatesTokenCount":120,"totalTokenCount":80120}}`)
	if err != nil {
		t.Fatalf("parseStreamData: %v", err)
	}
	if chunk.Usage == nil {
		t.Fatal("the last chunk carries no usage")
	}
	if chunk.Usage.PromptTokens != 80000 {
		t.Errorf("prompt tokens = %d, want 80000", chunk.Usage.PromptTokens)
	}
	if chunk.Usage.PromptTokensDetails == nil || string(*chunk.Usage.PromptTokensDetails) != `{"cached_tokens":40000}` {
		t.Errorf("prompt_tokens_details = %v, want {\"cached_tokens\":40000}", chunk.Usage.PromptTokensDetails)
	}
}

// A streamed chunk with no cached count says nothing about the cache, as the
// non-streamed reply does.
func TestStreamChunk_WithoutACachedCountHasNoDetails(t *testing.T) {
	state := newStreamState("gemini-3.7-flash")
	chunk, err := state.parseStreamData(`{"candidates":[{"content":{"role":"model","parts":[{"text":"ok"}]},"finishReason":"STOP"}],` +
		`"usageMetadata":{"promptTokenCount":100,"candidatesTokenCount":5,"totalTokenCount":105}}`)
	if err != nil {
		t.Fatalf("parseStreamData: %v", err)
	}
	if chunk.Usage == nil || chunk.Usage.PromptTokens != 100 {
		t.Fatalf("usage = %+v, want a prompt count of 100", chunk.Usage)
	}
	if chunk.Usage.PromptTokensDetails != nil {
		t.Errorf("prompt_tokens_details = %s, want none", *chunk.Usage.PromptTokensDetails)
	}
}
