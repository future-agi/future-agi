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

// contentString is raw as a string, and whether it is one (or null, the empty
// string). A list, which can hold megabytes of image data, is not decoded.
func contentString(raw json.RawMessage) (s string, ok bool) {
	if pos := skipJSONWS(raw, 0); pos == len(raw) || raw[pos] == '[' {
		return "", false
	}
	return s, json.Unmarshal(raw, &s) == nil
}

// ContentText is the text of a message's content: a string itself, or the text
// of its text parts joined with a space. ok is false when the content holds no
// text.
func ContentText(raw json.RawMessage) (string, bool) {
	if s, ok := contentString(raw); ok {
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

// RewriteContent is raw, a message's content, with rewrite applied to each text
// that ContentText reads. changed is false, and raw itself is returned, when
// rewrite changed none.
func RewriteContent(raw json.RawMessage, rewrite func(text string) string) (content json.RawMessage, changed bool) {
	if s, ok := contentString(raw); ok {
		text := s
		if s != "" {
			text = rewrite(s)
		}
		if text == s {
			return raw, false
		}
		out, err := json.Marshal(text)
		return out, err == nil
	}
	read, _ := TextParts(raw)
	var parts []json.RawMessage
	for i, p := range read {
		if !p.IsText() || p.Text == "" {
			continue
		}
		text := rewrite(p.Text)
		if text == p.Text {
			continue
		}
		if parts == nil && json.Unmarshal(raw, &parts) != nil {
			return raw, false
		}
		if part, err := SetPartText(parts[i], text); err == nil { // a part with a text is an object
			parts[i] = part
		}
	}
	if parts == nil {
		return raw, false
	}
	out, err := json.Marshal(parts)
	return out, err == nil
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
