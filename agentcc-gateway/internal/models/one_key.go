package models

import (
	"bytes"
	"cmp"
	"encoding/json"
	"hash/maphash"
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

	index map[string]int8 // the number of each field by its name in lower case (indexed)
}

// indexed is for a shape with many fields: field finds a name by one lookup.
func indexed(s *KeyShape) *KeyShape {
	s.index = make(map[string]int8, len(s.Fields))
	for i, field := range s.Fields {
		s.index[strings.ToLower(field)] = int8(i)
	}
	return s
}

// documentSourceShape is the source object of a document part: its type,
// text data, and nested content each stay once under their plain name.
var documentSourceShape = indexed(&KeyShape{
	Fields: []string{"type", "data", "content"},
})

// ContentPartShape is a part of a message's content: its type, its image, its
// document source, and from partText on the fields that hold text. TextField
// finds a text only by a field of this shape, so each one that is read is sent
// once.
var ContentPartShape = indexed(&KeyShape{
	Fields: append([]string{"type", "image_url", "source"}, textFields...),
	In: map[string]*KeyShape{
		"image_url": {Fields: []string{"url"}},
		"source":    documentSourceShape,
		"refusal":   textObjectShape,
		"text":      textObjectShape,
	},
})

// textObjectShape is a text that is an object, such as {"value": "..."}: its
// type, and from textValue on the fields that hold text.
var textObjectShape = indexed(&KeyShape{
	Fields: append([]string{"type", "value"}, textFields...),
})

// chatShape has the fields of a chat body that are read under another spelling
// too: those of ChatCompletionRequest, and those that the gateway or a provider's
// translation reads from its Extra. The other fields of the request (model,
// messages, stream, background, session_id) are read by their exact name only.
var chatShape = indexed(&KeyShape{
	Fields: []string{
		"temperature", "top_p", "n", "stream_options", "stop", "max_tokens", "max_completion_tokens",
		"presence_penalty", "frequency_penalty", "logit_bias", "logprobs", "top_logprobs", "user", "seed",
		"tools", "tool_choice", "parallel_tool_calls", "response_format", "service_tier", "modalities", "audio",

		"metadata", "functions", "function_call", "web_search_options", "search_parameters",
		"reasoning", "reasoning_effort", "thinking", "thinking_budget", "output_config", "verbosity",
		"usage", "store", "prompt_cache_key", "safety_identifier", "top_k", "repetition_penalty",

		"extra_body", "provider", "providerOptions", "models", "fallbacks", "route", "plugins",
		"transforms", "preset", "caching",
	},
	OnlyFields: true,
})

// ChatOneKey returns a chat body, or an extra_body, with each field of chatShape
// once and under its exact name (OneKeyPerField).
func ChatOneKey(body []byte) []byte { return OneKeyPerField(body, chatShape) }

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

// FieldValue is the value of field in data, one valid JSON value: the one that
// OneKeyPerField keeps of it. It is a part of data, nil when data is no object or
// has no such field.
func FieldValue(data []byte, field string) json.RawMessage {
	pos := skipJSONWS(data, 0)
	if pos >= len(data) || data[pos] != '{' {
		return nil
	}
	shape := KeyShape{Fields: []string{field}}
	var value json.RawMessage
	spelled := false
	for pos = skipJSONWS(data, pos+1); pos < len(data) && data[pos] != '}'; pos = nextJSONMember(data, pos) {
		keyEnd := skipJSONString(data, pos)
		n, plain := shape.field(jsonKeyName(data[pos:keyEnd]))
		start := jsonMemberValue(data, keyEnd)
		pos = skipJSONValue(data, start)
		if n == 0 && (plain || !spelled) {
			value, spelled = data[start:pos], plain
		}
	}
	return value
}

// keyWalk walks a JSON value once and collects what OneKeyPerField changes.
type keyWalk struct {
	members []keyMember // of the objects around the current position
	edits   []keyEdit
}

// keyMember is a member of an object: data[start:end]. A body can have one
// for every five of its bytes, so it is kept small. Its offsets hold up to
// 4 GiB, far above any limit for a request body.
type keyMember struct {
	start, end uint32
	hash       uint32 // of its name, for a key that is no field
	field      int8   // its number in KeyShape.Fields, -1 for none
	spelled    bool
	dropped    bool
}

// keyEdit replaces data[start:end] with text.
type keyEdit struct {
	start, end uint32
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
	maxFields = 64 // the most that a KeyShape may name
	manyKeys  = 16 // how many other keys of one object are compared one by one
)

var keySeed = maphash.MakeSeed()

