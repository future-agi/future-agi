package models

import (
	"bytes"
	"encoding/json"
	"log/slog"
	"strings"
)

// Mistral writes the content of an answer with reasoning as a list of parts, whole and
// streamed: {"type":"thinking","thinking":[{"type":"text","text":"…"}]} and
// {"type":"text","text":"…"}. In a stream one piece can hold the end of the thinking and
// the beginning of the text.
// https://docs.mistral.ai/capabilities/reasoning (Handling thinking chunks)

// answerParts reads such a content. ok is false for one that is no list. A part of
// another kind, such as a picture, has no place in either of them.
func answerParts(raw json.RawMessage) (text, reasoning string, ok bool) {
	if raw = bytes.TrimSpace(raw); len(raw) == 0 || raw[0] != '[' {
		return "", "", false
	}
	var parts []json.RawMessage
	if json.Unmarshal(raw, &parts) != nil {
		return "", "", false
	}
	var said, thought strings.Builder
	var omitted int
	var omittedKinds []string
	var seenKinds map[string]struct{}
	for _, raw := range parts {
		var part struct {
			Type     string          `json:"type"`
			Text     string          `json:"text"`
			Thinking json.RawMessage `json:"thinking"`
		}
		if json.Unmarshal(raw, &part) != nil && json.Unmarshal(raw, &part.Text) == nil {
			part.Type = "text" // a bare string
		}
		switch part.Type {
		case "text":
			said.WriteString(part.Text)
		case "thinking":
			var pieces []struct {
				Text string `json:"text"`
			}
			_ = json.Unmarshal(part.Thinking, &pieces)
			for _, piece := range pieces {
				thought.WriteString(piece.Text)
			}
		case "reference": // the numbers of the sources of the text beside it
		default:
			omitted++
			kind := partKindOf(part.Type)
			if seenKinds == nil {
				seenKinds = make(map[string]struct{})
			}
			if _, seen := seenKinds[kind]; !seen {
				seenKinds[kind] = struct{}{}
				omittedKinds = append(omittedKinds, kind)
			}
		}
	}
	if omitted > 0 {
		slog.Warn(
			"parts of an answer are of a kind that is not read, and are left out",
			"count", omitted,
			"kinds", omittedKinds,
		)
	}
	return said.String(), thought.String(), true
}

// partKindOf is a provider's name for a kind of part, for the log.
func partKindOf(kind string) string {
	if len(kind) == 0 || len(kind) > 40 || strings.Trim(kind, "abcdefghijklmnopqrstuvwxyz_") != "" {
		return "unknown"
	}
	return kind
}

// UnmarshalJSON reads a piece of a stream. One whose content is a list of parts is read
// as its text, and its thinking as reasoning_content.
func (d *Delta) UnmarshalJSON(data []byte) error {
	type plain Delta
	var read plain
	err := json.Unmarshal(data, &read)
	if err != nil {
		listed := struct {
			*plain
			Content json.RawMessage `json:"content"`
		}{plain: &read}
		read = plain{}
		if json.Unmarshal(data, &listed) != nil {
			return err
		}
		text, reasoning, ok := answerParts(listed.Content)
		if !ok {
			return err
		}
		if text != "" {
			read.Content = &text
		}
		if reasoning != "" && read.ReasoningContent == nil {
			read.ReasoningContent = &reasoning
		}
	}
	*d = Delta(read)
	return nil
}

// JoinAnswerParts gives each message of r whose content is a list of parts that text as
// one, for a client of an API that has no such list. A chat client gets it as it came.
func (r *ChatCompletionResponse) JoinAnswerParts() {
	if r == nil {
		return
	}
	for i := range r.Choices {
		m := &r.Choices[i].Message
		text, reasoning, ok := answerParts(m.Content)
		if !ok || text == "" && reasoning == "" {
			continue
		}
		m.Content, _ = json.Marshal(text)
		if m.ReasoningContent == "" {
			m.ReasoningContent = reasoning
		}
	}
}

// AnswerText is the text of an answer's content, where only a text can stand.
func AnswerText(content json.RawMessage) string {
	var text string
	if json.Unmarshal(content, &text) == nil {
		return text
	}
	if text, reasoning, _ := answerParts(content); text != "" || reasoning != "" {
		return text
	}
	return string(content)
}
