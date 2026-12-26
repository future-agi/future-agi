package openai

import (
	"encoding/json"
	"regexp"
	"slices"
	"strings"

	"github.com/futureagi/agentcc-gateway/internal/models"
)

// withoutReasoning matches the models of Mistral that are known not to reason: those for
// code, small devices, pictures and sound, and what came before Mistral Small 4, Medium 3.5
// and Large 4, except Magistral.
// https://docs.mistral.ai/models
var withoutReasoning = regexp.MustCompile(`(?i)(codestral|devstral|ministral|pixtral|voxtral)|^open-|^mistral-(tiny|nemo|saba)|` +
	`^mistral-(small|medium|large)-(2[0-5]\d\d|3-[0-2](-2[0-5]\d\d)?)$|^mistral-large-3$`)

func (p *Provider) isMistral() bool {
	return strings.HasSuffix(p.baseURLHost, ".mistral.ai") || strings.EqualFold(strings.TrimSpace(p.configType), "mistral")
}

// giveThinkingBack writes the reasoning_content of earlier answers as Mistral wants it
// back: as the first part of their content. It has no field of that name, and refuses a
// message with one. A request that asks for no reasoning goes without, and so does one to
// a model that has none. Others reason also when nothing is said about it.
// https://docs.mistral.ai/capabilities/reasoning (Multi-turn conversations)
func giveThinkingBack(req *models.ChatCompletionRequest) {
	if !slices.ContainsFunc(req.Messages, func(m models.Message) bool { return m.ReasoningContent != "" }) {
		return
	}
	reasons := reasoningEffort(req) != effortNone && !withoutReasoning.MatchString(req.Model)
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
