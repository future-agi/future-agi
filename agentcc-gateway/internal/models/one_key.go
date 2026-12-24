package models

import (
	"bytes"
	"encoding/json"
	"slices"
	"strings"
	"unicode/utf8"
)

// KeyShape names the fields the gateway reads in a JSON object. OneKeyPerField
// gives such an object each of these fields once and in its plain spelling, so
// everything that reads the object, in the gateway or behind it, reads the same
// value. A nil shape names none.
type KeyShape struct {
	Fields []string
	// In is the shape of a field's value: an object, or a list of objects.
	In map[string]*KeyShape
	// Each is the shape of the values that In does not name.
	Each *KeyShape
	// OnlyFields leaves the members that Fields does not name as they came,
	// for an object whose other keys have a reader of their own.
	OnlyFields bool
}

// contentPartShape is a part of a chat message's content.
var contentPartShape = &KeyShape{
	Fields: []string{"type", "text", "image_url"},
	In:     map[string]*KeyShape{"image_url": {Fields: []string{"url"}}},
}

// OneKeyPerField returns data, one valid JSON value, with no key repeated in any
// object (see OnlyFields): of each key the last value stays. In data itself, or
// in the objects of the list that it is, a field of shape also stays once
// whatever its spelling: the last value under the plain spelling, or without one
// the last under a spelling that encoding/json reads as the field, renamed to
// the plain one. The other members keep their bytes and their order. data itself
// is returned when there is nothing to change, and it is never changed in place.
func OneKeyPerField(data []byte, shape *KeyShape) []byte {
	var w keyWalk
	end := w.value(data, 0, shape)
	if len(w.edits) == 0 {
		return data
	}
	return w.apply(data[:end], 0)
}

// keyWalk walks a JSON value once and collects what OneKeyPerField changes.
type keyWalk struct {
	members []keyMember // of the objects around the current position
	edits   []keyEdit
}

// keyMember is a member of an object: data[start:keyEnd] is its key, and its
// value ends at end.
type keyMember struct {
	name               []byte
	start, keyEnd, end int
	field              int // its number in KeyShape.Fields, -1 for none
	spelled            bool
	dropped            bool
}

// keyEdit replaces data[start:end] with text.
type keyEdit struct {
	start, end int
	text       string
}

// value walks the value at pos and returns where it ends.
func (w *keyWalk) value(data []byte, pos int, s *KeyShape) int {
	pos = skipJSONWS(data, pos)
	if pos >= len(data) || data[pos] != '[' && data[pos] != '{' {
		return skipJSONValue(data, pos)
	}
	if data[pos] == '{' {
		return w.object(data, pos, s)
	}
	for pos = skipJSONWS(data, pos+1); pos < len(data) && data[pos] != ']'; pos = nextJSONMember(data, pos) {
		in := s
		if data[pos] != '{' {
			in = nil // s is the shape of the list's objects
		}
		pos = w.value(data, pos, in)
	}
	return pos + 1
}

const (
	maxFields = 32 // the most that a KeyShape may name
	manyKeys  = 16 // how many other keys of one object are compared one by one
)

