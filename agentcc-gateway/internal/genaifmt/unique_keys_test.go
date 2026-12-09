package genaifmt

import (
	"errors"
	"fmt"
	"strings"
	"testing"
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
		{"repeat at top level", `{"contents":[],"contents":[]}`, errRepeatedKey},
		{"repeat differing only in case", `{"contents":[],"Contents":[]}`, errRepeatedKey},
		{"repeat differing only in case inside a part", `{"contents":[{"parts":[{"text":"a","TEXT":"b"}]}]}`, errRepeatedKey},
		{"repeat folded from the Kelvin sign", `{"kind":1,"` + string(rune(0x212A)) + `ind":2}`, errRepeatedKey},
		{"repeat inside a part", `{"contents":[{"role":"user","parts":[{"text":"a","text":"b"}]}]}`, errRepeatedKey},
		{"repeat in a later array element", `[{"a":1},{"b":1,"b":2}]`, errRepeatedKey},
		{"repeat after a nested value", `{"a":{"b":1},"c":[{"d":2}],"a":{"b":1}}`, errRepeatedKey},
		{"repeat deep in function arguments", `{"args":{"x":[[{"k":1,"k":2}]]}}`, errRepeatedKey},
		{"repeat spelled with an escape", `{"a":1,"` + unicodeEscaped("a") + `":2}`, errRepeatedKey},
		{"field repeat spelled with an escape", `{"contents":[],"` + unicodeEscaped("c") + `ontents":[]}`, errRepeatedKey},
		{"empty body", ``, errInvalidJSON},
		{"truncated object", `{"a":1`, errInvalidJSON},
		{"truncated array", `[1,2`, errInvalidJSON},
		{"truncated after a key", `{"a"`, errInvalidJSON},
		{"missing value", `{"a":}`, errInvalidJSON},
		{"missing colon", `{"a" 1}`, errInvalidJSON},
		{"key that is not a string", `{1:2}`, errInvalidJSON},
		{"trailing comma in an object", `{"a":1,}`, errInvalidJSON},
		{"trailing comma in an array", `[1,]`, errInvalidJSON},
		{"mismatched closing delimiter", `{"a":1]`, errInvalidJSON},
		{"bad literal", `{"a":tru}`, errInvalidJSON},
		{"second document", `{}{}`, errTrailingData},
		{"second document with a repeat", `{"a":1}{"a":1,"a":2}`, errTrailingData},
		{"trailing text", `{"a":1} x`, errTrailingData},
		{"trailing closing delimiter", `{"a":1}]`, errTrailingData},
		{"arrays nested past the bound", strings.Repeat("[", maxJSONDepth+1) + strings.Repeat("]", maxJSONDepth+1), errNestedTooDeep},
		{"objects nested past the bound", strings.Repeat(`{"a":`, maxJSONDepth+1) + "1" + strings.Repeat("}", maxJSONDepth+1), errNestedTooDeep},
	} {
		if err := CheckUniqueKeys([]byte(tc.body)); !errors.Is(err, tc.want) {
			t.Errorf("%s: got %v, want %v", tc.name, err, tc.want)
		}
	}
}
