package models

import (
	"encoding/json"
	"reflect"
	"slices"
	"strings"
	"unicode/utf8"
)

// Clone is a copy of the request that shares no memory with it: the request as
// encoding and decoding it gives it. A message with nothing but a role, a name
// and content is copied directly, because decoding a long list needs many times
// its memory. Each other message and all other fields go through JSON, so a new
// field cannot be forgotten here. Message.Option and Message.Sample, which no
// JSON has, are copied too.
func (r *ChatCompletionRequest) Clone() (*ChatCompletionRequest, error) {
	if r == nil {
		return nil, nil
	}
	out, err := r.cloneJSON()
	if err != nil {
		return nil, err
	}
	for i := range min(len(out.Messages), len(r.Messages)) {
		out.Messages[i].Option, out.Messages[i].Sample = r.Messages[i].Option, r.Messages[i].Sample
	}
	return out, nil
}

func (r *ChatCompletionRequest) cloneJSON() (*ChatCompletionRequest, error) {
	rest, separate := *r, !r.extraMessages()
	if separate {
		rest.Messages = nil
	}
	data, err := json.Marshal(&rest)
	if err != nil {
		return nil, err
	}
	var out ChatCompletionRequest
	if err := json.Unmarshal(data, &out); err != nil {
		return nil, err
	}
	if !separate || r.Messages == nil {
		return &out, nil
	}
	out.Messages = make([]Message, 0, len(r.Messages))
	entries := 0
	for i := 0; i < len(r.Messages); {
		if m := r.Messages[i]; m.onlyContent() {
			out.Messages = append(out.Messages, Message{Role: m.Role, Name: m.Name, Content: cloneContent(m.Content, &entries)})
			i++
			continue
		}
		// A few at a time, because their JSON is in memory too.
		end := i + 1
		for end < len(r.Messages) && end-i < 100 && !r.Messages[end].onlyContent() {
			end++
		}
		data, err := json.Marshal(r.Messages[i:end])
		if err != nil {
			return nil, err
		}
		if err := checkJSONDepth(data, maxJSONNestingDepth-1); err != nil {
			return nil, err
		}
		messages, hasUnknown, err := decodeMessagesWithWireCheck(data, out.Messages, &entries)
		if err != nil {
			return nil, err
		}
		out.Messages, i = messages, end
		out.HasUnknownMessageFields = out.HasUnknownMessageFields || hasUnknown
	}
	return &out, nil
}

// Clone is a copy of the answer for a check: the answer as encoding and decoding it
// gives it. A content that is one text can be long, so the copy has the same bytes
// (encodedText): nobody writes into a content, a new one takes its place. All other
// fields share no memory with the answer. They go through JSON, so a new field cannot be
// forgotten here. Choice.MessageTexts, which no JSON has, are copied too.
func (r *ChatCompletionResponse) Clone() (*ChatCompletionResponse, error) {
	if r == nil {
		return nil, nil
	}
	rest, texts := *r, make([]json.RawMessage, len(r.Choices))
	if !hasField(r.Extra, "choices") {
		rest.Choices = slices.Clone(r.Choices)
		for i := range rest.Choices {
			content := &rest.Choices[i].Message.Content
			if len(*content) == 0 || (*content)[0] != '"' {
				continue
			}
			var err error
			if texts[i], err = encodedText(*content); err != nil {
				return nil, err
			}
			*content = nil
		}
	}
	data, err := json.Marshal(&rest)
	if err != nil {
		return nil, err
	}
	var out ChatCompletionResponse
	if err := json.Unmarshal(data, &out); err != nil {
		return nil, err
	}
	for i := range min(len(out.Choices), len(r.Choices)) {
		if texts[i] != nil {
			out.Choices[i].Message.Content = texts[i]
		}
		out.Choices[i].MessageTexts = slices.Clone(r.Choices[i].MessageTexts)
	}
	return &out, nil
}

// encodedText is content, which begins like a text, with the bytes that encoding gives it.
// That is content itself when encoding changes nothing, without room to append to it.
func encodedText(content json.RawMessage) (json.RawMessage, error) {
	if isEncodedText(content) {
		return slices.Clip(content), nil
	}
	return json.Marshal(content)
}

// isEncodedText says whether content is one JSON text that encoding does not change. It
// reads a long text much faster than JSON does.
func isEncodedText(content []byte) bool {
	if len(content) == 0 || content[0] != '"' {
		return false
	}
	for i := 1; i < len(content); i++ {
		c := content[i]
		if !lookAt[c] {
			continue
		}
		switch c {
		case '"':
			return i == len(content)-1
		case '\\':
			n := escapeLen(content[i+1:])
			if n == 0 {
				return false
			}
			i += n
		case 0xE2: // encoding escapes U+2028 and U+2029
			if i+2 < len(content) && content[i+1] == 0x80 && content[i+2]&^1 == 0xA8 {
				return false
			}
		default: // a control character is an error, and encoding escapes the others
			return false
		}
	}
	return false
}

// lookAt has the bytes that a JSON text cannot always have as they are.
var lookAt = func() (at [256]bool) {
	for c := range 0x20 {
		at[c] = true
	}
	for _, c := range []byte("\"\\<>&\xE2") {
		at[c] = true
	}
	return at
}()

// escapeLen is the length of the escape that rest begins with, without its backslash; 0
// when it is none.
func escapeLen(rest []byte) int {
	if len(rest) == 0 {
		return 0
	}
	switch rest[0] {
	case 'b', 'f', 'n', 'r', 't', '\\', '/', '"':
		return 1
	case 'u':
		if len(rest) < 5 {
			return 0
		}
		for _, c := range rest[1:5] {
			if (c < '0' || c > '9') && (c|0x20 < 'a' || c|0x20 > 'f') {
				return 0
			}
		}
		return 5
	}
	return 0
}

// extraMessages says whether an extra field takes the place of the messages
// when the request is encoded.
func (r *ChatCompletionRequest) extraMessages() bool {
	return hasField(r.Extra, "messages")
}

// hasField says whether extra has a field that decoding takes for the one of this name.
func hasField(extra map[string]json.RawMessage, field string) bool {
	for name := range extra {
		if strings.EqualFold(name, field) {
			return true
		}
	}
	return false
}

// onlyContent says whether m has nothing but a role, a name and content, and
// encoding and decoding it would give the same text.
func (m Message) onlyContent() bool {
	if !utf8.ValidString(m.Role) || !utf8.ValidString(m.Name) || len(m.Content) > 0 && !json.Valid(m.Content) ||
		checkJSONDepth(m.Content, maxJSONNestingDepth-3) != nil { // it is in a message, in the list, in the request
		return false
	}
	m.Role, m.Name, m.Content, m.Option, m.Sample = "", "", nil, false, false
	return reflect.ValueOf(&m).Elem().IsZero()
}

// cloneContent is a copy of a message's content, which is valid JSON, with the
// bytes that encoding and decoding the message gives it. entries counts the
// messages of the copy that have an entry (maxRequestEntries).
func cloneContent(content json.RawMessage, entries *int) json.RawMessage {
	if len(content) == 0 {
		return nil
	}
	// Not the original bytes: the views compare bytes with what they were built from.
	content, _ = json.Marshal(content)
	if content[0] != '[' && content[0] != '{' {
		return content
	}
	content = OneKeyPerField(content, ContentPartShape)
	if *entries < maxRequestEntries && registerContentCache(content) {
		*entries++
	}
	return content
}
