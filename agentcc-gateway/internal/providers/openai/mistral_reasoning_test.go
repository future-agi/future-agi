package openai

import (
	"encoding/json"
	"strings"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/models"
)

// Earlier thinking goes back to each model of Mistral that may reason, at each of its
// addresses, and to none that is known not to.
func TestThinkingGoesBackToMistral(t *testing.T) {
	for _, tc := range []struct {
		host, model, effort string
		back                bool
	}{
		{"https://api.mistral.ai", "mistral-large-4-0", "", true},
		{"https://api.eu.mistral.ai", "zai-glm-5-3", "", true},
		{"https://api.us.mistral.ai/v1", "mistral-small-2603", "high", true},
		{"https://api.mistral.ai", "mistral-large-latest", "", true},
		{"https://api.mistral.ai", "mistral-medium-3-5", "", true},
		{"https://api.mistral.ai", "mistral-medium-2604", "", true},
		{"https://api.mistral.ai", "magistral-medium-2506", "", true},
		{"https://api.mistral.ai", "mistral-small-2603", "none", false},
		{"https://api.mistral.ai", "mistral-large-2512", "", false},
		{"https://api.mistral.ai", "mistral-large-3", "", false},
		{"https://api.mistral.ai", "mistral-medium-3-1-2508", "", false},
		{"https://api.mistral.ai", "labs-devstral-small-2512", "", false},
		{"https://api.mistral.ai", "codestral-latest", "", false},
		{"https://api.mistral.ai", "open-mistral-nemo", "", false},
	} {
		p, err := New("mistral", config.ProviderConfig{BaseURL: tc.host, APIKey: "test-key"})
		if err != nil {
			t.Fatal(err)
		}
		req := &models.ChatCompletionRequest{Model: tc.model, Messages: []models.Message{{Role: "assistant", Content: json.RawMessage(`"391"`), ReasoningContent: "Let me think."}}}
		if tc.effort != "" {
			req.Extra = map[string]json.RawMessage{"reasoning_effort": json.RawMessage(`"` + tc.effort + `"`)}
		}
		out := p.prepareChatRequest(req, false)
		sent, _ := json.Marshal(&out)
		if back := strings.Contains(string(sent), `"type":"thinking"`); back != tc.back || strings.Contains(string(sent), "reasoning_content") {
			t.Errorf("%s at %s, effort %q: sent %s", tc.model, tc.host, tc.effort, sent)
		}
	}
}
