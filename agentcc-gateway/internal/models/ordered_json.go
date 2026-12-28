package models

import (
	"bytes"
	"encoding/json"
)

// Value is one JSON value whose objects keep the order of their fields. A map
// would lose it, and a model writes an answer in the order of its schema. The
// text is read once and written once, so the work grows with its length and not
// with how deep it is nested.
type Value struct {
	Fields []Member        // of an object
	List   []*Value        // of a list
	Raw    json.RawMessage // of anything else, as it was written
	kind   byte            // '{', '[' or 0
}

// Member is one field of a JSON object.
type Member struct {
	Name  string
	Value *Value
}

func ObjectValue(fields ...Member) *Value { return &Value{Fields: fields, kind: '{'} }
func ListValue(items ...*Value) *Value    { return &Value{List: items, kind: '['} }
func RawValue(raw string) *Value          { return &Value{Raw: json.RawMessage(raw)} }

func TextValue(s string) *Value {
	raw, _ := json.Marshal(s)
	return &Value{Raw: raw}
}

func (v *Value) IsObject() bool { return v.kind == '{' }
func (v *Value) IsList() bool   { return v.kind == '[' }
func (v *Value) IsNull() bool   { return v.kind == 0 && string(v.Raw) == "null" }

// Text is the value of a text, and ok is false for anything else.
func (v *Value) Text() (s string, ok bool) {
	if len(v.Raw) == 0 || v.Raw[0] != '"' {
		return "", false
	}
	return s, json.Unmarshal(v.Raw, &s) == nil
}

// Texts are the values of a list of texts, and ok is false for anything else.
func (v *Value) Texts() (list []string, ok bool) {
	for _, item := range v.List {
		s, isText := item.Text()
		if !isText {
			return nil, false
		}
		list = append(list, s)
	}
	return list, v.IsList()
}

// Field is the last field of that name in an object, or nil.
func (v *Value) Field(name string) *Value {
	for i := len(v.Fields) - 1; i >= 0; i-- {
		if v.Fields[i].Name == name {
			return v.Fields[i].Value
		}
	}
	return nil
}

// JSON writes the value.
func (v *Value) JSON() json.RawMessage { return v.appendTo(nil) }

func (v *Value) appendTo(b []byte) []byte {
	switch v.kind {
	case '{':
		b = append(b, '{')
		for i, field := range v.Fields {
			if i > 0 {
				b = append(b, ',')
			}
			name, _ := json.Marshal(field.Name)
			b = append(append(b, name...), ':')
			b = field.Value.appendTo(b)
		}
		return append(b, '}')
	case '[':
		b = append(b, '[')
		for i, item := range v.List {
			if i > 0 {
				b = append(b, ',')
			}
			b = item.appendTo(b)
		}
		return append(b, ']')
	}
	return append(b, v.Raw...)
}

const (
	maxSchemaBytes = 1 << 20
	maxSchemaDepth = 64
)

// ReadSchema reads the schema of an answer, or returns nil for one that is no
// JSON, larger than 1 MB or nested deeper than 64 levels: no provider takes such
// a one, and reading it would cost the gateway more than it is worth.
func ReadSchema(raw json.RawMessage) *Value {
	if len(raw) == 0 || len(raw) > maxSchemaBytes {
		return nil
	}
	reader := valueReader{raw: raw, dec: json.NewDecoder(bytes.NewReader(raw))}
	reader.dec.UseNumber()
	return reader.next(0)
}

type valueReader struct {
	raw json.RawMessage
	dec *json.Decoder
}

func (r *valueReader) next(depth int) *Value {
	start := r.dec.InputOffset()
	token, err := r.dec.Token()
	if err != nil || depth > maxSchemaDepth {
		return nil
	}
	switch token {
	case json.Delim('{'):
		object := ObjectValue()
		for r.dec.More() {
			name, err := r.dec.Token()
			if err != nil {
				return nil
			}
			value := r.next(depth + 1)
			if value == nil {
				return nil
			}
			object.Fields = append(object.Fields, Member{name.(string), value})
		}
		if _, err := r.dec.Token(); err != nil {
			return nil
		}
		return object
	case json.Delim('['):
		list := ListValue()
		for r.dec.More() {
			value := r.next(depth + 1)
			if value == nil {
				return nil
			}
			list.List = append(list.List, value)
		}
		if _, err := r.dec.Token(); err != nil {
			return nil
		}
		return list
	}
	return &Value{Raw: bytes.TrimLeft(r.raw[start:r.dec.InputOffset()], " \t\r\n,:")}
}
