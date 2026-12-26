// Package answer reads what a provider or an agent sends back, and stops when
// decoding it would need more memory than one answer may take.
//
// A size limit alone does not bound that memory. The gateway makes a struct for
// each entry of a list, so an answer of many small entries needs far more
// memory than its text. The scan here adds up what the entries and keys will
// need while the bytes arrive, before anything decodes them.
package answer

import (
	"bytes"
	"encoding/json"
	"errors"
	"io"
)

// MaxMemory is the most memory that decoding one answer, or one event of a
// stream, may need beyond its own text. answer_test.go holds the distance of
// the largest real answers to it.
const MaxMemory = 512 << 20

// ErrTooManyEntries ends an answer that would need more than MaxMemory.
var ErrTooManyEntries = errors.New("the answer has more entries than the gateway reads")

// ErrTooLarge ends an answer of more bytes than its reader allows.
var ErrTooLarge = errors.New("the answer is larger than the gateway reads")

// The memory that one entry of a list needs, by the number of objects and lists
// open around it, its own list included. Every format has its largest structs
// in the lists near the top (choices, content, output), and a number or null
// there takes as much as an object: decoding makes the struct before it looks
// at the value. Long lists of numbers, such as embeddings, are deeper, where
// the structs are smaller. The figures are the highest measured over all
// adapters, rounded; growing the slice is in them.
var (
	entryMemory  = [...]int64{0, topEntryMemory, topEntryMemory, 550, 550, 550}
	numberMemory = [...]int64{0, topEntryMemory, topEntryMemory, 110, 110, 190}
)

const (
	topEntryMemory   = 1100
	deepEntryMemory  = 350 // deeper than the tables above go
	deepNumberMemory = 40

	keyMemory   = 50
	valueMemory = 100 // an object or a list that is the value of a key
)

// smallEvent is a size below which no text can need MaxMemory: the most
// expensive one is a list of one-digit numbers, an entry for every two bytes.
const smallEvent = MaxMemory / (topEntryMemory / 2)

// Read reads r to its end or to max bytes, whichever comes first, as io.ReadAll
// of a limited reader does. It stops with ErrTooManyEntries.
func Read(r io.Reader, max int64) ([]byte, error) {
	return io.ReadAll(io.TeeReader(io.LimitReader(r, max), &scan{}))
}

// Decode decodes the first JSON value of r into v. It fails with ErrTooLarge
// when r has more than max bytes, and with ErrTooManyEntries.
func Decode(r io.Reader, max int64, v any) error {
	data, err := Read(r, max+1)
	if err != nil {
		return err
	}
	if int64(len(data)) > max {
		return ErrTooLarge
	}
	return json.NewDecoder(bytes.NewReader(data)).Decode(v)
}

// Small reports that a text of n bytes is too short to need MaxMemory.
func Small(n int) bool { return n <= smallEvent }

// Check is ErrTooManyEntries for the JSON text of one stream event that would
// need more than MaxMemory. Call it before anything decodes the event.
func Check[T ~string | ~[]byte](event T) error {
	if Small(len(event)) {
		return nil
	}
	_, err := (&scan{}).Write([]byte(event))
	return err
}

// scan adds up what the JSON text written to it will need when it is decoded.
// It reads text that is not JSON too, and then counts something: such text is
// refused by the decoder before it makes anything.
type scan struct {
	memory   int64
	open     []byte // the objects and lists open here, as '{' and '['
	inString bool
	escaped  bool
	newEntry bool // the next value is an entry of the innermost list
}

func (s *scan) Write(p []byte) (int, error) {
	for i, c := range p {
		if s.inString {
			switch {
			case s.escaped:
				s.escaped = false
			case c == '\\':
				s.escaped = true
			case c == '"':
				s.inString = false
			}
			continue
		}
		switch c {
		case ' ', '\t', '\r', '\n':
			continue
		case ':':
			s.memory += keyMemory
		case ',':
			s.newEntry = len(s.open) > 0 && s.open[len(s.open)-1] == '['
			continue
		case '}', ']':
			s.open = s.open[:max(0, len(s.open)-1)]
			s.newEntry = false
			continue
		default:
			opens := c == '{' || c == '['
			switch {
			case s.newEntry:
				s.memory += s.entry(c == '-' || c >= '0' && c <= '9')
			case opens:
				s.memory += valueMemory
			case c != '"':
				continue // the rest of a number, true, false or null
			}
			s.newEntry = c == '['
			s.inString = c == '"'
			if opens {
				s.open = append(s.open, c)
			}
		}
		if s.memory > MaxMemory {
			return i, ErrTooManyEntries
		}
	}
	return len(p), nil
}

// entry is what the next entry of the innermost list will need.
func (s *scan) entry(number bool) int64 {
	depth := len(s.open)
	switch {
	case number && depth < len(numberMemory):
		return numberMemory[depth]
	case number:
		return deepNumberMemory
	case depth < len(entryMemory):
		return entryMemory[depth]
	}
	return deepEntryMemory
}
