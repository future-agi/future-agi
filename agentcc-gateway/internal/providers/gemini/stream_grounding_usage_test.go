package gemini

import "testing"

func TestStreamParse_PreservesGroundingServerToolUse(t *testing.T) {
	state := newStreamState("gemini-2.5-flash")

	firstChunkJSON := `{
		"candidates": [{
			"content": {"role": "model", "parts": [{"text": "The answer is 42."}]},
			"groundingMetadata": {
				"webSearchQueries": ["meaning of life", "hitchhiker guide"],
				"groundingChunks": [{"web": {"uri": "https://example.com", "title": "Example"}}]
			}
		}],
		"usageMetadata": {"promptTokenCount": 10, "candidatesTokenCount": 5, "totalTokenCount": 15}
	}`
	first, err := state.parseStreamData(firstChunkJSON)
	if err != nil {
		t.Fatalf("parseStreamData(first) error: %v", err)
	}
	if first.Usage == nil || first.Usage.ServerToolUse == nil {
		t.Fatalf("expected ServerToolUse on grounded chunk, got %+v", first.Usage)
	}
	if first.Usage.ServerToolUse.WebSearchQueries != 2 || first.Usage.ServerToolUse.GroundedPrompts != 1 {
		t.Fatalf("first ServerToolUse = %+v, want WebSearchQueries=2 GroundedPrompts=1", first.Usage.ServerToolUse)
	}

	// A later terminal chunk with usageMetadata but no groundingMetadata must
	// still carry the cumulative ServerToolUse so final usage accounting keeps it.
	finalChunkJSON := `{
		"candidates": [{
			"content": {"role": "model", "parts": [{"text": ""}]},
			"finishReason": "STOP"
		}],
		"usageMetadata": {"promptTokenCount": 10, "candidatesTokenCount": 8, "totalTokenCount": 18}
	}`
	final, err := state.parseStreamData(finalChunkJSON)
	if err != nil {
		t.Fatalf("parseStreamData(final) error: %v", err)
	}
	if final.Usage == nil || final.Usage.ServerToolUse == nil {
		t.Fatalf("expected ServerToolUse carried onto final chunk, got %+v", final.Usage)
	}
	if final.Usage.ServerToolUse.WebSearchQueries != 2 || final.Usage.ServerToolUse.GroundedPrompts != 1 {
		t.Fatalf("final ServerToolUse = %+v, want WebSearchQueries=2 GroundedPrompts=1", final.Usage.ServerToolUse)
	}
}
