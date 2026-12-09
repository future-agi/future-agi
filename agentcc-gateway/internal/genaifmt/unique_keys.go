package genaifmt

import (
	"bytes"
	"encoding/json"
	"errors"
	"io"
	"strings"
)

// maxJSONDepth bounds how many objects and arrays CheckUniqueKeys follows
// inside one another. Function arguments, function responses and schemas nest,
// but a GenAI request has no reason to come near this.
const maxJSONDepth = 128

var (
	errRepeatedKey   = errors.New("request has a repeated JSON key")
	errInvalidJSON   = errors.New("request body is not valid JSON")
	errTrailingData  = errors.New("request body has data after its JSON value")
	errNestedTooDeep = errors.New("request JSON is nested too deeply")
)

// CheckUniqueKeys returns an error unless body is exactly one JSON value in
// which no object, at any depth, names the same key twice. Keys are compared
// as decoded, so a key spelled with a JSON unicode escape is the same key as
// its plain spelling, and without regard to case, because encoding/json
// matches a struct field by its name in any case.
//
// encoding/json keeps the last value of a repeated key, and a provider reading
// the same bytes may keep the first. Without a repeated key the gateway and the
// provider read the same values.
func CheckUniqueKeys(body []byte) error {
	dec := json.NewDecoder(bytes.NewReader(body))
	// Numbers are kept as written: a literal outside float64's range is still
	// valid JSON, and must not fail here when it passes everywhere else.
	dec.UseNumber()
	if err := checkUniqueKeysValue(dec, 0); err != nil {
		return err
	}
	// A Decoder reads a stream of values, so a second value is a token here,
	// not an error.
	if _, err := dec.Token(); !errors.Is(err, io.EOF) {
		return errTrailingData
	}
	return nil
}

// foldKey maps every key encoding/json would match to the same struct field
// onto one string. Upper-casing first folds characters such as the long s and
// the Kelvin sign that lower-casing alone leaves apart; it may also join keys
// encoding/json keeps apart, which only refuses more.
func foldKey(key string) string {
	return strings.ToLower(strings.ToUpper(key))
}

// checkUniqueKeysValue reads one value that sits inside depth objects and
// arrays.
func checkUniqueKeysValue(dec *json.Decoder, depth int) error {
	tok, err := dec.Token()
	if err != nil {
		return errInvalidJSON
	}
	delim, ok := tok.(json.Delim)
	if !ok {
		return nil // a string, number, boolean or null
	}
	if depth >= maxJSONDepth {
		return errNestedTooDeep
	}
	var end json.Delim
	switch delim {
	case '{':
		end = '}'
		seen := make(map[string]struct{})
		for dec.More() {
			tok, err := dec.Token()
			if err != nil {
				return errInvalidJSON
			}
			key, ok := tok.(string)
			if !ok {
				return errInvalidJSON
			}
			folded := foldKey(key)
			if _, repeated := seen[folded]; repeated {
				return errRepeatedKey
			}
			seen[folded] = struct{}{}
			if err := checkUniqueKeysValue(dec, depth+1); err != nil {
				return err
			}
		}
	case '[':
		end = ']'
		for dec.More() {
			if err := checkUniqueKeysValue(dec, depth+1); err != nil {
				return err
			}
		}
	default:
		return errInvalidJSON // a closing delimiter where a value belongs
	}
	// More is also false at the end of the input, so the closing delimiter is
	// read, not assumed.
	if tok, err := dec.Token(); err != nil || tok != end {
		return errInvalidJSON
	}
	return nil
}
