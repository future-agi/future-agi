package streaming

import (
	"bytes"
	"unicode/utf8"
)

var (
	textDeltaHead = []byte("event: content_block_delta\ndata: {\"type\":\"content_block_delta\",\"index\":")
	textDeltaText = []byte(",\"delta\":{\"type\":\"text_delta\",\"text\":\"")
)

// textDelta reports whether raw is a text delta of a Messages stream in exactly the form that
// Anthropic sends, and how many bytes its text has when it is decoded. It reads raw once, to
// its end, and allows no other field, line or order. A caller can so rely on it that the event
// is valid and has nothing but output of the model. An event in another form is not wrong: it
// has to be read the long way.
func textDelta(raw []byte) (size int, ok bool) {
	rest, ok := bytes.CutPrefix(raw, textDeltaHead)
	if !ok {
		return 0, false
	}
	digits := 0
	for digits < len(rest) && digits < 9 && rest[digits] >= '0' && rest[digits] <= '9' {
		digits++
	}
	if digits == 0 || digits > 1 && rest[0] == '0' {
		return 0, false
	}
	text, ok := bytes.CutPrefix(rest[digits:], textDeltaText)
	if !ok {
		return 0, false
	}
	for i := 0; i < len(text); {
		c := text[i]
		switch {
		case c == '"':
			return size, endsTextDelta(text[i+1:])
		case c == '\\':
			if i+1 == len(text) || bytes.IndexByte([]byte(`"\/bfnrt`), text[i+1]) < 0 {
				return 0, false
			}
			i, size = i+2, size+1
		case c < ' ':
			return 0, false
		case c < utf8.RuneSelf:
			i, size = i+1, size+1
		default:
			r, n := utf8.DecodeRune(text[i:])
			if r == utf8.RuneError {
				return 0, false
			}
			i, size = i+n, size+n
		}
	}
	return 0, false
}

// endsTextDelta reports whether rest is what follows the text: the end of both objects, with
// the spaces that Anthropic puts between them, and the end of the event.
func endsTextDelta(rest []byte) bool {
	rest, ok := bytes.CutPrefix(rest, []byte("}"))
	return ok && string(bytes.TrimLeft(rest, " ")) == "}\n\n"
}
