package genaifmt

import (
	"bytes"
	"errors"
	"fmt"
	"strings"
	"testing"
	"unicode/utf8"
)

// unicodeEscaped spells every character of s as a JSON unicode escape: a
// backslash, the letter u and four hex digits.
func unicodeEscaped(s string) string {
	var b strings.Builder
	for _, r := range s {
		fmt.Fprintf(&b, "%cu%04x", rune(0x5c), r)
	}
	return b.String()
}

func TestUnicodeEscapedSpellsAnEscape(t *testing.T) {
	if got, want := unicodeEscaped("a"), string(rune(0x5c))+"u0061"; got != want {
		t.Fatalf("unicodeEscaped(a) = %q, want %q", got, want)
	}
}

// Keys recur legitimately in sibling objects and at different depths.
func TestCheckUniqueKeysAccepts(t *testing.T) {
	for _, tc := range []struct{ name, body string }{
		{"empty object", `{}`},
		{"generate request", `{"contents":[{"role":"user","parts":[{"text":"a"},{"text":"b"}]},{"role":"model","parts":[{"text":"c"}]}],"generationConfig":{"temperature":1}}`},
		{"same keys in array elements", `[{"a":1,"b":2},{"a":3,"b":4}]`},
		{"same key at other depths", `{"b":{"b":1},"c":[{"b":2}],"d":{"e":{"b":3}}}`},
		{"same key after a nested object", `{"a":{"x":1},"x":2}`},
		{"escaped key distinct from the others", `{"` + unicodeEscaped("a") + `":1,"b":2}`},
		{"number outside float64 range", `{"args":{"n":1e400}}`},
		{"string document", `"text"`},
		{"null document", `null`},
		{"surrounding whitespace", `
			{"a":[]}
		`},
		{"arrays nested to the bound", strings.Repeat("[", maxJSONDepth) + strings.Repeat("]", maxJSONDepth)},
		{"objects nested to the bound", strings.Repeat(`{"a":`, maxJSONDepth) + "1" + strings.Repeat("}", maxJSONDepth)},
	} {
		if err := CheckUniqueKeys([]byte(tc.body)); err != nil {
			t.Errorf("%s: %v", tc.name, err)
		}
	}
}

func TestCheckUniqueKeysRefuses(t *testing.T) {
	for _, tc := range []struct {
		name, body string
		want       error
	}{
		{"repeat at top level", `{"contents":[],"contents":[]}`, ErrRepeatedKey},
		{"repeat differing only in case", `{"contents":[],"Contents":[]}`, ErrRepeatedKey},
		{"repeat differing only in case inside a part", `{"contents":[{"parts":[{"text":"a","TEXT":"b"}]}]}`, ErrRepeatedKey},
		{"repeat folded from the Kelvin sign", `{"kind":1,"` + string(rune(0x212A)) + `ind":2}`, ErrRepeatedKey},
		{"repeat inside a part", `{"contents":[{"role":"user","parts":[{"text":"a","text":"b"}]}]}`, ErrRepeatedKey},
		{"repeat in a later array element", `[{"a":1},{"b":1,"b":2}]`, ErrRepeatedKey},
		{"repeat after a nested value", `{"a":{"b":1},"c":[{"d":2}],"a":{"b":1}}`, ErrRepeatedKey},
		{"repeat deep in function arguments", `{"args":{"x":[[{"k":1,"k":2}]]}}`, ErrRepeatedKey},
		{"repeat spelled with an escape", `{"a":1,"` + unicodeEscaped("a") + `":2}`, ErrRepeatedKey},
		{"field repeat spelled with an escape", `{"contents":[],"` + unicodeEscaped("c") + `ontents":[]}`, ErrRepeatedKey},
		{"empty body", ``, ErrInvalidJSON},
		{"truncated object", `{"a":1`, ErrInvalidJSON},
		{"truncated array", `[1,2`, ErrInvalidJSON},
		{"truncated after a key", `{"a"`, ErrInvalidJSON},
		{"missing value", `{"a":}`, ErrInvalidJSON},
		{"missing colon", `{"a" 1}`, ErrInvalidJSON},
		{"key that is not a string", `{1:2}`, ErrInvalidJSON},
		{"trailing comma in an object", `{"a":1,}`, ErrInvalidJSON},
		{"trailing comma in an array", `[1,]`, ErrInvalidJSON},
		{"mismatched closing delimiter", `{"a":1]`, ErrInvalidJSON},
		{"bad literal", `{"a":tru}`, ErrInvalidJSON},
		{"second document", `{}{}`, ErrTrailingData},
		{"second document with a repeat", `{"a":1}{"a":1,"a":2}`, ErrTrailingData},
		{"trailing text", `{"a":1} x`, ErrTrailingData},
		{"trailing closing delimiter", `{"a":1}]`, ErrTrailingData},
		{"arrays nested past the bound", strings.Repeat("[", maxJSONDepth+1) + strings.Repeat("]", maxJSONDepth+1), ErrNestedTooDeep},
		{"objects nested past the bound", strings.Repeat(`{"a":`, maxJSONDepth+1) + "1" + strings.Repeat("}", maxJSONDepth+1), ErrNestedTooDeep},
	} {
		if err := CheckUniqueKeys([]byte(tc.body)); !errors.Is(err, tc.want) {
			t.Errorf("%s: got %v, want %v", tc.name, err, tc.want)
		}
	}
}

