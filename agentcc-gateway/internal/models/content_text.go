package models

import (
	"bytes"
	"encoding/json"
	"slices"
	"strings"
)

// A message's content is a string, a list of parts, or one part. A part is an
// object, or a string. EachText, ContentText and RewriteContent read the text of
// every part in one way (contentWalk), so what one check reads is what another
// one reads and what a rewrite changes.

// partTypes are the types the gateway knows, with the fields that hold a part's
// text. Text in a part of another type, or of none, is read wherever the provider
// may read it: in every text field, at any depth. Of an image, audio, a video or
// a file, no check reads the data, link or name.
var partTypes = func() map[string][]string {
	types := map[string][]string{"refusal": {"refusal", "text"}}
	for _, name := range []string{
		"text", "input_text", "output_text", "summary_text",
		"thinking", "redacted_thinking", "reasoning",
		"image", "image_url", "image_file", "input_image", "output_image",
		"audio", "audio_url", "input_audio", "output_audio",
		"video", "video_url", "input_video", "file", "input_file",
	} {
		types[name] = []string{"text"}
	}
	return types
}()

// textTypes are the types of a part that is a text (OnlyText).
var textTypes = []string{"text", "input_text", "output_text", "summary_text", "refusal"}

// textFields are the fields that hold text the model reads in the parts, blocks
// and items of the providers' APIs: a text, a refusal, a title, document
// context, and a tool's output (output, content, a command's stdout and stderr,
// a code interpreter's logs, a changed file's lines). Fields that hold ids,
// URLs or encoded data are not among them.
var textFields = []string{"text", "refusal", "content", "title", "context", "output", "stdout", "stderr", "logs", "lines"}

// The numbers of the fields: the type, document source, and the first that holds text.
const (
	partKind   = 0 // in ContentPartShape and textObjectShape
	partSource = 2 // in ContentPartShape
	partText   = 3 // in ContentPartShape
	textValue  = 1 // in textObjectShape
)

// TextField is the field that name spells, in any way a parser may match to one,
// when that field holds text, else "". inText says that the object with the field
// is, or is in, the value of a text or refusal field, and within says so of the
// objects in this field.
func TextField(name []byte, inText bool) (field string, within bool) {
	shape, first := ContentPartShape, int8(partText)
	if inText {
		shape, first = textObjectShape, textValue
	}
	i, _ := shape.field(name)
	if i < first {
		return "", inText
	}
	field = shape.Fields[i]
	return field, inText || field == "text" || field == "refusal"
}

// contentWalk finds the texts in raw, a content value that is valid JSON, and
// calls text with where each one, a JSON string, starts and ends.
type contentWalk struct {
	raw  json.RawMessage
	text func(start, end int)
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
		return w.object(pos, partTypes[w.partType(pos)], false)
	}
	return w.value(pos, true, false)
}

// partType is the type that the object at pos names, "" for none. An object that
// names it twice, in any spelling, has an unknown type: the provider may read
// either.
func (w *contentWalk) partType(pos int) string {
	const unknown = "?"
	typ, named := "", false
	for pos = skipJSONWS(w.raw, pos+1); w.raw[pos] != '}'; pos = nextJSONMember(w.raw, pos) {
		keyEnd := skipJSONString(w.raw, pos)
		field, _ := ContentPartShape.field(jsonKeyName(w.raw[pos:keyEnd]))
		pos = jsonMemberValue(w.raw, keyEnd)
		end := skipJSONValue(w.raw, pos)
		if field == partKind {
			switch {
			case named:
				return unknown
			case w.raw[pos] == '"':
				typ = string(jsonKeyName(w.raw[pos:end]))
			case w.raw[pos] != 'n':
				typ = unknown
			}
			named = true
		}
		pos = end
	}
	return typ
}

// object walks the object at pos: the members that fields names, or with nil
// each member. The arguments of a tool call are not text of the message. inText
// is that of TextField.
func (w *contentWalk) object(pos int, fields []string, inText bool) int {
	for pos = skipJSONWS(w.raw, pos+1); w.raw[pos] != '}'; pos = nextJSONMember(w.raw, pos) {
		keyEnd := skipJSONString(w.raw, pos)
		name := jsonKeyName(w.raw[pos:keyEnd])
		pos = jsonMemberValue(w.raw, keyEnd)
		field, within := TextField(name, inText)
		if fields != nil && !slices.Contains(fields, field) || string(name) == "input" || string(name) == "arguments" {
			pos = skipJSONValue(w.raw, pos)
			continue
		}
		if fields == nil && w.raw[pos] == '{' {
			if idx, _ := ContentPartShape.field(name); idx == partSource {
				pos = w.documentSource(pos)
				continue
			}
		}
		pos = w.value(pos, field != "", within)
	}
	return pos + 1
}

// documentSource walks a document part's source object: for type "text" it
// reads source.data, for type "content" or an untyped source it walks text
// fields (such as source.content, without reading source.data), and for any
// other source type (such as base64 or url) it skips the object so encoded
// data is never read as text.
func (w *contentWalk) documentSource(pos int) int {
	switch w.partType(pos) {
	case "text":
		for pos = skipJSONWS(w.raw, pos+1); w.raw[pos] != '}'; pos = nextJSONMember(w.raw, pos) {
			keyEnd := skipJSONString(w.raw, pos)
			name := jsonKeyName(w.raw[pos:keyEnd])
			pos = jsonMemberValue(w.raw, keyEnd)
			if idx, _ := documentSourceShape.field(name); idx == 1 { // "data"
				pos = w.value(pos, true, false)
			} else {
				pos = skipJSONValue(w.raw, pos)
			}
		}
		return pos + 1
	case "content", "":
		return w.object(pos, nil, false)
	default:
		return skipJSONValue(w.raw, pos)
	}
}

