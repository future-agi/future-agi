package models

import (
	"bytes"
	"encoding/json"
	"fmt"
	"math/rand"
	"reflect"
	"strings"
	"testing"
)

// firstRead decodes the value that dec is at as a reader does that keeps the first value of
// a name.
func firstRead(t *testing.T, dec *json.Decoder) any {
	t.Helper()
	token := func() json.Token {
		tok, err := dec.Token()
		if err != nil {
			t.Fatal(err)
		}
		return tok
	}
	switch tok := token(); tok {
	case json.Delim('['):
		list := []any{}
		for dec.More() {
			list = append(list, firstRead(t, dec))
		}
		token()
		return list
	case json.Delim('{'):
		object := map[string]any{}
		for dec.More() {
			name := token().(string)
			value := firstRead(t, dec)
			if _, there := object[name]; !there {
				object[name] = value
			}
		}
		token()
		return object
	default:
		return tok
	}
}

// lastRead decodes value as encoding/json does, which keeps the last value of a name. The
// checks read an option so.
func lastRead(t *testing.T, value []byte) (read any) {
	t.Helper()
	dec := json.NewDecoder(bytes.NewReader(value))
	dec.UseNumber()
	if err := dec.Decode(&read); err != nil {
		t.Fatalf("%q: %v", value, err)
	}
	return read
}

// Of a name that an object of an option has twice, the last value stays, at each depth and
// however the name is written. So every reader of the option reads the same.
func TestAnOptionHasOneValueForEachName(t *testing.T) {
	names := []string{`"a"`, `"\u0061"`, `"b"`, `"A"`, `"é"`, `"\u00e9"`, "\"\xff\"", "\"\xfe\"", `"\ufffd"`, `""`}
	rng := rand.New(rand.NewSource(1))
	var write func(depth int) (value string, repeats bool)
	write = func(depth int) (string, bool) {
		kind := rng.Intn(6)
		if depth == 0 {
			kind = rng.Intn(4)
		}
		switch kind {
		case 0:
			return fmt.Sprint(rng.Intn(1000)), false
		case 1:
			return `1.50e400`, false
		case 2:
			return fmt.Sprintf(`"%d \u0061 <"`, rng.Intn(1000)), false
		case 3:
			return []string{"null", "true", "{}", "[ ]"}[rng.Intn(4)], false
		}
		repeats, seen := false, map[string]bool{}
		var parts []string
		for range rng.Intn(5) {
			value, inside := write(depth - 1)
			repeats = repeats || inside
			if kind == 5 {
				name := names[rng.Intn(len(names))]
				var read string
				_ = json.Unmarshal([]byte(name), &read)
				repeats = repeats || seen[read]
				seen[read] = true
				value = name + " : " + value
			}
			parts = append(parts, value)
		}
		if kind == 5 {
			return "{ " + strings.Join(parts, " , ") + " }", repeats
		}
		return "[ " + strings.Join(parts, " , ") + " ]", repeats
	}
	kept, changed := 0, 0
	for range 20000 {
		value, repeats := write(4)
		for _, body := range []string{
			`{"model":"m","prompt":"p","\u0078":[],"x":` + value + `}`,
			`{"model":"m","input":"i","\u0078":[],"x":` + value + `}`,
		} {
			var options MediaOptions
			if strings.Contains(body, "prompt") {
				var picture ImageRequest
				if err := json.Unmarshal([]byte(body), &picture); err != nil {
					t.Fatal(err)
				}
				options = picture.Options
			} else {
				var speech SpeechRequest
				if err := json.Unmarshal([]byte(body), &speech); err != nil {
					t.Fatal(err)
				}
				options = speech.Options
			}
			if value == "null" {
				continue // it is no option
			}
			got := options["x"]
			dec := json.NewDecoder(bytes.NewReader(got))
			dec.UseNumber()
			first, want := firstRead(t, dec), lastRead(t, []byte(value))
			if !reflect.DeepEqual(first, want) || !reflect.DeepEqual(lastRead(t, got), want) {
				t.Fatalf("%q is sent as %q", value, got)
			}
			if !repeats && string(got) != value {
				t.Fatalf("%q has no name twice, and is sent as %q", value, got)
			}
			if repeats {
				changed++
			} else {
				kept++
			}
		}
	}
	if kept < 1000 || changed < 1000 {
		t.Errorf("%d values without and %d with a name twice: too few", kept, changed)
	}
}

// An option is read in place: more values in it take no more allocations.
func TestAnOptionIsReadInPlace(t *testing.T) {
	read := func(values int) float64 {
		body := []byte(`{"model":"m","input":"i","x":[` + strings.Repeat(`{"a":1,"b":[],"c":""},`, values) + `0]}`)
		return testing.AllocsPerRun(10, func() {
			var speech SpeechRequest
			if err := json.Unmarshal(body, &speech); err != nil {
				t.Fatal(err)
			}
		})
	}
	if few, many := read(1), read(1000); many > few+20 {
		t.Errorf("%v allocations for 1 value, %v for 1000", few, many)
	}
}
