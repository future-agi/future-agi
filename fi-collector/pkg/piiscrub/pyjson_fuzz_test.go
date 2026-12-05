package piiscrub

import (
	"encoding/json"
	"errors"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"unicode/utf8"

	"go.opentelemetry.io/collector/pdata/pcommon"
)

// fuzzSeedTexts returns hand-written seeds plus every text, value and
// attribute value of the golden corpus, both as JSON text and, for strings,
// decoded.
func fuzzSeedTexts(tb testing.TB) []string {
	tb.Helper()
	seeds := []string{
		"",
		"plain text",
		"mail jane.doe@example.com",
		`{"to": "jane.doe@example.com", "n": 14155550134}`,
		`{"a@example.com": 1, "<AT>": 2, "<AT>_2": 3}`,
		`{"note": "\ud800 mail a@b", "note": "x"}`,
		`[NaN, Infinity, -Infinity, 1e999, -0, 2.50, 1E5]`,
		`{"a":"{\"b\":\"x@y\"}"}`,
		`"quoted a@b"`,
		"data:image/png;base64,iVBORw0KGgo=",
		"data:image/png;name=a@b;base64,AAAA",
		"data:image/png;base64,AAAA a@b",
		strings.Repeat("[", 600) + strings.Repeat("]", 600),
		strings.Repeat("[", 200) + `"a@b"` + strings.Repeat("]", 200),
		strings.Repeat("7", 4301),
		"[\"\\u0040\"]",
		"\xff\xfe",
		"{\"k\": \"\xff\"}",
	}

	raw, err := os.ReadFile(filepath.Join("testdata", "golden", "inputs.json"))
	if err != nil {
		tb.Fatalf("read golden inputs: %v", err)
	}
	var corpus struct {
		Strings []struct {
			Text string `json:"text"`
		} `json:"strings"`
		Values []struct {
			Value json.RawMessage `json:"value"`
		} `json:"values"`
		Attributes []struct {
			Attributes map[string]json.RawMessage `json:"attributes"`
		} `json:"attributes"`
	}
	if err := json.Unmarshal(raw, &corpus); err != nil {
		tb.Fatalf("parse golden inputs: %v", err)
	}
	addRaw := func(msg json.RawMessage) {
		seeds = append(seeds, string(msg))
		var s string
		if json.Unmarshal(msg, &s) == nil {
			seeds = append(seeds, s)
		}
	}
	for _, entry := range corpus.Strings {
		seeds = append(seeds, entry.Text)
	}
	for _, entry := range corpus.Values {
		addRaw(entry.Value)
	}
	for _, entry := range corpus.Attributes {
		for _, value := range entry.Attributes {
			addRaw(value)
		}
	}
	return seeds
}

// fuzzScan is an idempotent stand-in for the recognizers: it replaces every
// "@" and any text of 11 or more digits, and its tokens contain neither.
func fuzzScan(text string) string {
	if len(text) >= 11 && strings.Trim(text, "0123456789") == "" {
		return "<NUMBER>"
	}
	return strings.ReplaceAll(text, "@", "<AT>")
}

// FuzzPyJSON checks that the parser never panics, that what it accepts is
// encoded as valid UTF-8, and that the encoding reads back to the same
// value (so encoding is stable).
func FuzzPyJSON(f *testing.F) {
	for _, seed := range fuzzSeedTexts(f) {
		f.Add(seed)
	}
	f.Fuzz(func(t *testing.T, text string) {
		v, _, err := pyLoads(text, valueMaxDepth)
		if err != nil {
			if !errors.Is(err, errPySyntax) && !errors.Is(err, errPyRefused) {
				t.Fatalf("unexpected error kind: %v", err)
			}
			return
		}
		if !utf8.ValidString(text) {
			// The scrubber never parses invalid UTF-8.
			return
		}
		out := pyDumps(v)
		if !utf8.ValidString(out) {
			t.Fatalf("encoding is not valid UTF-8: %q", out)
		}
		again, repeated, err := pyLoads(out, valueMaxDepth)
		if err != nil {
			t.Fatalf("encoding does not parse: %v; %q", err, out)
		}
		if repeated {
			t.Fatalf("encoding repeats a key: %q", out)
		}
		if out2 := pyDumps(again); out2 != out {
			t.Fatalf("encoding is not stable:\n%q\n%q", out, out2)
		}
	})
}

// FuzzScrubValue checks that scrubbing a string or bytes value never
// panics, always leaves a valid UTF-8 string with nothing the scanner would
// replace, and is idempotent.
func FuzzScrubValue(f *testing.F) {
	for _, seed := range fuzzSeedTexts(f) {
		f.Add(seed, false)
		f.Add(seed, true)
	}
	f.Fuzz(func(t *testing.T, text string, asBytes bool) {
		s := &valueTestScanner{scan: fuzzScan}
		v := pcommon.NewValueStr(text)
		if asBytes {
			v = pcommon.NewValueBytes()
			v.Bytes().FromRaw([]byte(text))
		}
		valueScrubOne(v, s)
		if v.Type() != pcommon.ValueTypeStr {
			t.Fatalf("scrubbed value has type %s, want Str", v.Type())
		}
		out := v.Str()
		if !utf8.ValidString(out) {
			t.Fatalf("output is not valid UTF-8: %q", out)
		}
		if strings.Contains(out, "@") {
			t.Fatalf("output keeps a value the scanner replaces: %q", out)
		}
		again := pcommon.NewValueStr(out)
		valueScrubOne(again, s)
		if again.Str() != out {
			t.Fatalf("scrub is not idempotent:\n%q\n%q", out, again.Str())
		}
	})
}
