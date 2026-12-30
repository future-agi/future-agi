package models

import (
	"bytes"
	"encoding/json"
	"strings"
)

// ExtractedContent breaks an OpenAI-shaped message.content (string or content-part
// array) into concatenated visible text, extracted thinking text (including Mistral
// nested thinking arrays), and any preserved non-text parts (images, audio, files,
// references).
type ExtractedContent struct {
	Text         string
	Reasoning    string
	NonTextParts []json.RawMessage
	IsArray      bool
}

// ExtractContentParts parses a raw JSON message content value without losing visible
// text that appears alongside non-text or thinking parts.
func ExtractContentParts(raw json.RawMessage) ExtractedContent {
	trimmed := bytes.TrimSpace(raw)
	if len(trimmed) == 0 || bytes.Equal(trimmed, []byte("null")) {
		return ExtractedContent{}
	}
	var plain string
	if json.Unmarshal(trimmed, &plain) == nil {
		return ExtractedContent{Text: plain}
	}
	var items []json.RawMessage
	if json.Unmarshal(trimmed, &items) != nil {
		return ExtractedContent{}
	}
	var textBuf, reasonBuf strings.Builder
	var nonText []json.RawMessage
	for _, item := range items {
		var bare string
		if json.Unmarshal(item, &bare) == nil {
			textBuf.WriteString(bare)
			continue
		}
		var p struct {
			Type     string          `json:"type"`
			Text     string          `json:"text"`
			Thinking json.RawMessage `json:"thinking"`
		}
		if json.Unmarshal(item, &p) != nil {
			nonText = append(nonText, item)
			continue
		}
		switch p.Type {
		case "text", "output_text", "input_text":
			textBuf.WriteString(p.Text)
		case "thinking":
			reasonBuf.WriteString(extractThinkingPayload(p.Thinking))
		default:
			nonText = append(nonText, item)
		}
	}
	return ExtractedContent{
		Text:         textBuf.String(),
		Reasoning:    reasonBuf.String(),
		NonTextParts: nonText,
		IsArray:      true,
	}
}

func extractThinkingPayload(raw json.RawMessage) string {
	trimmed := bytes.TrimSpace(raw)
	if len(trimmed) == 0 || bytes.Equal(trimmed, []byte("null")) {
		return ""
	}
	var s string
	if json.Unmarshal(trimmed, &s) == nil {
		return s
	}
	var nested []struct {
		Type string `json:"type"`
		Text string `json:"text"`
	}
	if json.Unmarshal(trimmed, &nested) == nil {
		var sb strings.Builder
		for _, n := range nested {
			if n.Text != "" {
				sb.WriteString(n.Text)
			}
		}
		return sb.String()
	}
	return ""
}