// checkFoldedRepeat fails unless an object naming keys a and b is refused as
// repeating a key exactly when bytes.EqualFold reports a and b equal, and is
// accepted otherwise.
func checkFoldedRepeat(t *testing.T, a, b string) {
	t.Helper()
	want := bytes.EqualFold([]byte(a), []byte(b))
	err := CheckUniqueKeys([]byte(`{"` + a + `":1,"` + b + `":2}`))
	if want && !errors.Is(err, ErrRepeatedKey) || !want && err != nil {
		t.Errorf("keys %q and %q: got %v; bytes.EqualFold reports %v", a, b, err, want)
	}
}

// Two keys are one key exactly when bytes.EqualFold, the comparison
// encoding/json matches a key to a struct field with, reports them equal. The
// dotless i and the dotted capital I are their own keys, while the Kelvin sign
// and the long s fold onto ASCII letters.
func TestCheckUniqueKeysFoldsAsBytesEqualFold(t *testing.T) {
	dotlessI, dottedCapitalI := string(rune(0x131)), string(rune(0x130))
	kelvin, longS := string(rune(0x212A)), string(rune(0x17F))
	// bytes.EqualFold gives these the same answer on every Unicode version.
	for _, tc := range []struct {
		a, b   string
		repeat bool
	}{
		{"contents", "CONTENTS", true},
		{"max_tokens", "Max_Tokens", true},
		{"k", kelvin, true},
		{"K", kelvin, true},
		{"s", longS, true},
		{"S", longS, true},
		{"ask", "A" + longS + kelvin, true},
		{"i", dotlessI, false},
		{"I", dotlessI, false},
		{"i", dottedCapitalI, false},
		{"I", dottedCapitalI, false},
		{dotlessI, dottedCapitalI, false},
		{"id", dotlessI + "d", false},
	} {
		if got := bytes.EqualFold([]byte(tc.a), []byte(tc.b)); got != tc.repeat {
			t.Fatalf("bytes.EqualFold(%q, %q) = %v; this case expects %v", tc.a, tc.b, got, tc.repeat)
		}
		checkFoldedRepeat(t, tc.a, tc.b)
	}
	// The long s t and st ligatures fold together under some versions of the
	// Unicode tables only; they are one key exactly when this build's
	// bytes.EqualFold says so.
	checkFoldedRepeat(t, string(rune(0xFB05)), string(rune(0xFB06)))
	checkFoldedRepeat(t, "st", string(rune(0xFB06)))
}

// Over every pair drawn from a set of keys, among them characters whose case
// folding is irregular, an object naming both is refused as a repeat exactly
// when bytes.EqualFold reports the two equal.
func TestCheckUniqueKeysRepeatsExactlyWhenBytesEqualFold(t *testing.T) {
	var keys []string
	for _, r := range []rune{
		'a', 'A', '1', '_',
		// i and I, the dotless i, the dotted capital I.
		'i', 'I', 0x131, 0x130,
		// k and K, the Kelvin sign.
		'k', 'K', 0x212A,
		// s and S, the long s, the long s with a dot above, s with a dot above.
		's', 'S', 0x17F, 0x1E9B, 0x1E60, 0x1E61,
		// The sharp s and the capital sharp s.
		0xDF, 0x1E9E,
		// Sigma, final sigma.
		0x3A3, 0x3C2, 0x3C3,
		// Theta, its symbol and its capital symbol.
		0x398, 0x3B8, 0x3D1, 0x3F4,
		// The iota subscript and the iotas.
		0x345, 0x399, 0x3B9, 0x1FBE,
		// The micro sign and mu.
		0xB5, 0x39C, 0x3BC,
		// A with a ring above, the angstrom sign.
		0xC5, 0xE5, 0x212B,
		// DZ with caron in upper, title and lower case.
		0x1C4, 0x1C5, 0x1C6,
		// A Cherokee letter in upper and lower case.
		0x13A0, 0xAB70,
		// The long s t and st ligatures.
		0xFB05, 0xFB06,
	} {
		keys = append(keys, string(r))
	}
	keys = append(keys, "st", "ST", string(rune(0x17F))+"t", "id", "ID", string(rune(0x131))+"d")
	for _, a := range keys {
		for _, b := range keys {
			checkFoldedRepeat(t, a, b)
		}
	}
}

