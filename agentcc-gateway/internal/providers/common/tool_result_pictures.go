package common

import (
	"encoding/json"
	"slices"
	"strings"

	"github.com/futureagi/agentcc-gateway/internal/models"
)

// PicturesAfterToolResults is messages for an upstream whose tool messages take
// text only: a picture or another file in a tool result moves into the user
// message that follows the results, under the id of its call. takes says which parts
// the adapter has a place for there, nil for all: of another one nothing is said. The
// list is a copy when something moves, and messages itself otherwise.
func PicturesAfterToolResults(messages []models.Message, takes func(part json.RawMessage) bool) []models.Message {
	if !slices.ContainsFunc(messages, func(m models.Message) bool { return m.Role == "tool" && models.HasMedia(m) }) {
		return messages
	}
	out := make([]models.Message, 0, len(messages)+1)
	var moved []json.RawMessage
	for _, m := range messages {
		if m.Role == "tool" {
			if models.HasMedia(m) {
				text, media := SplitMedia(m.Content)
				media = slices.DeleteFunc(media, func(part json.RawMessage) bool { return takes != nil && !takes(part) })
				if len(media) > 0 {
					moved = append(append(moved, textPart("From the result of tool call "+m.ToolCallID+":")), media...)
					if text == "" {
						text = "The result is in the next message."
					}
				}
				m.Content, _ = json.Marshal(text)
			}
			out = append(out, m)
			continue
		}
		if len(moved) > 0 {
			if m.Role == "user" {
				m.Content = joinParts(moved, m.Content)
			} else {
				out = append(out, models.Message{Role: "user", Content: joinParts(moved, nil)})
			}
			moved = nil
		}
		out = append(out, m)
	}
	if len(moved) > 0 {
		out = append(out, models.Message{Role: "user", Content: joinParts(moved, nil)})
	}
	return out
}

// SplitMedia is the text of a tool result, and its pictures and files. The texts that
// one of them stood between are joined with a space, as the guardrails read them
// (models.ContentText): what they let through is what the provider gets.
func SplitMedia(content json.RawMessage) (text string, media []json.RawMessage) {
	var parts []json.RawMessage
	if json.Unmarshal(content, &parts) != nil {
		return "", nil
	}
	var texts []string
	for _, raw := range parts {
		var part struct {
			Type string `json:"type"`
			Text string `json:"text"`
		}
		if json.Unmarshal(raw, &part) == nil && part.Type == "text" {
			if part.Text != "" {
				texts = append(texts, part.Text)
			}
			continue
		}
		media = append(media, raw)
	}
	return strings.Join(texts, " "), media
}

func textPart(text string) json.RawMessage {
	raw, _ := json.Marshal(map[string]string{"type": "text", "text": text})
	return raw
}

func joinParts(first []json.RawMessage, content json.RawMessage) json.RawMessage {
	parts := slices.Clone(first)
	var text string
	var rest []json.RawMessage
	if json.Unmarshal(content, &text) == nil {
		if text != "" {
			parts = append(parts, textPart(text))
		}
	} else if json.Unmarshal(content, &rest) == nil {
		parts = append(parts, rest...)
	}
	raw, _ := json.Marshal(parts)
	return raw
}

// ChatCompletionsRouteDrops names what a request from another dialect loses on
// its way to a chat completions API. Such an answer is marked in the cache; one
// that lost nothing, and a caller's own chat request, is not.
func ChatCompletionsRouteDrops(req *models.ChatCompletionRequest) (models.ChatRoute, []string) {
	if req.TranslatedFrom == "" {
		return "", nil
	}
	drops := models.OmittedParams(models.RouteChat, req)
	if len(drops) == 0 {
		return "", nil
	}
	return models.RouteChat, drops
}
