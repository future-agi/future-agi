package guardrails

import (
	"context"
	"encoding/json"
	"sort"
	"strings"

	"github.com/futureagi/agentcc-gateway/internal/models"
)

// TextEdit is a match in a text a check reads, its bytes [Start, End), and
// the token that replaces it.
type TextEdit struct {
	Start, End int
	Token      string
}

// RewriteMessage replaces what find matches in the text a check reads in m
// (MessageText), each match where it is: in the content (RewriteContent) and
// in the arguments of each tool call m makes (RewriteArguments), which stay
// JSON when they are. find gets each text once and returns its matches.
func RewriteMessage(ctx context.Context, m *models.Message, find func(text string) []TextEdit) {
	if content, changed := RewriteContent(m.Content, find); changed {
		m.Content = content
	}
	for i := range m.ToolCalls {
		call := &m.ToolCalls[i].Function
		arguments, changed := RewriteArguments(ctx, call.Arguments, func(t ArgumentText) ArgumentText {
			return t.withEdits(find(t.Text()))
		})
		if changed {
			call.Arguments = arguments
		}
	}
}

// RewriteContent is a message's content with what find matches in its text
// (ContentText) replaced: in the string, or in the text parts it is in. A
// match that runs over several text parts is replaced in the first and taken
// out of the others. Every other part, and every other field of a text part,
// is kept. When find matches nothing, raw is returned as given and changed
// is false.
func RewriteContent(raw json.RawMessage, find func(text string) []TextEdit) (content json.RawMessage, changed bool) {
	text, ok := ContentText(raw)
	if !ok || text == "" {
		return raw, false
	}
	edits := mergeEdits(text, find(text))
	rewritten := applyEdits(text, edits)
	if rewritten == text {
		return raw, false
	}
	if parts, ok := rewriteTextParts(raw, text, edits); ok {
		return parts, true
	}
	return marshalText(rewritten), true
}

// rewriteTextParts is raw, a list of content parts whose text is text, with
// edits, which do not overlap, made in the text parts. ok is false when raw
// is not such a list.
func rewriteTextParts(raw json.RawMessage, text string, edits []TextEdit) (content json.RawMessage, ok bool) {
	var parts []json.RawMessage
	if json.Unmarshal(raw, &parts) != nil {
		return nil, false
	}
	next := 0 // where the next text part starts in text
	for i, rawPart := range parts {
		// Read as ContentText reads it, whatever the case of the keys.
		var part struct {
			Type string `json:"type"`
			Text string `json:"text"`
		}
		if json.Unmarshal(rawPart, &part) != nil {
			return nil, false
		}
		if part.Type != "text" || part.Text == "" {
			continue
		}
		start, end := next, next+len(part.Text)
		next = end + 1 // the space between two parts
		if end > len(text) || text[start:end] != part.Text {
			return nil, false
		}
		// The edits are in order: one that ends before this part reaches no
		// later one.
		for len(edits) > 0 && edits[0].End <= start {
			edits = edits[1:]
		}
		var own []TextEdit
		for _, e := range edits {
			if e.Start >= end {
				break
			}
			edit := TextEdit{Start: max(e.Start, start) - start, End: min(e.End, end) - start}
			if e.Start >= start-1 {
				edit.Token = e.Token
			}
			own = append(own, edit)
		}
		if len(own) == 0 {
			continue
		}
		var fields map[string]json.RawMessage
		if json.Unmarshal(rawPart, &fields) != nil {
			return nil, false
		}
		for key := range fields {
			if strings.EqualFold(key, "text") {
				delete(fields, key)
			}
		}
		fields["text"] = marshalText(applyEdits(part.Text, own))
		encoded, err := json.Marshal(fields)
		if err != nil {
			return nil, false
		}
		parts[i] = encoded
	}
	encoded, err := json.Marshal(parts)
	return encoded, err == nil
}

// withEdits is a with edits, matches in a.Text(), made: a match in the key
// rewrites the key; a match that runs from the key into the value (a keyword
// and what follows it) rewrites the value's part of it, so the key stays;
// any other match rewrites the value.
func (a ArgumentText) withEdits(edits []TextEdit) ArgumentText {
	keyEnd, valueStart := len(a.Key), len(a.Text())
	switch {
	case a.HasValue && a.Key != "":
		valueStart = keyEnd + len(": ")
	case a.HasValue:
		keyEnd, valueStart = 0, 0
	}
	var inKey, inValue []TextEdit
	for _, e := range edits {
		switch {
		case e.End > valueStart:
			inValue = append(inValue, TextEdit{Start: max(e.Start, valueStart) - valueStart, End: e.End - valueStart, Token: e.Token})
		case e.Start < keyEnd:
			inKey = append(inKey, TextEdit{Start: e.Start, End: min(e.End, keyEnd), Token: e.Token})
		}
	}
	a.Key = applyEdits(a.Key, mergeEdits(a.Key, inKey))
	a.Value = applyEdits(a.Value, mergeEdits(a.Value, inValue))
	return a
}

// mergeEdits is edits, matches in text, in order and without overlaps: the
// ones that overlap become one, replaced by the token of the match that
// starts first (the longest, of those that start together), so no fragment
// of a match is left behind. Empty matches are dropped.
func mergeEdits(text string, edits []TextEdit) []TextEdit {
	sorted := make([]TextEdit, 0, len(edits))
	for _, e := range edits {
		if e.Start >= 0 && e.End > e.Start && e.End <= len(text) {
			sorted = append(sorted, e)
		}
	}
	sort.SliceStable(sorted, func(i, j int) bool {
		if sorted[i].Start != sorted[j].Start {
			return sorted[i].Start < sorted[j].Start
		}
		return sorted[i].End > sorted[j].End
	})
	merged := sorted[:0]
	for _, e := range sorted {
		if n := len(merged); n > 0 && e.Start < merged[n-1].End {
			merged[n-1].End = max(merged[n-1].End, e.End)
			continue
		}
		merged = append(merged, e)
	}
	return merged
}

// applyEdits is text with edits made. They are in order and do not overlap
// (mergeEdits).
func applyEdits(text string, edits []TextEdit) string {
	if len(edits) == 0 {
		return text
	}
	var b strings.Builder
	b.Grow(len(text))
	pos := 0
	for _, e := range edits {
		b.WriteString(text[pos:e.Start])
		b.WriteString(e.Token)
		pos = e.End
	}
	b.WriteString(text[pos:])
	return b.String()
}
