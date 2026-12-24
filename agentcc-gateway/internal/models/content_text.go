package models

import (
	"encoding/json"
	"errors"
	"strings"
)

// TextPart is what a reader of text sees of one part of a content value.
type TextPart struct {
	Type string `json:"type"`
	Text string `json:"text"`
}

// IsText says whether the part is a text part. A part that names no type can
// only be read as text.
func (p TextPart) IsText() bool { return p.Type == "text" || p.Type == "" }

// TextParts reads raw, a content value that is a list of parts: one TextPart
// for each part, in order. A field of another JSON type, or a part that is not
// an object, reads as empty and does not stop the parts around it from being
// read. ok is false when raw is not a list.
func TextParts(raw json.RawMessage) (parts []TextPart, ok bool) {
	err := json.Unmarshal(raw, &parts)
	var mismatch *json.UnmarshalTypeError
	if err != nil && !errors.As(err, &mismatch) {
		return nil, false
	}
	return parts, parts != nil
}

// ContentText is the text of a message's content: a string itself, or the text
// of its text parts joined with a space. ok is false when the content holds no
// text.
func ContentText(raw json.RawMessage) (string, bool) {
	if len(raw) == 0 {
		return "", false
	}
	var s string
	if json.Unmarshal(raw, &s) == nil {
		return s, true
	}
	parts, _ := TextParts(raw)
	var texts []string
	for _, p := range parts {
		if p.IsText() && p.Text != "" {
			texts = append(texts, p.Text)
		}
	}
	return strings.Join(texts, " "), len(texts) > 0
}

// SetPartText is part, an object, with text as its only text.
func SetPartText(part json.RawMessage, text string) (json.RawMessage, error) {
	var fields map[string]json.RawMessage
	if err := json.Unmarshal(part, &fields); err != nil {
		return nil, err
	}
	if fields == nil {
		return nil, errors.New("the part is not an object")
	}
	for k := range fields {
		if strings.EqualFold(k, "text") {
			delete(fields, k)
		}
	}
	value, err := json.Marshal(text)
	if err != nil {
		return nil, err
	}
	fields["text"] = value
	return json.Marshal(fields)
}
