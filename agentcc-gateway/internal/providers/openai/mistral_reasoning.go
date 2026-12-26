package openai

import (
	"encoding/json"
	"slices"
	"strings"

	"github.com/futureagi/agentcc-gateway/internal/models"
)

func (p *Provider) isMistral() bool {
	return p.baseURLHost == "api.mistral.ai" || strings.EqualFold(strings.TrimSpace(p.configType), "mistral")
}

// giveThinkingBack writes the reasoning_content of earlier answers as Mistral wants it
// back: as the first part of their content. It has no field of that name, and refuses a
// message with one. A request that asks for no reasoning goes without.
// https://docs.mistral.ai/capabilities/reasoning (Multi-turn conversations)
func giveThinkingBack(req *models.ChatCompletionRequest) {
	if !slices.ContainsFunc(req.Messages, func(m models.Message) bool { return m.ReasoningContent != "" }) {
		return
	}
	effort := reasoningEffort(req)
	reasons := effort != "" && effort != effortNone
	req.Messages = slices.Clone(req.Messages) // the caller's list may be sent elsewhere too
	for i := range req.Messages {
		m := &req.Messages[i]
		thought := m.ReasoningContent
		m.ReasoningContent = ""
		if thought == "" || !reasons || m.Role != "assistant" {
			continue
		}
		parts := []any{map[string]any{"type": "thinking", "thinking": []any{map[string]string{"type": "text", "text": thought}}}}
		var text string
		var list []json.RawMessage
		switch {
		case len(m.Content) == 0:
		case json.Unmarshal(m.Content, &text) == nil:
			if text != "" {
				parts = append(parts, map[string]string{"type": "text", "text": text})
			}
		case json.Unmarshal(m.Content, &list) == nil:
			for _, part := range list {
				parts = append(parts, part)
			}
		}
		m.Content, _ = json.Marshal(parts)
	}
}
