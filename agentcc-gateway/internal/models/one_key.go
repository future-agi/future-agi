package models

import (
	"bytes"
	"encoding/json"
	"strings"
)

// KeyShape names the fields the gateway reads in a JSON object. OneKeyPerField
// gives such an object each of these fields once and in its plain spelling, so
// everything that reads the object, in the gateway or behind it, reads the same
// value.
type KeyShape struct {
	Fields []string
	// In is the shape of a field's value: an object, or a list of objects.
	In map[string]*KeyShape
	// Each is the shape of the values that In does not name.
	Each *KeyShape
}

// contentPartShape is a part of a chat message's content.
var contentPartShape = &KeyShape{Fields: []string{"type", "text"}}

// OneKeyPerField returns data, one valid JSON value, with each field of shape
// written once, in data itself or, when it is a list, in each of its objects:
// the last value under the plain spelling, or without one the last under a
// spelling that encoding/json reads as the field, renamed to the plain one. The
// other members keep their bytes and their order. data itself is returned when
// there is nothing to change, and it is never changed in place.
func OneKeyPerField(data []byte, shape *KeyShape) []byte {
	if _, plain := shape.scan(data, 0); plain {
		return data
	}
	out, _ := shape.appendPlain(make([]byte, 0, len(data)), data, 0)
	return out
}

// scan returns where the value at pos ends and whether every object of the
// shape in it already has each field at most once and in its plain spelling.
func (s *KeyShape) scan(data []byte, pos int) (end int, plain bool) {
	pos = skipJSONWS(data, pos)
	plain = true
	if pos < len(data) && data[pos] == '[' {
		for pos = skipJSONWS(data, pos+1); pos < len(data) && data[pos] != ']'; pos = nextJSONMember(data, pos) {
			var ok bool
			if pos, ok = s.scanObject(data, pos); !ok {
				plain = false
			}
		}
		return pos + 1, plain
	}
	return s.scanObject(data, pos)
}

func (s *KeyShape) scanObject(data []byte, pos int) (end int, plain bool) {
	if pos >= len(data) || data[pos] != '{' {
		return skipJSONValue(data, pos), true
	}
	plain = true
	var seen uint64
	for pos = skipJSONWS(data, pos+1); pos < len(data) && data[pos] != '}'; pos = nextJSONMember(data, pos) {
		keyEnd := skipJSONString(data, pos)
		field, spelled := s.field(data[pos:keyEnd])
		pos = jsonMemberValue(data, keyEnd)
		if field >= 0 {
			plain = plain && spelled && seen&(1<<field) == 0
			seen |= 1 << field
		}
		if in := s.in(field); in != nil {
			var ok bool
			if pos, ok = in.scan(data, pos); !ok {
				plain = false
			}
		} else {
			pos = skipJSONValue(data, pos)
		}
	}
	return pos + 1, plain
}

// appendPlain appends the value at pos to out as OneKeyPerField returns it.
func (s *KeyShape) appendPlain(out, data []byte, pos int) ([]byte, int) {
	pos = skipJSONWS(data, pos)
	if pos >= len(data) || data[pos] != '[' {
		return s.appendObject(out, data, pos)
	}
	out = append(out, '[')
	first := true
	for pos = skipJSONWS(data, pos+1); pos < len(data) && data[pos] != ']'; pos = nextJSONMember(data, pos) {
		if !first {
			out = append(out, ',')
		}
		first = false
		out, pos = s.appendObject(out, data, pos)
	}
	return append(out, ']'), pos + 1
}

func (s *KeyShape) appendObject(out, data []byte, pos int) ([]byte, int) {
	if pos >= len(data) || data[pos] != '{' {
		end := skipJSONValue(data, pos)
		return append(out, data[pos:end]...), end
	}
	// The first walk finds the member to keep of each field, the second writes.
	kept := make([]int, len(s.Fields)) // the number of the member, from 1
	plain := make([]bool, len(s.Fields))
	start := skipJSONWS(data, pos+1)
	n := 0
	for pos = start; pos < len(data) && data[pos] != '}'; pos = nextJSONMember(data, pos) {
		keyEnd := skipJSONString(data, pos)
		field, spelled := s.field(data[pos:keyEnd])
		pos = skipJSONValue(data, jsonMemberValue(data, keyEnd))
		n++
		if field >= 0 && (spelled || !plain[field]) {
			kept[field], plain[field] = n, spelled
		}
	}
	out = append(out, '{')
	first := true
	n = 0
	for pos = start; pos < len(data) && data[pos] != '}'; pos = nextJSONMember(data, pos) {
		key, keyEnd := pos, skipJSONString(data, pos)
		field, _ := s.field(data[key:keyEnd])
		value := jsonMemberValue(data, keyEnd)
		pos = skipJSONValue(data, value)
		n++
		if field >= 0 && kept[field] != n {
			continue
		}
		if !first {
			out = append(out, ',')
		}
		first = false
		if field >= 0 {
			out = append(append(append(out, '"'), s.Fields[field]...), '"')
		} else {
			out = append(out, data[key:keyEnd]...)
		}
		out = append(out, ':')
		if in := s.in(field); in != nil {
			out, _ = in.appendPlain(out, data, value)
		} else {
			out = append(out, data[value:pos]...)
		}
	}
	return append(out, '}'), pos + 1
}

// field is the number of the field that key, a JSON string, names, -1 for
// none, and whether it names it in its plain spelling. Keys are compared as
// decoded, and as encoding/json matches them to a struct's fields.
func (s *KeyShape) field(key []byte) (int, bool) {
	name := key[1 : len(key)-1]
	if bytes.IndexByte(name, '\\') >= 0 {
		var decoded string
		if json.Unmarshal(key, &decoded) != nil {
			return -1, false
		}
		name = []byte(decoded)
	}
	for i, field := range s.Fields {
		if string(name) == field {
			return i, true
		}
	}
	for i, field := range s.Fields {
		if strings.EqualFold(string(name), field) {
			return i, false
		}
	}
	return -1, false
}

func (s *KeyShape) in(field int) *KeyShape {
	if field >= 0 {
		if in := s.In[s.Fields[field]]; in != nil {
			return in
		}
	}
	return s.Each
}

// jsonMemberValue is where the value of the member whose key ends at keyEnd
// starts.
func jsonMemberValue(data []byte, keyEnd int) int {
	return skipJSONWS(data, skipJSONWS(data, keyEnd)+1)
}

// nextJSONMember is where the list element or object member after the one that
// ends at pos starts, or where the closing bracket is.
func nextJSONMember(data []byte, pos int) int {
	pos = skipJSONWS(data, pos)
	if pos < len(data) && data[pos] == ',' {
		pos = skipJSONWS(data, pos+1)
	}
	return pos
}