// value walks the value at pos. isText says whether it is a text field's: then
// it is a text itself, or a list of texts.
func (w *contentWalk) value(pos int, isText, inText bool) int {
	switch w.raw[pos] {
	case '"':
		end := skipJSONString(w.raw, pos)
		if isText {
			w.text(pos, end)
		}
		return end
	case '[':
		for pos = skipJSONWS(w.raw, pos+1); w.raw[pos] != ']'; pos = nextJSONMember(w.raw, pos) {
			pos = w.value(pos, isText, inText)
		}
		return pos + 1
	case '{':
		return w.object(pos, nil, inText)
	}
	return skipJSONValue(w.raw, pos)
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

// OnlyText is raw, a message's content, with only the parts that are text:
// strings, parts of the types in textTypes, and parts of no type that hold a
// text. It is the empty string when no part is left.
func OnlyText(raw json.RawMessage) json.RawMessage {
	content := mapParts(raw, func(part json.RawMessage) json.RawMessage {
		w := contentWalk{raw: part}
		switch part[0] {
		case '"':
			return part
		case '{':
			typ := w.partType(0)
			if slices.Contains(textTypes, typ) || typ == "" && len(w.plainText(0)) > len(`""`) {
				return part
			}
		}
		return nil
	})
	if content == nil && len(raw) > 0 {
		return json.RawMessage(`""`)
	}
	return content
}

// WithoutRefusals is raw, a message's content, without its refusal parts, nil
// when no other part is left, and their texts.
func WithoutRefusals(raw json.RawMessage) (content json.RawMessage, texts []string) {
	content = mapParts(raw, func(part json.RawMessage) json.RawMessage {
		w := contentWalk{raw: part}
		if part[0] != '{' || w.partType(0) != "refusal" {
			return part
		}
		EachText(part, func(text string) { texts = append(texts, text) })
		return nil
	})
	return content, texts
}

// TextPartsOnly is raw, a message's content, with only its text parts, those of
// the type text or of no type that have a text field, nil when there is none, and
// the other texts of the content. A part of no type with other texts is left as
// a text part. A content that is one part and no list has no text part.
func TextPartsOnly(raw json.RawMessage) (content json.RawMessage, texts []string) {
	onePart := bytes.HasPrefix(bytes.TrimSpace(raw), []byte("{"))
	content = mapParts(raw, func(part json.RawMessage) json.RawMessage {
		var own []string
		EachText(part, func(text string) { own = append(own, text) })
		w := contentWalk{raw: part}
		var plain json.RawMessage
		if part[0] == '{' && !onePart {
			if typ := w.partType(0); typ == "text" || typ == "" {
				plain = w.plainText(0)
			}
		}
		if plain == nil {
			texts = append(texts, own...)
			return nil
		}
		if text := string(jsonKeyName(plain)); text != "" {
			i := slices.Index(own, text)
			own = slices.Delete(own, i, i+1)
		}
		if len(own) == 0 {
			return part
		}
		texts = append(texts, own...)
		return slices.Concat(json.RawMessage(`{"type":"text","text":`), plain, json.RawMessage(`}`))
	})
	return content, texts
}

// plainText is the text field of the object at pos when it is a string, the last
// one if it is repeated, else nil.
func (w *contentWalk) plainText(pos int) (text json.RawMessage) {
	for pos = skipJSONWS(w.raw, pos+1); w.raw[pos] != '}'; pos = nextJSONMember(w.raw, pos) {
		keyEnd := skipJSONString(w.raw, pos)
		field, _ := TextField(jsonKeyName(w.raw[pos:keyEnd]), false)
		pos = jsonMemberValue(w.raw, keyEnd)
		end := skipJSONValue(w.raw, pos)
		if field == "text" && w.raw[pos] == '"' {
			text = w.raw[pos:end]
		}
		pos = end
	}
	return text
}

// mapParts is raw, a message's content, with each part as edit gives it, without
// those it gives nil for: raw itself when edit changes none, or when raw has no
// parts, and nil when no part is left.
func mapParts(raw json.RawMessage, edit func(part json.RawMessage) json.RawMessage) json.RawMessage {
	pos := skipJSONWS(raw, 0)
	if pos == len(raw) || raw[pos] != '[' && raw[pos] != '{' || !json.Valid(raw) {
		return raw
	}
	if raw[pos] == '{' {
		return edit(raw[pos:skipJSONValue(raw, pos)])
	}
	out, changed := json.RawMessage{'['}, false
	for pos = skipJSONWS(raw, pos+1); raw[pos] != ']'; pos = nextJSONMember(raw, pos) {
		start := pos
		pos = skipJSONValue(raw, pos)
		part := edit(raw[start:pos])
		changed = changed || !bytes.Equal(part, raw[start:pos])
		if part == nil {
			continue
		}
		if len(out) > 1 {
			out = append(out, ',')
		}
		out = append(out, part...)
	}
	switch {
	case !changed:
		return raw
	case len(out) == 1:
		return nil
	}
	return append(out, ']')
}
