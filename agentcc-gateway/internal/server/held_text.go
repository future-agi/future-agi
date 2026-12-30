package server

import (
	"bytes"
	"cmp"
	"encoding/json"
	"errors"
	"io"
	"slices"
	"strings"
	"unicode/utf8"
)

// takeText is what json.Marshal gives for the text that b holds. The text leaves b block
// by block, and goes to also as it is. It is an error when not all of it comes out, also
// because it was taken before.
func takeText(b *heldBuffer, also io.Writer) (json.RawMessage, error) {
	t := textEncoder{out: append(make([]byte, 0, b.Len()+b.Len()/16+2), '"')}
	err := b.writeTo(io.MultiWriter(&t, also))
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

// messageCutter puts the text of each message together from the whole text of a choice,
// which is written to it.
type messageCutter struct {
	pieces []messagePiece
	at     int
	texts  map[responsesItemKey]*strings.Builder
	order  []responsesItemKey // as the messages began
}

func newMessageCutter(pieces []messagePiece) *messageCutter {
	m := &messageCutter{pieces: pieces, texts: make(map[responsesItemKey]*strings.Builder)}
	for _, piece := range pieces {
		if m.texts[piece.message] == nil {
			m.texts[piece.message] = new(strings.Builder)
			m.order = append(m.order, piece.message)
		}
	}
	if len(m.order) < 2 {
		m.pieces = nil // it is the text itself
	}
	return m
}

func (m *messageCutter) Write(p []byte) (int, error) {
	n := len(p)
	for len(p) > 0 && len(m.pieces) > 0 {
		piece := m.pieces[0]
		part := p[:min(len(p), piece.end-m.at)]
		m.texts[piece.message].Write(part)
		if m.at, p = m.at+len(part), p[len(part):]; m.at == piece.end {
			m.pieces = m.pieces[1:]
		}
	}
	return n, nil
}

// messages is the text of each message, in the order of their places in the answer, or
// nil when there is one alone.
func (m *messageCutter) messages() []string {
	if len(m.order) < 2 {
		return nil
	}
	slices.SortStableFunc(m.order, func(a, b responsesItemKey) int { return cmp.Compare(a.place, b.place) })
	texts := make([]string, len(m.order))
	for i, message := range m.order {
		texts[i] = m.texts[message].String()
	}
	return texts
}
