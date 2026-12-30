package openai

import (
	"encoding/json"
	"strings"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/models"
)

// A Gemini client that asks for JSON without the word gets an answer from OpenAI, on chat
// completions and over the Responses API. Another server's request stays as it was.
func TestJSONWordGoesToOpenAI(t *testing.T) {
	request := func(from string) *models.ChatCompletionRequest {
		return &models.ChatCompletionRequest{Model: "gpt-4o", TranslatedFrom: from, ResponseFormat: &models.ResponseFormat{Type: "json_object"},
			Messages: []models.Message{{Role: "user", Content: json.RawMessage(`"Two colors."`)}}}
	}
	for _, tc := range []struct {
		name, from string
		official   bool
		want       bool
	}{
		{"a Gemini client at OpenAI", "google", true, true},
		{"a chat client at OpenAI", "", true, false},
		{"a Gemini client at another server", "google", false, false},
	} {
		for _, stream := range []bool{false, true} {
			sent := (&Provider{openAIAPI: tc.official}).prepareChatRequest(request(tc.from), stream)
			raw, err := json.Marshal(sent.Messages)
			if err != nil {
				t.Fatal(err)
			}
			if got := strings.Contains(string(raw), "JSON"); got != tc.want {
				t.Errorf("%s, stream %v: the word is there = %v, want %v: %s", tc.name, stream, got, tc.want, raw)
			}
		}
	}
	for from, want := range map[string]bool{"google": true, "": false} {
		over, apiErr := toResponsesRequest(request(from), false)
		if apiErr != nil {
			t.Fatal(apiErr)
		}
		raw, _ := json.Marshal(over.Input)
		if got := strings.Contains(string(raw), "JSON"); got != want {
			t.Errorf("over Responses, from %q: the word is there = %v, want %v: %s", from, got, want, raw)
		}
	}
}
