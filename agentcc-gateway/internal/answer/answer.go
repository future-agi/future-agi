// Package answer reads what a provider or an agent sends back, within the memory
// that one answer may take. It estimates what decoding the answer will need before
// anything decodes it.
package answer

import (
	"bytes"
	"context"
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
// open around it, its own list included. The figures are the highest measured over
// all adapters, rounded; growing the slice is in them.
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

// promptTokenIDs is a list of numbers that vLLM puts at the top of a chat answer
// (return_token_ids). The gateway keeps it as text.
const promptTokenIDs = "prompt_token_ids"

// smallEvent is a size below which no text can need MaxMemory.
const smallEvent = MaxMemory / (topEntryMemory / 2)

// MaxDepth is how deep encoding/json reads objects and lists in each other.
const MaxDepth = 10_000

// Read reads r to its end or to max bytes, whichever comes first, as io.ReadAll
// of a limited reader does. It fails with ErrTooManyEntries. The text is counted in the
// turn of the request of ctx, before anything decodes it.
func Read(ctx context.Context, r io.Reader, max int64) ([]byte, error) {
	text, err := io.ReadAll(io.LimitReader(r, max))
	if err != nil {
		return text, err // nobody decodes it
	}
	MarkProviderDone(ctx)
	InTurn(ctx, len(text), func() {
		if _, tooMany := (&scan{}).Write(text); tooMany != nil {
			text, err = nil, tooMany
		}
	})
	return text, err
}

// Decode decodes the first JSON value of r into v, and does not wait for what comes
// after it. It fails with ErrTooLarge when it had to read more than max bytes, and with
// ErrTooManyEntries.
func Decode(r io.Reader, max int64, v any) error {
	limited := &io.LimitedReader{R: r, N: max + 1}
	// The decoder has read a value whole, and so counted, before it decodes it.
	err := json.NewDecoder(io.TeeReader(limited, &scan{})).Decode(v)
	if limited.N <= 0 {
		return ErrTooLarge
	}
	return err
}

// DecodeInTurn reads the whole response from r up to max bytes without holding
// a turn (nor pre-allocating for an announced Content-Length), then counts and
// decodes the first JSON value into v inside the turn of ctx. It fails with
// ErrTooLarge when r has more than max bytes, and with ErrTooManyEntries.
func DecodeInTurn(ctx context.Context, r io.Reader, max int64, v any) error {
	data, err := io.ReadAll(io.LimitReader(r, max+1))
	if int64(len(data)) > max {
		return ErrTooLarge
	}
	if err != nil {
		return err
	}
	var decodeErr error
	InTurn(ctx, len(data), func() {
		if _, tooMany := (&scan{}).Write(data); tooMany != nil {
			decodeErr = tooMany
			return
		}
		decodeErr = json.NewDecoder(bytes.NewReader(data)).Decode(v)
	})
	return decodeErr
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
// It reads text that is not JSON too, and then counts something.
type scan struct {
	memory   int64
	open     []byte // the objects and lists open here, as '{' and '['
	inString bool
	escaped  bool
	newEntry bool   // the next value is an entry of the innermost list
	key      []byte // the last text of the outermost object, its beginning
	inKey    bool
	tokenIDs bool // the list in the outermost object is promptTokenIDs
}

func (s *scan) Write(p []byte) (int, error) {
	if s.over() {
		return 0, ErrTooManyEntries // a reader can go on after the error
	}
	for i, c := range p {
		if s.inString {
			switch {
			case s.escaped:
				s.escaped = false
			case c == '\\':
				s.escaped = true
			case c == '"':
				s.inString, s.inKey = false, false
			}
			if s.inKey && len(s.key) <= len(promptTokenIDs) {
				s.key = append(s.key, c)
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
			switch {
			case c == '"':
				s.inString = true
				if len(s.open) == 1 {
					s.key, s.inKey = s.key[:0], true
				}
			case opens:
				if len(s.open) == 1 {
					s.tokenIDs = c == '[' && s.open[0] == '{' && string(s.key) == promptTokenIDs
				}
				s.open = append(s.open, c)
			}
		}
		if s.over() {
			return i, ErrTooManyEntries
		}
	}
	return len(p), nil
}

func (s *scan) over() bool { return s.memory > MaxMemory || len(s.open) > MaxDepth }

// entry is what the next entry of the innermost list will need.
func (s *scan) entry(number bool) int64 {
	depth := len(s.open)
	switch {
	case number && depth < len(numberMemory) && !(depth == 2 && s.tokenIDs):
		return numberMemory[depth]
	case number:
		return deepNumberMemory
	case depth < len(entryMemory):
		return entryMemory[depth]
	}
	return deepEntryMemory
}
