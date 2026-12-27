package gemini_test

import (
	"strings"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/models"
)

// A Gemini client is told how much of its prompt came from the provider's
// cache, in the field that Gemini uses for it.
func TestCachedTokensReachAGeminiClient(t *testing.T) {
	usage := &models.Usage{PromptTokens: 300, CompletionTokens: 5, TotalTokens: 305}
	message := func() []byte {
		body, err := translator().ResponseFromCanonical(&models.ChatCompletionResponse{Model: "m", Usage: usage,
			Choices: []models.Choice{{Message: models.Message{Role: "assistant", Content: []byte(`"ok"`)}, FinishReason: "stop"}}})
		if err != nil {
			t.Fatal(err)
		}
		return body
	}
	if body := string(message()); strings.Contains(body, "cachedContentTokenCount") {
		t.Errorf("a cache is told where there was none: %s", body)
	}
	usage.PromptTokensDetails = models.CachedTokensDetails(200)
	if body := string(message()); !strings.Contains(body, `"usageMetadata":{"promptTokenCount":300,"cachedContentTokenCount":200,"candidatesTokenCount":5,"totalTokenCount":305}`) {
		t.Errorf("answer = %s", body)
	}
}