func (w *keyWalk) object(data []byte, pos int, s *KeyShape) int {
	first := len(w.members)
	changed := false
	var fields uint32         // the fields seen
	var kept [maxFields]int32 // the member that is kept of each, counted from first
	var byName map[string]int // the last member of each other key, when there are many
	for pos = skipJSONWS(data, pos+1); pos < len(data) && data[pos] != '}'; pos = nextJSONMember(data, pos) {
		m := keyMember{start: pos, keyEnd: skipJSONString(data, pos)}
		m.name = jsonKeyName(data[pos:m.keyEnd])
		m.field, m.spelled = s.field(m.name)
		if m.field < 0 && s != nil && s.OnlyFields {
			m.end = skipJSONValue(data, jsonMemberValue(data, m.keyEnd))
			w.members, pos = append(w.members, m), m.end
			continue
		}
		seen := w.members[first:]
		before := -1 // the member that is kept of the same key so far
		switch {
		case m.field >= 0:
			if fields&(1<<m.field) != 0 {
				before = int(kept[m.field])
			}
			fields |= 1 << m.field
			if before < 0 || m.spelled || !seen[before].spelled {
				kept[m.field] = int32(len(seen))
			}
		case len(seen) < manyKeys:
			for i := len(seen) - 1; i >= 0 && before < 0; i-- {
				if seen[i].field < 0 && bytes.Equal(seen[i].name, m.name) {
					before = i
				}
			}
		default:
			if byName == nil {
				byName = make(map[string]int, 2*manyKeys)
				for i := range seen {
					if seen[i].field < 0 {
						byName[string(seen[i].name)] = i
					}
				}
			}
			if i, ok := byName[string(m.name)]; ok {
				before = i
			}
			byName[string(m.name)] = len(seen)
		}
		if before >= 0 {
			if m.field >= 0 && seen[before].spelled && !m.spelled {
				m.dropped = true
			} else {
				seen[before].dropped = true
			}
		}
		changed = changed || before >= 0 || m.field >= 0 && !m.spelled
		at := len(w.members)
		w.members = append(w.members, m)
		pos = w.value(data, jsonMemberValue(data, m.keyEnd), s.in(m.field))
		w.members[at].end = pos
	}
	if changed {
		w.edit(w.members[first:], s)
	}
	w.members = w.members[:first]
	return pos + 1
}

// edit adds the changes to the members of one object, of which at least one is
// kept.
func (w *keyWalk) edit(members []keyMember, s *KeyShape) {
	kept := -1
	for i := range members {
		m := &members[i]
		if m.dropped {
			continue
		}
		if i > kept+1 { // the dropped members before this one, with their commas
			w.edits = append(w.edits, keyEdit{start: members[kept+1].start, end: m.start})
		}
		if m.field >= 0 && !m.spelled {
			w.edits = append(w.edits, keyEdit{m.start, m.keyEnd, `"` + s.Fields[m.field] + `"`})
		}
		kept = i
	}
	if last := len(members) - 1; kept < last { // the ones at the end, with the comma before
		w.edits = append(w.edits, keyEdit{start: members[kept].end, end: members[last].end})
	}
}

// apply returns a copy of data[pos:] with the edits made.
func (w *keyWalk) apply(data []byte, pos int) []byte {
	// An object's edits come after those in its members.
	slices.SortStableFunc(w.edits, func(a, b keyEdit) int { return a.start - b.start })
	out := make([]byte, 0, len(data)-pos+8*len(w.edits))
	for _, e := range w.edits {
		if e.start < pos {
			continue // in a dropped member
		}
		out = append(append(out, data[pos:e.start]...), e.text...)
		pos = e.end
	}
	return append(out, data[pos:]...)
}

// field is the number of the field that name, a decoded key, names, -1 for none,
// and whether it is the field's plain spelling. Names are compared as
// encoding/json matches them to a struct's fields.
func (s *KeyShape) field(name []byte) (int, bool) {
	if s == nil {
		return -1, false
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

// in is the shape of the value of field, or of a key that is no field.
func (s *KeyShape) in(field int) *KeyShape {
	if s == nil {
		return nil
	}
	if field >= 0 {
		if in := s.In[s.Fields[field]]; in != nil {
			return in
		}
	}
	return s.Each
}

// jsonKeyName is what key, a JSON string, decodes to.
func jsonKeyName(key []byte) []byte {
	name := key[1 : len(key)-1]
	for _, c := range name {
		if c == '\\' || c >= utf8.RuneSelf {
			var decoded string
			_ = json.Unmarshal(key, &decoded) // key is part of valid JSON
			return []byte(decoded)
		}
	}
	return name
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
