package server

import (
	"bytes"
	"encoding/json"
	"errors"
	"unicode/utf8"
)

// takeText is what json.Marshal gives for the text that b holds. The text leaves b block
// by block. It is an error when not all of it comes out, also because it was taken before.
func takeText(b *heldBuffer) (json.RawMessage, error) {
	t := textEncoder{out: append(make([]byte, 0, b.Len()+b.Len()/16+2), '"')}
	err := b.writeTo(&t)
	b.last = nil
	if err == nil && t.taken != b.Len() {
		err = errors.New("a part of the held text is gone")
	}
	t.encode(t.rest)
	return append(t.out, '"'), err
}

// textEncoder puts the text that is written to it together as a JSON string, without the
// quotes around it.
type textEncoder struct {
	taken int
	out   []byte
	rest  []byte // the begin of a rune whose other bytes come with the next write
	part  bytes.Buffer
}

func (t *textEncoder) Write(p []byte) (int, error) {
	n := len(p)
	t.taken += n
	if len(t.rest) > 0 {
		p = append(t.rest, p...)
	}
	end := len(p)
	for i := end - 1; i >= max(0, end-utf8.UTFMax+1); i-- {
		if utf8.RuneStart(p[i]) {
			if !utf8.FullRune(p[i:]) {
				end = i
			}
			break
		}
	}
	t.encode(p[:end])
	t.rest = append(t.rest[:0], p[end:]...)
	return n, nil
}

func (t *textEncoder) encode(text []byte) {
	t.part.Reset()
	_ = json.NewEncoder(&t.part).Encode(string(text)) // a string always has a JSON form
	t.out = append(t.out, t.part.Bytes()[1:t.part.Len()-2]...)
}
