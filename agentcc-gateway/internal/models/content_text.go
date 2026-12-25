package models

import (
	"encoding/json"
	"slices"
	"strings"
)

// A message's content is a string, a list of parts, or one part. A part is an
// object, or a string. EachText, ContentText and RewriteContent read the text of
// every part in one way (contentWalk), so what one check reads is what another
// one reads and what a rewrite changes.

// partType is how the parts of a type are read.
type partType struct {
	// fields are the fields that hold the part's text: nil for every text
	// field at any depth.
	fields []string
	// media says that the part holds an image, audio, a video or a file. No
	// check reads its data, link or name.
	media bool
}

var (
	textPart  = partType{fields: []string{"text"}}
	mediaPart = partType{fields: []string{"text"}, media: true}

	// partTypes are the types the gateway knows. Text in a part of another
	// type, or of none, is read wherever the provider may read it.
	partTypes = map[string]partType{
		"text": textPart, "input_text": textPart, "output_text": textPart, "summary_text": textPart,
		"refusal": {fields: []string{"refusal", "text"}},

		// The model's own reasoning is not text of the message.
		"thinking": textPart, "redacted_thinking": textPart, "reasoning": textPart,

		"image": mediaPart, "image_url": mediaPart, "image_file": mediaPart, "input_image": mediaPart, "output_image": mediaPart,
		"audio": mediaPart, "audio_url": mediaPart, "input_audio": mediaPart, "output_audio": mediaPart,
		"video": mediaPart, "video_url": mediaPart, "input_video": mediaPart,
		"file": mediaPart, "input_file": mediaPart,
		"document": {media: true}, // it can also hold its text as text
	}
)

// textFields are the fields that hold text the model reads in the parts, blocks
// and items of the providers' APIs: a text, a title, and a tool's output
// (output, content, a command's stdout and stderr, a code interpreter's logs, a
// changed file's lines). Fields that hold ids, URLs or encoded data are not
// among them.
var textFields = indexed(&KeyShape{
	Fields: []string{"text", "content", "title", "output", "stdout", "stderr", "logs", "lines"},
})

// The first fields of ContentPartShape. Those from partRefusal on hold text.
const (
	partKind    = 0
	partRefusal = 2
)

// IsTextField says whether name is a field that holds text, in any spelling a
// parser may match to one, so that every field the provider may read as a text
// is read.
func IsTextField(name string) bool {
	i, _ := textFields.field([]byte(name))
	return i >= 0
}

// contentWalk finds the texts in raw, a content value that is valid JSON, and
// calls text with where each one, a JSON string, starts and ends.
type contentWalk struct {
	raw   json.RawMessage
	text  func(start, end int)
	media bool // a part of the walk so far is or holds media
}

// walkContent walks raw. A string, or a value that is no content, has no part.
func walkContent(raw json.RawMessage, text func(start, end int)) {
	pos := skipJSONWS(raw, 0)
	if pos == len(raw) || raw[pos] != '[' && raw[pos] != '{' || !json.Valid(raw) {
		return
	}
	w := contentWalk{raw: raw, text: text}
	w.part(pos)
}

// part walks the part at pos, or the list of parts, and returns where it ends.
func (w *contentWalk) part(pos int) int {
	switch w.raw[pos] {
	case '[':
		for pos = skipJSONWS(w.raw, pos+1); w.raw[pos] != ']'; pos = nextJSONMember(w.raw, pos) {
			pos = w.part(pos)
		}
		return pos + 1
	case '{':
		known := partTypes[string(w.partType(pos))]
		w.media = w.media || known.media
		return w.object(pos, known.fields)
	}
	return w.value(pos, true)
}

// partType is the type that the object at pos names, nil for none.
func (w *contentWalk) partType(pos int) (typ []byte) {
	exact := false
	for pos = skipJSONWS(w.raw, pos+1); w.raw[pos] != '}'; pos = nextJSONMember(w.raw, pos) {
		keyEnd := skipJSONString(w.raw, pos)
		field, plain := ContentPartShape.field(jsonKeyName(w.raw[pos:keyEnd]))
		pos = jsonMemberValue(w.raw, keyEnd)
		end := skipJSONValue(w.raw, pos)
		if field == partKind && w.raw[pos] == '"' && (plain || !exact) {
			typ, exact = jsonKeyName(w.raw[pos:end]), plain
		}
		pos = end
	}
	return typ
}

// object walks the object at pos: the members that fields names, or with nil
// each member. The arguments of a tool call are not text of the message.
func (w *contentWalk) object(pos int, fields []string) int {
	for pos = skipJSONWS(w.raw, pos+1); w.raw[pos] != '}'; pos = nextJSONMember(w.raw, pos) {
		keyEnd := skipJSONString(w.raw, pos)
		name := jsonKeyName(w.raw[pos:keyEnd])
		pos = jsonMemberValue(w.raw, keyEnd)
		field, _ := ContentPartShape.field(name)
		isText := field >= partRefusal
		switch {
		case fields != nil && !(isText && slices.Contains(fields, ContentPartShape.Fields[field])),
			string(name) == "input", string(name) == "arguments":
			pos = skipJSONValue(w.raw, pos)
		case isText && (fields != nil || ContentPartShape.Fields[field] == "text"):
			pos = w.strings(pos)
		default:
			if field == partKind && w.raw[pos] == '"' {
				w.media = w.media || partTypes[string(jsonKeyName(w.raw[pos:skipJSONString(w.raw, pos)]))].media
			}
			pos = w.value(pos, isText)
		}
	}
	return pos + 1
}

