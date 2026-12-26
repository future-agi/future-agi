package models

import (
	"bytes"
	"encoding/json"
	"strings"
)

// Mistral writes the content of an answer with reasoning as a list of parts, whole and
// streamed: {"type":"thinking","thinking":[{"type":"text","text":"…"}]} and
// {"type":"text","text":"…"}. In a stream one piece can hold the end of the thinking and
// the beginning of the text.
// https://docs.mistral.ai/capabilities/reasoning (Handling thinking chunks)

// answerParts reads such a content. ok is false for any other one, also for a list with
// a part of another kind, such as a picture.
func answerParts(raw json.RawMessage) (text, reasoning string, ok bool) {
	if raw = bytes.TrimSpace(raw); len(raw) == 0 || raw[0] != '[' {
		return "", "", false
	}
	var parts []struct {
		Type     string          `json:"type"`
		Text     string          `json:"text"`
		Thinking json.RawMessage `json:"thinking"`
	}
	if json.Unmarshal(raw, &parts) != nil {
		return "", "", false
	}
	var said, thought strings.Builder
	for _, part := range parts {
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
			return "", "", false
		}
	}
	return said.String(), thought.String(), true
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
		if !ok {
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
	if text, _, ok := answerParts(content); ok {
		return text
	}
	return string(content)
}
