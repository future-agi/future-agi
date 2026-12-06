package piiscrub

import (
	"errors"
	"math"
	"strconv"
	"strings"
	"testing"
)

// The expected texts below are what Python's json.dumps(json.loads(in),
// ensure_ascii=False) gives, falling back to json.dumps(json.loads(in)) when
// the first is not valid UTF-8.
func TestPyLoadsDumps(t *testing.T) {
	cases := []struct {
		name, in, want string
	}{
		{"empty object", `{}`, `{}`},
		{"empty array", `[]`, `[]`},
		{"whitespace", " \t\r\n[ ] \n", `[]`},
		{
			"separators",
			` {"a" : [1,2 , {"b":null}],"c":true,"d":false} `,
			`{"a": [1, 2, {"b": null}], "c": true, "d": false}`,
		},
		{"string scalar", `"x"`, `"x"`},
		{
			"float repr",
			`[1.0, 2.50, 100.0, 1e2, 1E-5, 0.0001, 0.0042, 0.87, 1e16, 1e15, 4111111111111111.0, -0.0, 0.1, 1.5e300, 5e-324, 1.7976931348623157e308, 1e+2, 12.5e-1]`,
			`[1.0, 2.5, 100.0, 100.0, 1e-05, 0.0001, 0.0042, 0.87, 1e+16, 1000000000000000.0, 4111111111111111.0, -0.0, 0.1, 1.5e+300, 5e-324, 1.7976931348623157e+308, 100.0, 1.25]`,
		},
		{
			"non-finite floats",
			`[NaN, Infinity, -Infinity, 1e400, -1e400, 1e-400]`,
			`[NaN, Infinity, -Infinity, Infinity, -Infinity, 0.0]`,
		},
		{
			"integers keep their digits",
			`[0, -0, 7, -7, 123456789012345678, 12345678901234567890123]`,
			`[0, 0, 7, -7, 123456789012345678, 12345678901234567890123]`,
		},
		{
			"escapes",
			`["a\"b\\c\/d\b\f\n\r\t\u0001\u001f\u007féé <>&"]`,
			`["a\"b\\c/d\b\f\n\r\t\u0001\u001f` + "\u007féé " + `<>&"]`,
		},
		{"tokens are not HTML-escaped", `{"to":"<EMAIL_ADDRESS>"}`, `{"to": "<EMAIL_ADDRESS>"}`},
		{"raw non-ASCII", `["Zürich ¡Hola! 你好 😀"]`, `["Zürich ¡Hola! 你好 😀"]`},
		{"surrogate pair", `["\` + `ud83d\` + `ude00"]`, `["😀"]`},
		{"lone high surrogate", `["\ud800 x", "é"]`, `["\ud800 x", "\` + `u00e9"]`},
		{"lone low surrogate", `["\udc00"]`, `["\udc00"]`},
		{"high surrogate then a BMP escape", `["\ud800\` + `u0041"]`, `["\ud800A"]`},
		{"lone surrogate with astral text", `["\ud800", "😀", "` + "\u007f" + `"]`, `["\ud800", "\` + `ud83d\` + `ude00", "\u007f"]`},
		{"surrogate in a key", `{"\udfff": 1}`, `{"\udfff": 1}`},
		{"repeated key", `{"a": 1, "b": 2, "a": 3}`, `{"a": 3, "b": 2}`},
		{"nested repeated key", `[{"a": {"x": 1, "x": [2]}}]`, `[{"a": {"x": [2]}}]`},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			v, _, err := pyLoads(tc.in, valueMaxDepth)
			if err != nil {
				t.Fatalf("pyLoads(%q): %v", tc.in, err)
			}
			if got := pyDumps(v); got != tc.want {
				t.Errorf("pyDumps(pyLoads(%q))\n got %q\nwant %q", tc.in, got, tc.want)
			}
		})
	}
}

func TestPyLoadsRepeatedKeys(t *testing.T) {
	for in, want := range map[string]bool{
		`{"a": 1, "b": 2}`:          false,
		`{"a": 1, "a": 1}`:          true,
		`[{"a": 1}, {"a": 1}]`:      false,
		`[{"x": {"a": 1, "a": 2}}]`: true,
		`"{\"a\": 1, \"a\": 2}"`:    false, // a string, not an object
	} {
		_, repeated, err := pyLoads(in, valueMaxDepth)
		if err != nil {
			t.Fatalf("pyLoads(%q): %v", in, err)
		}
		if repeated != want {
			t.Errorf("pyLoads(%q) repeated = %v, want %v", in, repeated, want)
		}
	}

	// A large object uses the key index; a repeat must still be found.
	var b strings.Builder
	b.WriteString("{")
	for i := 0; i < 40; i++ {
		b.WriteString(`"k` + strconv.Itoa(i) + `": ` + strconv.Itoa(i) + ", ")
	}
	b.WriteString(`"k3": "last"}`)
	v, repeated, err := pyLoads(b.String(), valueMaxDepth)
	if err != nil || !repeated {
		t.Fatalf("large object: repeated = %v, err = %v", repeated, err)
	}
	if len(v.members) != 40 || v.members[3].key != "k3" || v.members[3].val.s != "last" {
		t.Errorf("large object: repeated key not kept at its first position with its last value")
	}
}

func TestPyLoadsSyntaxErrors(t *testing.T) {
	for _, in := range []string{
		"",
		" ",
		"{",
		"[",
		`"abc`,
		"[1,]",
		`{"a": 1,}`,
		`{'a': 1}`,
		`{"a" 1}`,
		`{1: 2}`,
		"[1 2]",
		"01",
		"-01",
		"1.",
		".5",
		"-",
		"+1",
		"1e",
		"1e+",
		"[1] x",
		"\xef\xbb\xbf[]", // a leading byte order mark
		" []",
		"[1]\v",
		"nul",
		"nan",
		"-NaN",
		"infinity",
		"True",
		"None",
		"\"a\x01\"",
		"\"a\tb\"",
		`"\x"`,
		`"\u12G4"`,
		`"\u12"`,
		`"\ud800\u12G4"`,
		"hello",
		`{"to": jane.doe@example.com`,
		"12 apples",
	} {
		_, _, err := pyLoads(in, valueMaxDepth)
		if !errors.Is(err, errPySyntax) {
			t.Errorf("pyLoads(%q) error = %v, want errPySyntax", in, err)
		}
	}
}

func TestPyLoadsScalars(t *testing.T) {
	cases := map[string]pyKind{
		"1":          pyInt,
		"-1.5":       pyFloat,
		"1E5":        pyFloat,
		"true":       pyBool,
		"null":       pyNull,
		`"s"`:        pyStr,
		"NaN":        pyFloat,
		"-Infinity":  pyFloat,
		" 42 ":       pyInt,
		`"\ud800"`:   pyStr,
		"0.0000e-00": pyFloat,
	}
	for in, want := range cases {
		v, _, err := pyLoads(in, valueMaxDepth)
		if err != nil {
			t.Errorf("pyLoads(%q): %v", in, err)
			continue
		}
		if v.kind != want {
			t.Errorf("pyLoads(%q) kind = %d, want %d", in, v.kind, want)
		}
	}
}

func TestPyLoadsRefused(t *testing.T) {
	digits := strings.Repeat("7", pyMaxIntDigits)
	ok := []string{
		digits,
		"-" + digits,
		"[" + digits + "]",
		"0." + strings.Repeat("7", 5000), // floats have no digit limit
		strings.Repeat("7", 5000) + ".5", // nor do their integer parts
		strings.Repeat("7", 5000) + "e1", // an exponent makes a float
		strings.Repeat("[", 10) + strings.Repeat("]", 10),
	}
	for _, in := range ok {
		if _, _, err := pyLoads(in, valueMaxDepth); err != nil {
			t.Errorf("pyLoads(%.40q...): %v, want success", in, err)
		}
	}

	refused := []string{
		digits + "7",
		"-" + digits + "7",
		"[" + digits + "7]",
		// Reached before the syntax error that follows it.
		"[" + digits + "7, x",
		digits + "7 apples",
		`{"n": ` + digits + `7, "to": "jane.doe@example.com"`,
	}
	for _, in := range refused {
		if _, _, err := pyLoads(in, valueMaxDepth); !errors.Is(err, errPyRefused) {
			t.Errorf("pyLoads(%.40q...) error = %v, want errPyRefused", in, err)
		}
	}

	depth := []struct {
		in       string
		maxDepth int
		want     error
	}{
		{"[[1]]", 2, nil},
		{"[[1]]", 1, errPyRefused},
		{`{"a": {"b": []}}`, 3, nil},
		{`{"a": {"b": []}}`, 2, errPyRefused},
		{"[", 0, errPyRefused},
		{"[[[[x", 2, errPyRefused}, // the depth is reached before the syntax error
		{"[[x", 2, errPySyntax},
		{"1", 0, nil},
		{"[1], [[[", 1, errPySyntax},
	}
	for _, tc := range depth {
		_, _, err := pyLoads(tc.in, tc.maxDepth)
		if !errors.Is(err, tc.want) || (tc.want == nil && err != nil) {
			t.Errorf("pyLoads(%q, %d) error = %v, want %v", tc.in, tc.maxDepth, err, tc.want)
		}
	}
}

func TestPyFloatRepr(t *testing.T) {
	cases := []struct {
		f    float64
		want string
	}{
		{0, "0.0"},
		{math.Copysign(0, -1), "-0.0"},
		{1, "1.0"},
		{-1, "-1.0"},
		{2.5, "2.5"},
		{0.1, "0.1"},
		{0.0042, "0.0042"},
		{0.87, "0.87"},
		{0.0001, "0.0001"},
		{0.00001, "1e-05"},
		{0.000123, "0.000123"},
		{0.0000123, "1.23e-05"},
		{123.0, "123.0"},
		{1e15, "1000000000000000.0"},
		{1e16, "1e+16"},
		{9999999999999998, "9999999999999998.0"},
		{4111111111111111, "4111111111111111.0"},
		{12345678901234567890, "1.2345678901234567e+19"},
		{1.5e300, "1.5e+300"},
		{-1.5e-300, "-1.5e-300"},
		{5e-324, "5e-324"},
		{math.MaxFloat64, "1.7976931348623157e+308"},
		{1e100, "1e+100"},
		{math.NaN(), "NaN"},
		{math.Inf(1), "Infinity"},
		{math.Inf(-1), "-Infinity"},
	}
	for _, tc := range cases {
		if got := pyFloatRepr(tc.f); got != tc.want {
			t.Errorf("pyFloatRepr(%v) = %q, want %q", tc.f, got, tc.want)
		}
	}
}

func TestPyDumpsInvalidBytesFallBackToASCII(t *testing.T) {
	got := pyDumps(pyValue{kind: pyList, items: []pyValue{
		{kind: pyStr, s: "a\xffb"},
		{kind: pyStr, s: "é"},
	}})
	// Written with concatenation so the escapes stay literal backslash text.
	if want := `["a\` + `ufffdb", "\` + `u00e9"]`; got != want {
		t.Errorf("got %q, want %q", got, want)
	}
}