// value walks the value at pos. isText says whether it is a text field's: then
// it is a text itself, or a list of texts.
func (w *contentWalk) value(pos int, isText bool) int {
	switch w.raw[pos] {
	case '"':
		end := skipJSONString(w.raw, pos)
		if isText {
			w.text(pos, end)
		}
		return end
	case '[':
		for pos = skipJSONWS(w.raw, pos+1); w.raw[pos] != ']'; pos = nextJSONMember(w.raw, pos) {
			pos = w.value(pos, isText)
		}
		return pos + 1
	case '{':
		return w.object(pos, nil)
	}
	return skipJSONValue(w.raw, pos)
}

// strings walks the value at pos, in which every string is text: a text can be
// an object that holds it, such as {"value": "..."}.
func (w *contentWalk) strings(pos int) int {
	open := w.raw[pos]
	if open != '[' && open != '{' {
		return w.value(pos, true)
	}
	for pos = skipJSONWS(w.raw, pos+1); w.raw[pos] != open+2; pos = nextJSONMember(w.raw, pos) {
		if open == '{' {
			pos = jsonMemberValue(w.raw, skipJSONString(w.raw, pos))
		}
		pos = w.strings(pos)
	}
	return pos + 1
}

// contentString is raw as a string, and whether it is one (or null, the empty
// string). A list or a part, which can hold megabytes of image data, is not
// decoded.
func contentString(raw json.RawMessage) (s string, ok bool) {
	if pos := skipJSONWS(raw, 0); pos == len(raw) || raw[pos] == '[' || raw[pos] == '{' {
		return "", false
	}
	return s, json.Unmarshal(raw, &s) == nil
}

// EachText calls read with each text of a message's content, in order: the
// string itself, or the text of each part. Empty texts are left out.
func EachText(raw json.RawMessage, read func(text string)) {
	if s, ok := contentString(raw); ok {
		if s != "" {
			read(s)
		}
		return
	}
	walkContent(raw, func(start, end int) {
		if text := string(jsonKeyName(raw[start:end])); text != "" {
			read(text)
		}
	})
}

// ContentText is the text of a message's content: a string itself, or the texts
// of its parts (EachText) joined with a space. ok is false when the content holds
// no text.
func ContentText(raw json.RawMessage) (string, bool) {
	if s, ok := contentString(raw); ok {
		return s, true
	}
	var texts []string
	EachText(raw, func(text string) { texts = append(texts, text) })
	return strings.Join(texts, " "), len(texts) > 0
}

// RewriteContent is raw, a message's content, with rewrite applied to each text
// that EachText reads, where it is: every other byte stays. changed is false, and
// raw itself is returned, when rewrite changed none.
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
	var out json.RawMessage
	kept := 0 // raw up to here is in out
	walkContent(raw, func(start, end int) {
		text := string(jsonKeyName(raw[start:end]))
		if text == "" {
			return
		}
		rewritten := rewrite(text)
		if rewritten == text {
			return
		}
		value, _ := json.Marshal(rewritten) // a string always encodes
		if out == nil {
			out = make(json.RawMessage, 0, len(raw)+len(value))
		}
		out = append(append(out, raw[kept:start]...), value...)
		kept = end
	})
	if kept == 0 {
		return raw, false
	}
	return append(out, raw[kept:]...), true
}

// WithoutMedia is raw, a message's content, without the parts that hold no text,
// and without those that hold an image, audio, a video or a file, with their
// text: what is left was read whole. It is the empty string when no part is left.
func WithoutMedia(raw json.RawMessage) json.RawMessage {
	pos := skipJSONWS(raw, 0)
	if pos == len(raw) || raw[pos] != '[' && raw[pos] != '{' || !json.Valid(raw) {
		return raw
	}
	texts := 0
	w := contentWalk{raw: raw, text: func(int, int) { texts++ }}
	if raw[pos] == '{' {
		if w.part(pos); w.media {
			return json.RawMessage(`""`)
		}
		return raw
	}
	out := json.RawMessage{'['}
	for pos = skipJSONWS(raw, pos+1); raw[pos] != ']'; pos = nextJSONMember(raw, pos) {
		start := pos
		texts, w.media = 0, false
		if pos = w.part(pos); texts == 0 || w.media {
			continue
		}
		if len(out) > 1 {
			out = append(out, ',')
		}
		out = append(out, raw[start:pos]...)
	}
	if len(out) == 1 {
		return json.RawMessage(`""`)
	}
	return append(out, ']')
}