func (w *keyWalk) object(data []byte, pos int, s *KeyShape) int {
	first := len(w.members)
	changed := false
	var fields uint64         // the fields seen
	var kept [maxFields]int32 // the member that is kept of each, counted from first
	var others keyTable       // the last member of each other key, when there are many
	for pos = skipJSONWS(data, pos+1); pos < len(data) && data[pos] != '}'; pos = nextJSONMember(data, pos) {
		m := keyMember{start: uint32(pos)}
		keyEnd := skipJSONString(data, pos)
		key := data[pos:keyEnd]
		name := jsonKeyName(key)
		m.field, m.spelled = s.field(name)
		if m.field < 0 && s != nil && s.OnlyFields {
			pos = skipJSONValue(data, jsonMemberValue(data, keyEnd))
			m.end = uint32(pos)
			w.members = append(w.members, m)
			continue
		}
		seen := w.members[first:]
		before := -1 // the member that is kept of the same key so far
		if m.field >= 0 {
			if fields&(1<<m.field) != 0 {
				before = int(kept[m.field])
			}
			fields |= 1 << m.field
			if before < 0 || m.spelled || !seen[before].spelled {
				kept[m.field] = int32(len(seen))
			}
		} else {
			m.hash = uint32(maphash.Bytes(keySeed, name))
			same := func(i int) bool {
				if seen[i].field >= 0 || seen[i].hash != m.hash {
					return false
				}
				other := data[seen[i].start:skipJSONString(data, int(seen[i].start))]
				return bytes.Equal(other, key) || bytes.Equal(jsonKeyName(other), name)
			}
			if len(seen) < manyKeys {
				for before = len(seen) - 1; before >= 0 && !same(before); before-- {
				}
			} else {
				if others.slots == nil {
					for i := range seen {
						if seen[i].field < 0 && !seen[i].dropped {
							others.put(seen, seen[i].hash, i, func(int) bool { return false })
						}
					}
				}
				before = others.put(seen, m.hash, len(seen), same)
			}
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
		pos = w.value(data, jsonMemberValue(data, keyEnd), s.in(m.field))
		w.members[at].end = uint32(pos)
	}
	if changed {
		w.edit(data, w.members[first:], s)
	}
	w.members = w.members[:first]
	return pos + 1
}

// keyTable finds a member of an object by the hash of its name. A slot holds the
// member's number plus one, and at most half of the slots are in use.
type keyTable struct {
	slots []uint32
	used  int
}

// put makes member i, whose name has this hash, the one that is found for its
// name. It returns the one that was found before, for which same is true, or -1.
func (t *keyTable) put(members []keyMember, hash uint32, i int, same func(int) bool) int {
	if 2*t.used >= len(t.slots) {
		old := t.slots
		t.slots = make([]uint32, max(4*manyKeys, 2*len(old)))
		for _, slot := range old {
			if slot != 0 {
				t.slots[t.free(members[slot-1].hash)] = slot
			}
		}
	}
	mask := uint32(len(t.slots) - 1)
	for at := hash & mask; ; at = (at + 1) & mask {
		slot := t.slots[at]
		if slot == 0 {
			t.slots[at] = uint32(i + 1)
			t.used++
			return -1
		}
		if same(int(slot - 1)) {
			t.slots[at] = uint32(i + 1)
			return int(slot - 1)
		}
	}
}

func (t *keyTable) free(hash uint32) uint32 {
	mask := uint32(len(t.slots) - 1)
	at := hash & mask
	for t.slots[at] != 0 {
		at = (at + 1) & mask
	}
	return at
}

// edit adds the changes to the members of one object, of which at least one is
// kept.
func (w *keyWalk) edit(data []byte, members []keyMember, s *KeyShape) {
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
			keyEnd := skipJSONString(data, int(m.start))
			w.edits = append(w.edits, keyEdit{m.start, uint32(keyEnd), `"` + s.Fields[m.field] + `"`})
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
	slices.SortStableFunc(w.edits, func(a, b keyEdit) int { return cmp.Compare(a.start, b.start) })
	out := make([]byte, 0, len(data)-pos+8*len(w.edits))
	for _, e := range w.edits {
		if int(e.start) < pos {
			continue // in a dropped member
		}
		out = append(append(out, data[pos:e.start]...), e.text...)
		pos = int(e.end)
	}
	return append(out, data[pos:]...)
}

// field is the number of the field that name, a decoded key, names, -1 for none,
// and whether it is the field's plain spelling. Names are compared as
// encoding/json matches them to a struct's fields.
func (s *KeyShape) field(name []byte) (int8, bool) {
	if s == nil {
		return -1, false
	}
	var lower [64]byte
	if s.index != nil && len(name) <= len(lower) {
		n := 0
		for ; n < len(name) && name[n] < utf8.RuneSelf; n++ {
			lower[n] = name[n]
			if 'A' <= name[n] && name[n] <= 'Z' {
				lower[n] += 'a' - 'A'
			}
		}
		if n == len(name) { // other letters fold in more ways
			if i, ok := s.index[string(lower[:n])]; ok {
				return i, string(name) == s.Fields[i]
			}
			return -1, false
		}
	}
	for i, field := range s.Fields {
		if string(name) == field {
			return int8(i), true
		}
	}
	for i, field := range s.Fields {
		// No letter takes more than three times the bytes of its other cases.
		if len(name) <= 3*len(field) && strings.EqualFold(string(name), field) {
			return int8(i), false
		}
	}
	return -1, false
}

// in is the shape of the value of field, or of a key that is no field.
func (s *KeyShape) in(field int8) *KeyShape {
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
	for i, c := range name {
		if c != '\\' && c < utf8.RuneSelf {
			continue
		}
		if rest := name[i:]; bytes.IndexByte(rest, '\\') < 0 && utf8.Valid(rest) {
			break
		}
		var decoded string
		_ = json.Unmarshal(key, &decoded) // key is part of valid JSON
		return []byte(decoded)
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
