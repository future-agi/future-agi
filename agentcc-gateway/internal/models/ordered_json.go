package models

import (
	"bytes"
	"encoding/json"
)

// Member is one field of a JSON object.
type Member struct {
	Name  string
	Value json.RawMessage
}

// ObjectMembers reads an object with the order of its fields. A map would lose
// it, and a model writes an answer in the order of its schema.
func ObjectMembers(raw json.RawMessage) ([]Member, bool) {
	dec := json.NewDecoder(bytes.NewReader(raw))
	if open, err := dec.Token(); err != nil || open != json.Delim('{') {
		return nil, false
	}
	var out []Member
	for dec.More() {
		name, err := dec.Token()
		if err != nil {
			return nil, false
		}
		var value json.RawMessage
		if dec.Decode(&value) != nil {
			return nil, false
		}
		out = append(out, Member{name.(string), value})
	}
	return out, true
}

// JoinMembers writes the fields as an object, in their order.
func JoinMembers(list []Member) json.RawMessage {
	var b bytes.Buffer
	b.WriteByte('{')
	for i, m := range list {
		if i > 0 {
			b.WriteByte(',')
		}
		name, _ := json.Marshal(m.Name)
		b.Write(name)
		b.WriteByte(':')
		b.Write(m.Value)
	}
	b.WriteByte('}')
	return b.Bytes()
}
