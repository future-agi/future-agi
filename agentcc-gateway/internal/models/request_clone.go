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
// field cannot be forgotten here.
func (r *ChatCompletionRequest) Clone() (*ChatCompletionRequest, error) {
	if r == nil {
		return nil, nil
	}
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
		return out.withMarksOf(r), nil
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
	return out.withMarksOf(r), nil
}

// withMarksOf gives the copy the cache marks of the original, which have no field in
// the JSON of a chat request.
func (r *ChatCompletionRequest) withMarksOf(original *ChatCompletionRequest) *ChatCompletionRequest {
	for i := range min(len(r.Messages), len(original.Messages)) {
		r.Messages[i].CacheMarks = slices.Clone(original.Messages[i].CacheMarks)
	}
	for i := range min(len(r.Tools), len(original.Tools)) {
		r.Tools[i].CacheMark = original.Tools[i].CacheMark // never written to
	}
	return r
}

// extraMessages says whether an extra field takes the place of the messages
// when the request is encoded.
func (r *ChatCompletionRequest) extraMessages() bool {
	for name := range r.Extra {
		if strings.EqualFold(name, "messages") {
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
	m.Role, m.Name, m.Content, m.CacheMarks = "", "", nil, nil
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
