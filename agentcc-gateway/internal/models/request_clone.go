package models

import (
	"bytes"
	"encoding/json"
	"reflect"
	"strings"
	"unicode/utf8"
)

// Clone is a copy of the request that shares no memory with it: the request as
// encoding and decoding it gives it. A message that holds only text is copied
// directly, because decoding a long list builds it several times over. All other
// messages and fields go through JSON, so a new field cannot be forgotten here.
func (r *ChatCompletionRequest) Clone() (*ChatCompletionRequest, error) {
	if r == nil {
		return nil, nil
	}
	encoded := *r
	direct := !r.extraMessages()
	if direct && r.Messages != nil {
		encoded.Messages = []Message{}
		for _, m := range r.Messages {
			if !m.onlyText() {
				encoded.Messages = append(encoded.Messages, m)
			}
		}
	}
	data, err := json.Marshal(&encoded)
	if err != nil {
		return nil, err
	}
	var out ChatCompletionRequest
	if err := json.Unmarshal(data, &out); err != nil {
		return nil, err
	}
	if !direct || len(encoded.Messages) == len(r.Messages) {
		return &out, nil
	}
	decoded := out.Messages
	out.Messages = make([]Message, len(r.Messages))
	for i, m := range r.Messages {
		if !m.onlyText() {
			out.Messages[i], decoded = decoded[0], decoded[1:]
			continue
		}
		out.Messages[i] = Message{Role: m.Role, Name: m.Name}
		if len(m.Content) > 0 {
			out.Messages[i].Content = bytes.Clone(m.Content)
		}
	}
	return &out, nil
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

// onlyText says whether m has nothing but a role, a name and a string as
// content, all of which encoding and decoding leaves as they are.
func (m Message) onlyText() bool {
	if !utf8.ValidString(m.Role) || !utf8.ValidString(m.Name) || len(m.Content) > 0 && !encodesAsIs(m.Content) {
		return false
	}
	m.Role, m.Name, m.Content = "", "", nil
	return reflect.ValueOf(&m).Elem().IsZero()
}

// encodesAsIs says whether raw is a JSON string that encoding/json writes back
// byte for byte: without space around it, and without a character it escapes.
func encodesAsIs(raw json.RawMessage) bool {
	return raw[0] == '"' && raw[len(raw)-1] == '"' && json.Valid(raw) &&
		!bytes.ContainsAny(raw, "<>&") && !bytes.Contains(raw, []byte("\u2028")) && !bytes.Contains(raw, []byte("\u2029"))
}
