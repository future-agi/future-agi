package genaifmt

import (
	"bytes"
	"encoding/json"
	"errors"
	"io"
	"strconv"
	"strings"
	"unicode"
	"unicode/utf8"
)

// maxJSONDepth bounds how many objects and arrays CheckUniqueKeys follows
// inside one another. Function arguments, function responses and schemas nest,
// but a GenAI or Anthropic request has no reason to come near this.
const maxJSONDepth = 128

// The errors CheckUniqueKeys returns, for errors.Is. A repeated key's error
// also names where the key repeats; the others are exactly these, and carry
// nothing from the body.
var (
	ErrRepeatedKey   = errors.New("request repeats a JSON key")
	ErrInvalidJSON   = errors.New("request body is not valid JSON")
	ErrTrailingData  = errors.New("request body has data after its JSON value")
	ErrNestedTooDeep = errors.New("request JSON is nested too deeply")
)

// CheckUniqueKeys returns an error unless body is exactly one JSON value in
// which no object, at any depth, names the same key twice. Keys are compared
// as decoded, so a key spelled with a JSON unicode escape is the same key as
// its plain spelling, and as bytes.EqualFold compares them, under Unicode
// simple case folding, because that is how encoding/json matches a key to a
// struct field's name.
//
// encoding/json keeps the last value of a repeated key, and another reader of
// the same bytes may keep the first. Without a repeated key, no key is read two
// ways by the gateway.
func CheckUniqueKeys(body []byte) error {
	dec := json.NewDecoder(bytes.NewReader(body))
	// Numbers are kept as written: a literal outside float64's range is still
	// valid JSON, and must not fail here when it passes everywhere else.
	dec.UseNumber()
	if err := checkUniqueKeysValue(dec, 0, nil); err != nil {
		return err
	}
	// A Decoder reads a stream of values, so a second value is a token here,
	// not an error.
	if _, err := dec.Token(); !errors.Is(err, io.EOF) {
		return ErrTrailingData
	}
	return nil
}

// foldKey maps two keys onto the same string exactly when bytes.EqualFold
// reports them equal, which is when encoding/json matches them to the same
// struct field. Each character becomes the smallest character of its simple
// case folding orbit, the set unicode.SimpleFold cycles through, so k, K and
// the Kelvin sign are one key, as are s, S and the long s, while i and the
// dotless i stay two.
func foldKey(key string) string {
	var b strings.Builder
	b.Grow(len(key))
	for _, r := range key {
		b.WriteRune(foldRune(r))
	}
	return b.String()
}

// foldRune is the smallest character in r's simple case folding orbit.
// unicode.SimpleFold steps to the next larger character of the orbit and wraps
// around from the largest to the smallest, so the first step that does not go
// up lands on it.
func foldRune(r rune) rune {
	for {
		next := unicode.SimpleFold(r)
		if next <= r {
			return next
		}
		r = next
	}
}

// repeatedKeyError names where a key repeats as a path of keys and array
// indexes, such as contents[0].parts[0].text. It never carries a value.
type repeatedKeyError struct{ path string }

func (e repeatedKeyError) Error() string {
	return "request repeats the JSON key " + e.path
}

func (e repeatedKeyError) Is(target error) bool { return target == ErrRepeatedKey }

// Bounds on the path a repeated-key error reports: one key and the whole path.
const (
	maxPathKeyBytes = 64
	maxPathBytes    = 512
)

// pathKey is one key of a reported path: .name for a plain name, else the key
// quoted in brackets, cut to maxPathKeyBytes.
func pathKey(key string) string {
	plain := key != ""
	for i, r := range key {
		if !(r == '_' || r >= 'a' && r <= 'z' || r >= 'A' && r <= 'Z' || i > 0 && r >= '0' && r <= '9') {
			plain = false
			break
		}
	}
	if len(key) > maxPathKeyBytes {
		cut := maxPathKeyBytes
		for cut > 0 && !utf8.RuneStart(key[cut]) {
			cut--
		}
		key, plain = key[:cut]+"…", false
	}
	if plain {
		return "." + key
	}
	return "[" + strconv.Quote(key) + "]"
}

// pathCutMarker starts a reported path whose beginning was cut off.
const pathCutMarker = "…"

// formatPath joins path segments, without a leading dot. A path longer than
// maxPathBytes keeps its end, after pathCutMarker, in maxPathBytes in all.
func formatPath(path []string) string {
	s := strings.TrimPrefix(strings.Join(path, ""), ".")
	if len(s) > maxPathBytes {
		cut := len(s) - (maxPathBytes - len(pathCutMarker))
		for cut < len(s) && !utf8.RuneStart(s[cut]) {
			cut++
		}
		s = pathCutMarker + s[cut:]
	}
	return s
}

// checkUniqueKeysValue reads one value that sits inside depth objects and
// arrays, at path.
func checkUniqueKeysValue(dec *json.Decoder, depth int, path []string) error {
	tok, err := dec.Token()
	if err != nil {
		return ErrInvalidJSON
	}
	delim, ok := tok.(json.Delim)
	if !ok {
		return nil // a string, number, boolean or null
	}
	if depth >= maxJSONDepth {
		return ErrNestedTooDeep
	}
	var end json.Delim
	switch delim {
	case '{':
		end = '}'
		seen := make(map[string]struct{})
		for dec.More() {
			tok, err := dec.Token()
			if err != nil {
				return ErrInvalidJSON
			}
			key, ok := tok.(string)
			if !ok {
				return ErrInvalidJSON
			}
			keyPath := append(path, pathKey(key))
			folded := foldKey(key)
			if _, repeated := seen[folded]; repeated {
				return repeatedKeyError{path: formatPath(keyPath)}
			}
			seen[folded] = struct{}{}
			if err := checkUniqueKeysValue(dec, depth+1, keyPath); err != nil {
				return err
			}
		}
	case '[':
		end = ']'
		for i := 0; dec.More(); i++ {
			if err := checkUniqueKeysValue(dec, depth+1, append(path, "["+strconv.Itoa(i)+"]")); err != nil {
				return err
			}
		}
	default:
		return ErrInvalidJSON // a closing delimiter where a value belongs
	}
	// More is also false at the end of the input, so the closing delimiter is
	// read, not assumed.
	if tok, err := dec.Token(); err != nil || tok != end {
		return ErrInvalidJSON
	}
	return nil
}
