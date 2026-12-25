package common

import (
	"encoding/json"
	"slices"
	"strings"

	"github.com/futureagi/agentcc-gateway/internal/models"
)

// PicturesAfterToolResults is messages for an upstream whose tool messages take
// text only: a picture or another file in a tool result moves into the user
// message that follows the results, under the id of its call. The list is a copy
// when something moves, and messages itself otherwise.
func PicturesAfterToolResults(messages []models.Message) []models.Message {
	if !slices.ContainsFunc(messages, func(m models.Message) bool { return m.Role == "tool" && HasMedia(m) }) {
		return messages
	}
	out := make([]models.Message, 0, len(messages)+1)
	var moved []json.RawMessage
	for _, m := range messages {
		if m.Role == "tool" {
			if HasMedia(m) {
				text, media := splitMedia(m.Content)
				if text == "" {
					text = "The result is in the next message."
				}
				m.Content, _ = json.Marshal(text)
				moved = append(append(moved, textPart("From the result of tool call "+m.ToolCallID+":")), media...)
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

// HasMedia reports whether m's content has a part that is not text.
func HasMedia(m models.Message) bool {
	content := m.ParsedContent()
	return content.Kind == models.ContentKindParts && slices.ContainsFunc(content.Parts, func(p models.ContentPartSummary) bool {
		return p.Type == "image_url" || p.Type == "file" || p.Type == "input_audio"
	})
}

func splitMedia(content json.RawMessage) (text string, media []json.RawMessage) {
	var parts []json.RawMessage
	if json.Unmarshal(content, &parts) != nil {
		return "", nil
	}
	var b strings.Builder
	for _, raw := range parts {
		var part struct {
			Type string `json:"type"`
			Text string `json:"text"`
		}
		if json.Unmarshal(raw, &part) == nil && part.Type == "text" {
			b.WriteString(part.Text)
			continue
		}
		media = append(media, raw)
	}
	return b.String(), media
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
