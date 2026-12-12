package server

import (
	"context"
	"encoding/json"
	"strings"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/requestview"
	"github.com/futureagi/agentcc-gateway/internal/tokenizer"
)

// Only text counts as text: an inline image, file data or encrypted reasoning
// would put a cut Responses stream's prompt at hundreds of thousands of
// tokens. Ported from public TestResponsesPromptTokensCountsMediaAFixedAmount
// onto this line's estimate (estimatedResponsesStreamUsage, which reads the
// body in the chat shape and estimates it with billing.EstimateInputTokens).
// This line's estimate keeps its per-message overhead, so the exact want is
// the tokenizer's count of the same prompt as chat messages, with the image
// counted as tokenizer.MediaPartTokens.
func TestB3ResponsesStreamUsageCountsMediaAFixedAmount(t *testing.T) {
	image := "data:image/png;base64," + strings.Repeat("A", 1<<20)
	body, _ := json.Marshal(map[string]any{
		"model":        "gpt-4o",
		"instructions": "Be brief.",
		"input": []any{
			map[string]any{"type": "reasoning", "id": "rs_1", "encrypted_content": strings.Repeat("x", 1<<16), "summary": []any{}},
			map[string]any{"type": "message", "role": "user", "content": []any{
				map[string]any{"type": "input_text", "text": "What is this?"},
				map[string]any{"type": "input_image", "image_url": image, "detail": "auto"},
			}},
			map[string]any{"type": "function_call_output", "call_id": "c1", "output": "sunny"},
		},
	})

	got := b3ResponsesStreamPrompt(t, body)
	textOnly := tokenizer.EstimateTokens([]models.Message{
		{Role: "system", Content: b3JSONString("Be brief.")},
		{Role: "user", Content: b3JSONString("What is this?")},
		{Role: "tool", Content: b3JSONString("sunny"), ToolCallID: "c1"},
	})
	if want := textOnly + tokenizer.MediaPartTokens; got != want {
		t.Errorf("estimated prompt = %d tokens, want %d (the text, and %d for the image)", got, want, tokenizer.MediaPartTokens)
	}
	// The 1 MiB image alone would be ~262k tokens counted as text; the whole
	// prompt must stay within a few dozen tokens of the media part's count.
	if got > tokenizer.MediaPartTokens+64 {
		t.Errorf("estimated prompt = %d tokens: the image's bytes are counted as text", got)
	}

	if got := b3ResponsesStreamPrompt(t, []byte(`{"input":"hi"}`)); got != tokenizer.EstimateTokens([]models.Message{{Role: "user", Content: b3JSONString("hi")}}) {
		t.Errorf("a string input = %d tokens, want the tokenizer's count of one user message", got)
	}
}

func b3ResponsesStreamPrompt(t *testing.T, body []byte) int {
	t.Helper()
	rc := models.AcquireRequestContext()
	defer rc.Release()
	rc.PassThrough = requestview.Responses(body)
	u := estimatedResponsesStreamUsage(context.Background(), rc, 0)
	if u.CompletionTokens != 0 || u.TotalTokens != u.PromptTokens {
		t.Fatalf("estimate %+v with no output, want only prompt tokens", u)
	}
	return u.PromptTokens
}

func b3JSONString(s string) json.RawMessage {
	b, _ := json.Marshal(s)
	return b
}
