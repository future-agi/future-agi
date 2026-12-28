package translation

import (
	"bytes"
	"encoding/json"
	"errors"
	"io"
	"math/rand/v2"
	"strings"
	"testing"
)

// cutOffByDecoding says it with encoding/json, which needs the whole text: arguments that
// begin an object and are no JSON were cut off when some end makes them JSON. That is so
// when the decoder wants more of them and finds nothing wrong before.
func cutOffByDecoding(arguments string) bool {
	if !strings.HasPrefix(strings.TrimLeft(arguments, " \t\r\n"), "{") || json.Valid([]byte(arguments)) {
		return false
	}
	var value any
	err := json.NewDecoder(strings.NewReader(arguments)).Decode(&value)
	return errors.Is(err, io.ErrUnexpectedEOF)
}

func cutOff(pieces ...string) bool {
	var a CallArguments
	for _, piece := range pieces {
		a.Write(piece)
	}
	return a.CutOff()
}

func TestCallArgumentsKnowWhetherTheyWereCut(t *testing.T) {
	for arguments, want := range map[string]bool{
		``: false, ` `: false, `null`: false, `{}`: false, ` {"a":1} `: false, `[1,2`: false, `"text`: false, `5`: false,
		`{`: true, `{"a`: true, `{"a"`: true, `{"a":`: true, `{"a":4`: true, `{"a":4 `: true, `{"a":4,`: true, `{"a":-`: true, `{"a":1.`: true, `{"a":1e`: true,
		`{"a":"b`: true, `{"a":"b\`: true, `{"a":"b\u00`: true, `{"a":"b"`: true, `{"a":tru`: true, `{"a":[`: true, `{"a":[]`: true, `{"a":{"b":{}}`: true, "{\n\t\"a\"": true,
		`{'a': 'b'`: false, `{'a': 'b'}`: false, `{"a":1,}`: false, `{"a":1} more`: false, `{"a":1}{`: false, `{"a":01`: false, `{"a":+`: false, `{"a":trx`: false,
		`{"a":"\x`: false, `{"a":"\u00g`: false, "{\"a\":\"b\n": false, `{"a":[1}`: false, `{"a":{]`: false, `{,`: false, `{"a" "b`: false, `{"a":,`: false, `{"a":1 2`: false, `{"a":-a`: false, `{"a":1.a`: false, `{"a":1e+a`: false,
	} {
		if got := cutOff(arguments); got != want {
			t.Errorf("%q: cut off %v, want %v", arguments, got, want)
		}
		if got := cutOffByDecoding(arguments); got != want {
			t.Errorf("%q: the decoder says %v, want %v", arguments, got, want)
		}
	}
}

// Cut anywhere, changed anywhere and read in any pieces, it says what encoding/json says of
// the whole text.
func TestCallArgumentsSayWhatTheDecoderSays(t *testing.T) {
	random := rand.New(rand.NewPCG(7, 8))
	const signs = `{}[]:,"\/ 0123456789.eE+-truefalsnbx` + "\n\té"
	var value func(depth int) string
	value = func(depth int) string {
		switch n := random.IntN(9); {
		case n < 2 && depth > 0:
			members := make([]string, random.IntN(4))
			for i := range members {
				members[i] = `"n` + string(rune('a'+i)) + `"` + strings.Repeat(" ", random.IntN(2)) + ":" + value(depth-1)
			}
			return "{" + strings.Join(members, ",") + "}"
		case n < 4 && depth > 0:
			items := make([]string, random.IntN(4))
			for i := range items {
				items[i] = value(depth - 1)
			}
			return "[" + strings.Join(items, ", ") + "]"
		case n < 6:
			return []string{`"text"`, `""`, `"a \"quoted\" {word}"`, `"\u00e4\\"`, `"é, \n"`}[random.IntN(5)]
		}
		return []string{"0", "-0.5", "420", "1.10", "-3e10", "2E-7", "true", "false", "null"}[random.IntN(9)]
	}
	cut, whole, broken := 0, 0, 0
	for range 200000 {
		text := []byte(`{"first":` + value(4) + `,"last":` + value(2) + `}`)
		if random.IntN(3) != 0 {
			text = text[:random.IntN(len(text)+1)]
		}
		for range random.IntN(3) - 1 {
			if len(text) > 0 {
				text[random.IntN(len(text))] = signs[random.IntN(len(signs))]
			}
		}
		if random.IntN(20) == 0 {
			text = append(text, signs[random.IntN(len(signs))])
		}
		var a CallArguments
		for rest := text; len(rest) > 0; {
			n := 1 + random.IntN(len(rest))
			a.Write(string(rest[:n]))
			rest = rest[n:]
		}
		if want := cutOffByDecoding(string(text)); a.CutOff() != want {
			t.Fatalf("%q: cut off %v, want %v", text, a.CutOff(), want)
		} else if want {
			cut++
		} else if json.Valid(text) {
			whole++
		} else {
			broken++
		}
	}
	if cut < 20000 || whole < 20000 || broken < 20000 {
		t.Errorf("only %d were cut off, %d whole and %d broken", cut, whole, broken)
	}
}

// What it keeps does not grow with the text, and only so far with the depth.
func TestCallArgumentsKeepNoText(t *testing.T) {
	text := string(bytes.Repeat([]byte("x"), 1<<20))
	if grown := testing.AllocsPerRun(5, func() {
		var a CallArguments
		a.Write(`{"content":"`)
		for range 8 {
			a.Write(text)
		}
		if !a.CutOff() {
			t.Error("a text without an end is not cut off")
		}
	}); grown > 1 {
		t.Errorf("%v allocations", grown)
	}
	var a CallArguments
	a.Write(`{"a":` + strings.Repeat("[", 1<<20))
	if a.CutOff() || cap(a.open) > 4*deepest {
		t.Errorf("cut off %v, with %d bytes kept", a.CutOff(), cap(a.open))
	}
}
