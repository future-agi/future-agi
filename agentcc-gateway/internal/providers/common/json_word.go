package common

import (
	"encoding/json"
	"slices"
	"strings"

	"github.com/futureagi/agentcc-gateway/internal/models"
)

const answerInJSON = `"Answer in JSON."`

// WithJSONWord is messages, those of req as they go out, for an API that takes the
// response format json_object only when a message has the word "json", as OpenAI and
// Azure OpenAI do. Gemini has no such rule for its responseMimeType, so a client of its
// API cannot know it, and gets a short system message with the word when none has it.
// Every other client's messages stay as they are.
// https://developers.openai.com/api/docs/guides/structured-outputs (JSON mode)
// https://learn.microsoft.com/azure/foundry/openai/how-to/json-mode
func WithJSONWord(req *models.ChatCompletionRequest, messages []models.Message) []models.Message {
	if req.TranslatedFrom != "google" || req.ResponseFormat == nil || req.ResponseFormat.Type != "json_object" ||
		slices.ContainsFunc(messages, hasJSONWord) {
		return messages
	}
	at := slices.IndexFunc(messages, func(m models.Message) bool { return m.Role != "system" })
	if at < 0 {
		at = len(messages)
	}
	// The caller's list may be sent elsewhere too.
	return slices.Insert(slices.Clone(messages), at, models.Message{Role: "system", Content: json.RawMessage(answerInJSON)})
}

func hasJSONWord(m models.Message) bool {
	has := func(text string) bool { return strings.Contains(strings.ToLower(text), "json") }
	content := m.ParsedContent()
	return has(content.Text) || slices.ContainsFunc(content.Parts, func(p models.ContentPartSummary) bool { return has(p.Text) })
}