// The error names where the key repeats, as a path of keys and array indexes,
// and never a value. Keys differing only in case repeat inside free-form
// objects such as function arguments too.
func TestRepeatedKeyErrorNamesThePath(t *testing.T) {
	for _, tc := range []struct{ name, body, want string }{
		{"top level", `{"contents":[],"Contents":[]}`, "request repeats the JSON key Contents"},
		{"inside a part", `{"contents":[{"parts":[{"text":"a"},{"text":"b","TEXT":"c"}]}]}`, "request repeats the JSON key contents[0].parts[1].TEXT"},
		{"case-only twins in function arguments", `{"contents":[{"role":"model","parts":[{"functionCall":{"name":"f","args":{"id":1,"ID":2}}}]}]}`, "request repeats the JSON key contents[0].parts[0].functionCall.args.ID"},
		{"key that is not a plain name", `{"a b":1,"A B":2}`, `request repeats the JSON key ["A B"]`},
		{"long key cut short", `{"` + strings.Repeat("k", 100) + `":1,"` + strings.Repeat("K", 100) + `":2}`, `request repeats the JSON key ["` + strings.Repeat("K", 64) + `…"]`},
	} {
		err := CheckUniqueKeys([]byte(tc.body))
		if !errors.Is(err, ErrRepeatedKey) || err.Error() != tc.want {
			t.Errorf("%s: got %v, want %q", tc.name, err, tc.want)
		}
	}
	err := CheckUniqueKeys([]byte(`{"q":"value-one-not-reported","q":"value-two-not-reported"}`))
	if !errors.Is(err, ErrRepeatedKey) || strings.Contains(err.Error(), "not-reported") {
		t.Errorf("repeated key error = %v; want the key path only, no value", err)
	}
}

// A repeated key's error is its path and nothing else from the body; every
// other refusal is a fixed message. A value never appears in either.
func TestCheckUniqueKeysRefusalMessages(t *testing.T) {
	const marker = "marker-value-not-reported"
	for _, tc := range []struct{ name, body, want string }{
		{"repeated key", `{"q":"` + marker + `-1","q":"` + marker + `-2"}`, "request repeats the JSON key q"},
		{"repeated key in a part", `{"contents":[{"parts":[{"text":"` + marker + `","Text":"` + marker + `"}]}]}`, "request repeats the JSON key contents[0].parts[0].Text"},
		{"truncated after a value", `{"q":"` + marker + `"`, "request body is not valid JSON"},
		{"bad literal", `{"q":` + marker + `}`, "request body is not valid JSON"},
		{"trailing data", `{"q":1} "` + marker + `"`, "request body has data after its JSON value"},
		{"nested too deeply", strings.Repeat(`{"a":`, maxJSONDepth+1) + `"` + marker + `"` + strings.Repeat("}", maxJSONDepth+1), "request JSON is nested too deeply"},
	} {
		err := CheckUniqueKeys([]byte(tc.body))
		if err == nil || err.Error() != tc.want || strings.Contains(err.Error(), marker) {
			t.Errorf("%s: got %v, want %q", tc.name, err, tc.want)
		}
	}
}

// A reported path longer than maxPathBytes keeps its end, after the marker,
// within maxPathBytes in all, and is never cut inside a character.
func TestFormatPathStaysWithinTheBound(t *testing.T) {
	exact := []string{"[" + strings.Repeat("0", maxPathBytes-2) + "]"}
	if got := formatPath(exact); got != exact[0] {
		t.Errorf("path of exactly %d bytes: got %d bytes, want it unchanged", maxPathBytes, len(got))
	}
	over := []string{"[" + strings.Repeat("0", maxPathBytes-1) + "]"}
	if got := formatPath(over); len(got) != maxPathBytes || !strings.HasPrefix(got, pathCutMarker) || !strings.HasSuffix(got, "0]") {
		t.Errorf("path one byte over: got %d bytes %q, want %d starting with the marker", len(got), got, maxPathBytes)
	}
	for _, r := range []rune{'k', 0xE9, 0x20AC, 0x1F600} { // one to four bytes in UTF-8
		segment := `["` + string(r) + `"]`
		var path []string
		for len(strings.Join(path, "")) <= 2*maxPathBytes {
			path = append(path, segment)
		}
		path = append(path, ".last")
		got := formatPath(path)
		if len(got) > maxPathBytes || !strings.HasPrefix(got, pathCutMarker) || !strings.HasSuffix(got, ".last") || !utf8.ValidString(got) {
			t.Errorf("segment %q: got %d bytes %q; want at most %d, starting with the marker and ending with .last", segment, len(got), got, maxPathBytes)
		}
	}
}

// A repeat deep under long keys reports a path cut to the bound, ending at
// the repeated key.
func TestRepeatedKeyErrorPathStaysWithinTheBound(t *testing.T) {
	key := strings.Repeat("k", maxPathKeyBytes)
	const levels = 20
	body := strings.Repeat(`{"`+key+`":`, levels) + `{"q":1,"q":2}` + strings.Repeat("}", levels)
	err := CheckUniqueKeys([]byte(body))
	if !errors.Is(err, ErrRepeatedKey) {
		t.Fatalf("got %v, want a repeated key", err)
	}
	path, ok := strings.CutPrefix(err.Error(), "request repeats the JSON key ")
	if !ok || len(path) > maxPathBytes || !strings.HasPrefix(path, pathCutMarker) || !strings.HasSuffix(path, "."+key+".q") {
		t.Errorf("got %d bytes %q; want at most %d, starting with the marker and ending with the repeated key", len(path), err.Error(), maxPathBytes)
	}
}
