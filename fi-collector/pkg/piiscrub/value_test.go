package piiscrub

import (
	"encoding/base64"
	"encoding/json"
	"errors"
	"reflect"
	"strconv"
	"strings"
	"testing"

	"go.opentelemetry.io/collector/pdata/pcommon"
)

// valueTestScanner is a deterministic stand-in for the recognizers that
// records every text it is asked to scan.
type valueTestScanner struct {
	scan  func(string) string
	calls map[string]int
}

func (s *valueTestScanner) ScanText(text string, strict bool) (string, error) {
	if !strict {
		return "", errors.New("non-strict scan")
	}
	if s.calls == nil {
		s.calls = make(map[string]int)
	}
	s.calls[text]++
	return s.scan(text), nil
}

// valueEmailScan replaces one address, one card number and one phone
// number, as the recognizers would.
func valueEmailScan(text string) string {
	switch text {
	case "4111111111111111":
		return "<CREDIT_CARD>"
	case "14155550134":
		return "<PHONE_NUMBER>"
	}
	return strings.ReplaceAll(text, "jane.doe@example.com", "<EMAIL_ADDRESS>")
}

// valueTestEscapedAddress is jane.doe@example.com with its "@" written as a
// JSON unicode escape (backslash, "u0040"), as it appears in JSON text.
const valueTestEscapedAddress = `jane.doe\` + `u0040example.com`

func newValueTestScanner() *valueTestScanner {
	return &valueTestScanner{scan: valueEmailScan}
}

// valueTestErrScanner fails every scan.
type valueTestErrScanner struct{}

func (valueTestErrScanner) ScanText(string, bool) (string, error) {
	return "", errors.New("scan failed")
}

func valueScrubTestString(t *testing.T, s valueScanner, in string) string {
	t.Helper()
	v := pcommon.NewValueStr(in)
	valueScrubOne(v, s)
	if v.Type() != pcommon.ValueTypeStr {
		t.Fatalf("scrubbed value has type %s, want Str", v.Type())
	}
	return v.Str()
}

func valueMapKeys(m pcommon.Map) []string {
	var keys []string
	m.Range(func(k string, _ pcommon.Value) bool {
		keys = append(keys, k)
		return true
	})
	return keys
}

func TestScrubValueJSONStrings(t *testing.T) {
	cases := []struct {
		name string
		in   string
		want string
	}{
		{
			name: "tool-call arguments",
			in:   `{"to": "jane.doe@example.com"}`,
			want: `{"to": "<EMAIL_ADDRESS>"}`,
		},
		{
			name: "compact JSON is re-encoded with Python separators",
			in:   `{"to":"jane.doe@example.com","n":[1,2]}`,
			want: `{"to": "<EMAIL_ADDRESS>", "n": [1, 2]}`,
		},
		{
			name: "card number as a JSON integer",
			in:   `{"card": 4111111111111111, "quantity": 2}`,
			want: `{"card": "<CREDIT_CARD>", "quantity": 2}`,
		},
		{
			name: "phone number as a JSON integer",
			in:   `{"to": 14155550134, "retries": 3}`,
			want: `{"to": "<PHONE_NUMBER>", "retries": 3}`,
		},
		{
			name: "non-ASCII text stays unescaped",
			in:   `{"to": "jane.doe@example.com", "greeting": "¡Hola, José! 你好"}`,
			want: `{"to": "<EMAIL_ADDRESS>", "greeting": "¡Hola, José! 你好"}`,
		},
		{
			name: "a repeated key cannot hide a value",
			in:   `{"note": "mail jane.doe@example.com", "note": "all good"}`,
			want: `{"note": "all good"}`,
		},
		{
			name: "a repeated key keeps its first position and last value",
			in:   `{"a": 1, "b": 2, "a": 3}`,
			want: `{"a": 3, "b": 2}`,
		},
		{
			name: "text that is not JSON is scanned",
			in:   `{"to": jane.doe@example.com`,
			want: `{"to": <EMAIL_ADDRESS>`,
		},
		{
			name: "a JSON string scalar is scanned as text",
			in:   `"jane.doe@example.com"`,
			want: `"<EMAIL_ADDRESS>"`,
		},
		{
			name: "an address written with a JSON escape is found",
			in:   `{"to": "` + valueTestEscapedAddress + `"}`,
			want: `{"to": "<EMAIL_ADDRESS>"}`,
		},
		{
			name: "JSON inside a JSON string is scrubbed and re-encoded",
			in:   `{"a":"{\"b\":\"jane.doe@example.com\"}"}`,
			want: `{"a": "{\"b\": \"<EMAIL_ADDRESS>\"}"}`,
		},
		{
			name: "a repeated key inside a JSON string re-encodes both levels",
			in:   `{"a":"{\"b\":1,\"b\":2}"}`,
			want: `{"a": "{\"b\": 2}"}`,
		},
		{
			name: "floats keep Python's repr when re-encoded",
			in:   `{"cost_usd": 0.0042, "score": 0.87, "amount": 4111111111111111.0, "v": 2.50, "big": 1E16, "small": 0.00001, "to": "jane.doe@example.com"}`,
			want: `{"cost_usd": 0.0042, "score": 0.87, "amount": 4111111111111111.0, "v": 2.5, "big": 1e+16, "small": 1e-05, "to": "<EMAIL_ADDRESS>"}`,
		},
		{
			name: "NaN and infinities are written by name",
			in:   `[NaN, Infinity, -Infinity, 1e999, "jane.doe@example.com"]`,
			want: `[NaN, Infinity, -Infinity, Infinity, "<EMAIL_ADDRESS>"]`,
		},
		{
			name: "big integers keep their digits",
			in:   `[123456789012345678901234567890, -0, "jane.doe@example.com"]`,
			want: `[123456789012345678901234567890, 0, "<EMAIL_ADDRESS>"]`,
		},
		{
			name: "media inside JSON keeps its payload",
			in:   `{"img": "data:image/png;base64,iVBORw0KGgo=", "to": "jane.doe@example.com"}`,
			want: `{"img": "data:image/png;base64,iVBORw0KGgo=", "to": "<EMAIL_ADDRESS>"}`,
		},
		{
			name: "a lone surrogate masks its string (conservative)",
			in:   `{"note": "\ud800 mail jane.doe@example.com"}`,
			want: `{"note": "[REDACTED: could not be scanned]"}`,
		},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			if got := valueScrubTestString(t, newValueTestScanner(), tc.in); got != tc.want {
				t.Errorf("scrub(%q)\n got %q\nwant %q", tc.in, got, tc.want)
			}
		})
	}
}

// valueTestEncodeJSON writes text as a JSON string the given number of times.
func valueTestEncodeJSON(t *testing.T, text string, layers int) string {
	t.Helper()
	for range layers {
		var b strings.Builder
		enc := json.NewEncoder(&b)
		enc.SetEscapeHTML(false)
		if err := enc.Encode(text); err != nil {
			t.Fatalf("encode test text: %v", err)
		}
		text = strings.TrimSuffix(b.String(), "\n")
	}
	return text
}

// An escaped line break or tab ends in a letter, which would join the word
// after it. The real recognizers must see the decoded text.
func TestScrubValueEscapedBreakBeforeSecret(t *testing.T) {
	scrub := func(in string) string {
		t.Helper()
		v := pcommon.NewValueStr(in)
		if err := ScrubValue(v, NewCache()); err != nil {
			t.Fatalf("ScrubValue: %v", err)
		}
		return v.Str()
	}
	for _, tc := range []struct{ label, secret, token string }{
		{"Card:", "4111111111111111", "<CREDIT_CARD>"},
		{"Key:", "sk-live-abcdefghij0123456789XY", "<API_KEY>"},
	} {
		for _, sep := range []string{"\n", "\t", "\r", "\r\n"} {
			text, clean := tc.label+sep+tc.secret, tc.label+sep+tc.token
			for layers := 1; layers <= valueMaxJSONLayers; layers++ {
				in, want := valueTestEncodeJSON(t, text, layers), valueTestEncodeJSON(t, clean, layers)
				if got := scrub(in); got != want {
					t.Errorf("scrub(%q)\n got %q\nwant %q", in, got, want)
				}
				// The same string as a member of a JSON document.
				in = `{"output": ` + valueTestEncodeJSON(t, text, layers+1) + `}`
				want = `{"output": ` + valueTestEncodeJSON(t, clean, layers+1) + `}`
				if got := scrub(in); got != want {
					t.Errorf("scrub(%q)\n got %q\nwant %q", in, got, want)
				}
			}
		}
	}

	// The span converters trim Unicode white space before they decode.
	for _, pad := range []string{" ", "\u00a0", "\u0085", "\u2003", "\v", "\f"} {
		for in, want := range map[string]string{
			`"Card:\n4111111111111111"`:   `"Card:\n<CREDIT_CARD>"`,
			`["Card:\n4111111111111111"]`: `["Card:\n<CREDIT_CARD>"]`,
		} {
			for _, padded := range []string{pad + in, in + pad, pad + in + pad} {
				if got := scrub(padded); got != want {
					t.Errorf("scrub(%q) = %q, want %q", padded, got, want)
				}
			}
		}
	}
}

func TestScrubValueJSONStringContents(t *testing.T) {
	cases := []struct {
		name, in, want string
	}{
		{"escaped address", `"` + valueTestEscapedAddress + `"`, `"<EMAIL_ADDRESS>"`},
		{"digits", `"4111111111111111"`, `"<CREDIT_CARD>"`},
		{"object", `"{\"to\":\"jane.doe@example.com\"}"`, `"{\"to\": \"<EMAIL_ADDRESS>\"}"`},
		{"array of numbers", `"[4111111111111111, 2]"`, `"[\"<CREDIT_CARD>\", 2]"`},
		{"repeated key", `"{\"b\":1,\"b\":2}"`, `"{\"b\": 2}"`},
		{"text that only looks like JSON", `"[note] jane.doe@example.com"`, `"[note] <EMAIL_ADDRESS>"`},
		{"non-ASCII text", `"José: jane.doe@example.com"`, `"José: <EMAIL_ADDRESS>"`},
		{"lone surrogate", `"\ud800 jane.doe@example.com"`, `"` + UnscannableValue + `"`},
		{
			"media header",
			`"data:image/png;name=jane.doe@example.com;base64,iVBORw0KGgo="`,
			`"data:image/png;name=<EMAIL_ADDRESS>;base64,iVBORw0KGgo="`,
		},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			if got := valueScrubTestString(t, newValueTestScanner(), tc.in); got != tc.want {
				t.Errorf("scrub(%q)\n got %q\nwant %q", tc.in, got, tc.want)
			}
		})
	}
}

func TestScrubValueUnchangedJSONStringIsByteIdentical(t *testing.T) {
	// Each value maps to the one text the scanner must see.
	for in, scanned := range map[string]string{
		`"all\nclear"`:                   "all\nclear",
		`"caf\` + `u00e9 \/ ok"`:         "café / ok",
		" \t\"all clear\"\r\n":           "all clear",
		"\u00a0\"all clear\"":            "all clear",
		`"\"twice\""`:                    "twice",
		`"{\"a\":1,  \"a b\" : [2.50]}"`: "a b",
	} {
		s := newValueTestScanner()
		if got := valueScrubTestString(t, s, in); got != in {
			t.Errorf("scrub(%q) = %q, want the text unchanged", in, got)
		}
		if s.calls[scanned] != 1 || s.calls[in] != 0 {
			t.Errorf("scrub(%q) scanned %v, want the decoded text once", in, s.calls)
		}
	}
	if got := valueScrubTestString(t, newValueTestScanner(), `""`); got != `""` {
		t.Errorf("scrub of an empty JSON string = %q", got)
	}
}

func TestScrubValueInvalidJSONStringIsScannedAsText(t *testing.T) {
	for _, in := range []string{
		`"mail jane.doe@example.com`,
		`"mail" jane.doe@example.com`,
		`"bad \x escape jane.doe@example.com"`,
		"\"a raw line break\njane.doe@example.com\"",
	} {
		s := newValueTestScanner()
		want := strings.ReplaceAll(in, "jane.doe@example.com", "<EMAIL_ADDRESS>")
		if got := valueScrubTestString(t, s, in); got != want {
			t.Errorf("scrub(%q) = %q, want %q", in, got, want)
		}
		if s.calls[in] != 1 || len(s.calls) != 1 {
			t.Errorf("scrub(%q) scanned %v, want the text as sent once", in, s.calls)
		}
	}
}

func TestScrubValueJSONStringLimits(t *testing.T) {
	const text, object = "mail jane.doe@example.com", `{"to": "jane.doe@example.com"}`
	const cleanText, cleanObject = "mail <EMAIL_ADDRESS>", `{"to": "<EMAIL_ADDRESS>"}`
	// The object is an encoding itself, so one string encoding fewer fits.
	for in, want := range map[string]string{
		valueTestEncodeJSON(t, text, valueMaxJSONLayers):     valueTestEncodeJSON(t, cleanText, valueMaxJSONLayers),
		valueTestEncodeJSON(t, object, valueMaxJSONLayers-1): valueTestEncodeJSON(t, cleanObject, valueMaxJSONLayers-1),
	} {
		if got := valueScrubTestString(t, newValueTestScanner(), in); got != want {
			t.Errorf("scrub(%q)\n got %q\nwant %q", in, got, want)
		}
	}

	for name, in := range map[string]string{
		"text past the limit":    valueTestEncodeJSON(t, text, valueMaxJSONLayers+1),
		"object past the limit":  valueTestEncodeJSON(t, object, valueMaxJSONLayers),
		"far past the limit":     valueTestEncodeJSON(t, text, 12),
		"over-long integer":      valueTestEncodeJSON(t, `{"n": `+strings.Repeat("7", 5000)+`, "to": "jane.doe@example.com"}`, 1),
		"containers nested deep": valueTestEncodeJSON(t, strings.Repeat("[", 5000)+strings.Repeat("]", 5000), 1),
	} {
		s := newValueTestScanner()
		v := pcommon.NewValueStr(in)
		if masked := valueScrubOne(v, s); masked != 1 || v.Str() != UnscannableValue || len(s.calls) != 0 {
			t.Errorf("%s: got %.60q, %d masks and %d scans, want one mask and no scan", name, v.Str(), masked, len(s.calls))
		}
	}

	// Only the refused member of a document is masked.
	in := `["ok", ` + valueTestEncodeJSON(t, text, valueMaxJSONLayers+2) + `]`
	if got, want := valueScrubTestString(t, newValueTestScanner(), in), `["ok", "`+UnscannableValue+`"]`; got != want {
		t.Errorf("scrub(%q) = %q, want %q", in, got, want)
	}
}

// Escapes can take a JSON string over the scan limit although the decoded
// text is within it and is scanned, so the estimate counts it.
func TestProjectDemandCountsOverLongJSONString(t *testing.T) {
	in := `"` + strings.Repeat(`\n`, ScanTextMaxRunes) + `"`
	if got := new(ProjectDemand).leaf(in, scanContent); got != len(in) {
		t.Errorf("demand = %d, want %d", got, len(in))
	}
}

func TestScrubValueUnchangedJSONIsByteIdentical(t *testing.T) {
	texts := []string{
		`{"city":"Zürich",  "greeting" : "¡Hola! 你好",` + "\n" +
			` "values": [1, 2.50, 1767261600000], "escaped": "caf\` + `u00e9"}`,
		`{"sent_at": 1767261600, "sent_at_ms": 1767261600000, "sent_at_us": 1767261600000000, "sent_at_ns": 1767261600000000000, "expires_at": 2147483647, "order_id": 987654321, "account_id": 9123456789, "valid_until": 4102444800, "count": 42, "cost_usd": 0.0042, "score": 0.87, "amount": 4111111111111111.0, "done": true}`,
		`[NaN,1E5,  -0, {"a":null}]`,
		`{"ref":98765432101234567,"note":"ok"}`,
	}
	for _, text := range texts {
		s := newValueTestScanner()
		if got := valueScrubTestString(t, s, text); got != text {
			t.Errorf("scrub(%q) = %q, want the text unchanged", text, got)
		}
	}
}

func TestScrubValueIntegersInJSON(t *testing.T) {
	text := `{"sent_at": 1767261600, "sent_at_ms": 1767261600000, "sent_at_us": 1767261600000000, "sent_at_ns": 1767261600000000000, "expires_at": 2147483647, "order_id": 987654321, "account_id": 9123456789, "valid_until": 4102444800, "count": 42, "cost_usd": 0.0042, "score": 0.87, "amount": 4111111111111111.0, "done": true}`
	s := newValueTestScanner()
	valueScrubTestString(t, s, text)
	for _, number := range []string{
		"1767261600", "1767261600000", "1767261600000000", "1767261600000000000",
		"2147483647", "987654321", "9123456789", "4102444800", "42",
		"0.0042", "0.87", "4111111111111111.0", "4111111111111111",
	} {
		if s.calls[number] != 0 {
			t.Errorf("%s was scanned; timestamps, ids, counts and floats must not be", number)
		}
	}

	s = newValueTestScanner()
	in := `{"ref":98765432101234567,"note":"ok"}`
	if got := valueScrubTestString(t, s, in); got != in {
		t.Errorf("scrub(%q) = %q, want it unchanged", in, got)
	}
	if s.calls["98765432101234567"] != 1 {
		t.Errorf("a 17-digit integer was scanned %d times, want 1", s.calls["98765432101234567"])
	}
}

func TestValueMayBePIINumber(t *testing.T) {
	cases := []struct {
		n    int64
		want bool
	}{
		{4111111111111111, true},     // a test card number
		{14155550134, true},          // a phone number with its country code
		{98765432101234567, true},    // seventeen digits, outside every window
		{4155550134, false},          // ten digits: no country code
		{9123456789, false},          // ten digits: an id
		{4102444800, false},          // ten digits: seconds after 2038
		{999999999, false},           // nine digits
		{1767261600, false},          // epoch seconds
		{1767261600000, false},       // epoch milliseconds
		{1767261600000000, false},    // epoch microseconds
		{1767261600000000000, false}, // epoch nanoseconds
		{2147483647, false},          // the largest signed 32-bit time
		{10_000_000_000, true},       // the smallest 11-digit integer
		{9_999_999_999, false},
		{946_684_800_000, false},  // window start in milliseconds
		{2_147_483_648_000, true}, // window end in milliseconds
		{-14155550134, false},
	}
	for _, tc := range cases {
		got := tc.n >= 0 && valueMayBePIINumber(uint64(tc.n))
		if got != tc.want {
			t.Errorf("valueMayBePIINumber(%d) = %v, want %v", tc.n, got, tc.want)
		}
	}
	if valueMayBePIINumber(10_000_000_000_000_000_000) {
		t.Error("a 20-digit integer must not be scanned")
	}
	if !valueMayBePIINumber(9_999_999_999_999_999_999) {
		t.Error("the largest 19-digit integer must be scanned")
	}

	literals := map[string]bool{
		"4111111111111111":     true,
		"14155550134":          true,
		"-14155550134":         false,
		"10000000000000000000": false,
		"9999999999999999999":  true,
		"1767261600000":        false,
		"42":                   false,
		"":                     false,
	}
	for lit, want := range literals {
		if got := valueMayBePIILiteral(lit); got != want {
			t.Errorf("valueMayBePIILiteral(%q) = %v, want %v", lit, got, want)
		}
	}
}

func TestScrubValueRefusedJSONKeepsNothing(t *testing.T) {
	for _, address := range []string{"jane.doe@example.com", valueTestEscapedAddress} {
		texts := map[string]string{
			"integer past the digit limit": `{"n": ` + strings.Repeat("7", 5000) + `, "to": "` + address + `"}`,
			"nesting past the depth limit": strings.Repeat("[", 5000) + `"` + address + `"` + strings.Repeat("]", 5000),
			"a bare over-long integer":     strings.Repeat("7", 5000) + " " + address,
		}
		for name, text := range texts {
			s := newValueTestScanner()
			if got := valueScrubTestString(t, s, text); got != UnscannableValue {
				t.Errorf("%s: got %.60q..., want UnscannableValue", name, got)
			}
			if len(s.calls) != 0 {
				t.Errorf("%s: the scanner was called %d times, want 0", name, len(s.calls))
			}
		}
	}
}

func TestScrubValueJSONDepthLimit(t *testing.T) {
	deepest := strings.Repeat("[", valueMaxDepth) + `"jane.doe@example.com"` + strings.Repeat("]", valueMaxDepth)
	want := strings.Repeat("[", valueMaxDepth) + `"<EMAIL_ADDRESS>"` + strings.Repeat("]", valueMaxDepth)
	if got := valueScrubTestString(t, newValueTestScanner(), deepest); got != want {
		t.Errorf("JSON nested %d deep was not scrubbed as JSON", valueMaxDepth)
	}
	tooDeep := "[" + deepest + "]"
	if got := valueScrubTestString(t, newValueTestScanner(), tooDeep); got != UnscannableValue {
		t.Errorf("JSON nested %d deep: want UnscannableValue", valueMaxDepth+1)
	}

	// Depth counts across pdata nesting and the JSON text inside it.
	v := pcommon.NewValueSlice()
	v.Slice().AppendEmpty().SetStr(deepest)
	valueScrubOne(v, newValueTestScanner())
	if got := v.Slice().At(0).Str(); got != UnscannableValue {
		t.Errorf("JSON nested %d deep inside a slice: want UnscannableValue", valueMaxDepth)
	}
}

func TestScrubValuePdataDepthLimit(t *testing.T) {
	build := func(depth int) pcommon.Value {
		v := pcommon.NewValueSlice()
		cur := v.Slice()
		for i := 1; i < depth; i++ {
			cur = cur.AppendEmpty().SetEmptySlice()
		}
		cur.AppendEmpty().SetStr("jane.doe@example.com")
		return v
	}
	v := build(valueMaxDepth)
	valueScrubOne(v, newValueTestScanner())
	if v.Type() != pcommon.ValueTypeSlice {
		t.Fatalf("slices nested %d deep were masked", valueMaxDepth)
	}
	leaf := v
	for leaf.Type() == pcommon.ValueTypeSlice {
		leaf = leaf.Slice().At(0)
	}
	if leaf.Str() != "<EMAIL_ADDRESS>" {
		t.Errorf("deepest leaf = %q, want the token", leaf.Str())
	}

	v = build(valueMaxDepth + 1)
	valueScrubOne(v, newValueTestScanner())
	if v.Type() != pcommon.ValueTypeStr || v.Str() != UnscannableValue {
		t.Errorf("slices nested %d deep: want the value masked", valueMaxDepth+1)
	}
}

func TestScrubValueKeyCollisions(t *testing.T) {
	scan := func(text string) string {
		if strings.Contains(text, "@") {
			return "<EMAIL_ADDRESS>"
		}
		return text
	}
	in := `[{"a@example.com": 1, "b@example.com": 2, "<EMAIL_ADDRESS>": 3, "<EMAIL_ADDRESS>_2": 4}]`
	want := `[{"<EMAIL_ADDRESS>_3": 1, "<EMAIL_ADDRESS>_4": 2, "<EMAIL_ADDRESS>": 3, "<EMAIL_ADDRESS>_2": 4}]`
	if got := valueScrubTestString(t, &valueTestScanner{scan: scan}, in); got != want {
		t.Errorf("encoded:\n got %q\nwant %q", got, want)
	}

	v := pcommon.NewValueSlice()
	m := v.Slice().AppendEmpty().SetEmptyMap()
	m.PutInt("a@example.com", 1)
	m.PutInt("b@example.com", 2)
	m.PutInt("<EMAIL_ADDRESS>", 3)
	m.PutInt("<EMAIL_ADDRESS>_2", 4)
	valueScrubOne(v, &valueTestScanner{scan: scan})
	if v.Type() != pcommon.ValueTypeSlice {
		t.Fatalf("value masked")
	}
	got := v.Slice().At(0).Map()
	wantKeys := []string{"<EMAIL_ADDRESS>_3", "<EMAIL_ADDRESS>_4", "<EMAIL_ADDRESS>", "<EMAIL_ADDRESS>_2"}
	keys := valueMapKeys(got)
	if strings.Join(keys, "|") != strings.Join(wantKeys, "|") {
		t.Fatalf("keys = %q, want %q", keys, wantKeys)
	}
	for i, k := range wantKeys {
		val, _ := got.Get(k)
		if val.Int() != int64(i+1) {
			t.Errorf("%s = %d, want %d", k, val.Int(), i+1)
		}
	}
}

func TestValueRenameKeys(t *testing.T) {
	if names := valueRenameKeys([]string{"a", "b"}, []string{"a", "b"}, false); names != nil {
		t.Errorf("no key changed: got %q, want nil", names)
	}
	cases := []struct {
		keys, scanned, want []string
	}{
		{
			keys:    []string{"x@y", "z@y"},
			scanned: []string{"<E>", "<E>"},
			want:    []string{"<E>", "<E>_2"},
		},
		{
			// A later original key is reserved before its turn.
			keys:    []string{"x@y", "<E>"},
			scanned: []string{"<E>", "<E>"},
			want:    []string{"<E>_2", "<E>"},
		},
		{
			keys:    []string{"x@y", "<E>_2", "z@y", "<E>"},
			scanned: []string{"<E>", "<E>_2", "<E>", "<E>"},
			want:    []string{"<E>_3", "<E>_2", "<E>_4", "<E>"},
		},
	}
	for _, tc := range cases {
		got := valueRenameKeys(tc.keys, tc.scanned, false)
		if strings.Join(got, "|") != strings.Join(tc.want, "|") {
			t.Errorf("valueRenameKeys(%q, %q) = %q, want %q", tc.keys, tc.scanned, got, tc.want)
		}
	}
}

func TestScrubValuePdataMap(t *testing.T) {
	v := pcommon.NewValueMap()
	m := v.Map()
	m.PutStr("jane.doe@example.com", "x")
	m.PutStr("<EMAIL_ADDRESS>", "y")
	m.PutStr("note", "mail jane.doe@example.com")
	nested := m.PutEmptyMap("nested")
	nested.PutInt("card", 4111111111111111)
	nested.PutInt("count", 42)
	valueScrubOne(v, newValueTestScanner())

	got := v.Map()
	wantKeys := []string{"<EMAIL_ADDRESS>_2", "<EMAIL_ADDRESS>", "note", "nested"}
	if keys := valueMapKeys(got); strings.Join(keys, "|") != strings.Join(wantKeys, "|") {
		t.Fatalf("keys = %q, want %q", keys, wantKeys)
	}
	if val, _ := got.Get("<EMAIL_ADDRESS>_2"); val.Str() != "x" {
		t.Errorf("renamed key lost its value: %q", val.Str())
	}
	if val, _ := got.Get("note"); val.Str() != "mail <EMAIL_ADDRESS>" {
		t.Errorf("note = %q", val.Str())
	}
	n, _ := got.Get("nested")
	if card, _ := n.Map().Get("card"); card.Type() != pcommon.ValueTypeStr || card.Str() != "<CREDIT_CARD>" {
		t.Errorf("card = %v, want the token", card.AsRaw())
	}
	if count, _ := n.Map().Get("count"); count.Type() != pcommon.ValueTypeInt || count.Int() != 42 {
		t.Errorf("count = %v, want 42", count.AsRaw())
	}
}

func TestScrubValuePdataMapRenameLimit(t *testing.T) {
	const address, token = "jane.doe@example.com", "<EMAIL_ADDRESS>"
	for _, tc := range []struct {
		name   string
		size   int
		rename bool
		masked bool
	}{
		{"rename at limit", valueMaxRenamedMapKeys, true, false},
		{"rename over limit", valueMaxRenamedMapKeys + 1, true, true},
		{"scan in place over limit", valueMaxRenamedMapKeys + 1, false, false},
	} {
		t.Run(tc.name, func(t *testing.T) {
			entries := make(map[string]any, tc.size)
			for i := 0; i < tc.size; i++ {
				key := strconv.Itoa(i)
				if tc.rename && i == tc.size-1 {
					key = address
				}
				entries[key] = "mail " + address
			}
			v := pcommon.NewValueMap()
			if err := v.Map().FromRaw(entries); err != nil {
				t.Fatal("could not build test map")
			}
			s := newValueTestScanner()
			masked := valueScrubOne(v, s)
			if tc.masked {
				if masked != 1 || v.Type() != pcommon.ValueTypeStr || v.Str() != UnscannableValue {
					t.Fatal("oversized map requiring a rename was not masked as one value")
				}
				return
			}
			if masked != 0 || v.Type() != pcommon.ValueTypeMap || v.Map().Len() != tc.size {
				t.Fatal("scannable map did not retain all its entries")
			}
			if _, ok := v.Map().Get(token); ok != tc.rename {
				t.Fatal("unexpected number of renamed keys")
			}
			v.Map().Range(func(key string, child pcommon.Value) bool {
				original := key
				if key == token {
					original = address
				}
				if key == address || s.calls[original] == 0 || child.Type() != pcommon.ValueTypeStr || child.Str() != "mail "+token {
					t.Fatal("map retained an unexpected key or value")
				}
				return true
			})
		})
	}
}

func TestRenamedMapRetainsNestedValues(t *testing.T) {
	v := pcommon.NewValueMap()
	children := v.Map().PutEmptySlice("jane.doe@example.com")
	children.AppendEmpty().SetEmptyMap().PutInt("card", 4111111111111111)
	children.AppendEmpty().SetBool(true)
	children.AppendEmpty().SetDouble(0.5)
	children.AppendEmpty()
	children.AppendEmpty().SetEmptySlice()
	valueScrubOne(v, newValueTestScanner())
	if v.Type() != pcommon.ValueTypeMap {
		t.Fatal("renamed map was not preserved")
	}
	got, ok := v.Map().Get("<EMAIL_ADDRESS>")
	if !ok || got.Type() != pcommon.ValueTypeSlice || got.Slice().Len() != 5 {
		t.Fatal("slice under renamed key was not preserved")
	}
	s := got.Slice()
	card, ok := s.At(0).Map().Get("card")
	if !ok || card.Str() != "<CREDIT_CARD>" || !s.At(1).Bool() || s.At(2).Double() != 0.5 ||
		s.At(3).Type() != pcommon.ValueTypeEmpty || s.At(4).Type() != pcommon.ValueTypeSlice {
		t.Fatal("relocation lost a leaf, its type or its redaction")
	}
}

func TestScrubValueTypes(t *testing.T) {
	s := newValueTestScanner()

	card := pcommon.NewValueInt(4111111111111111)
	valueScrubOne(card, s)
	if card.Type() != pcommon.ValueTypeStr || card.Str() != "<CREDIT_CARD>" {
		t.Errorf("card integer = %v, want the token", card.AsRaw())
	}

	for _, n := range []int64{42, 1767261600000, -4111111111111111, 98765432101234567} {
		v := pcommon.NewValueInt(n)
		valueScrubOne(v, s)
		if v.Type() != pcommon.ValueTypeInt || v.Int() != n {
			t.Errorf("integer %d = %v, want it unchanged", n, v.AsRaw())
		}
	}
	if s.calls["42"] != 0 || s.calls["1767261600000"] != 0 {
		t.Error("short integers and timestamps must not be scanned")
	}

	d := pcommon.NewValueDouble(4111111111111111)
	valueScrubOne(d, s)
	if d.Type() != pcommon.ValueTypeDouble || d.Double() != 4111111111111111 {
		t.Errorf("double changed: %v", d.AsRaw())
	}
	b := pcommon.NewValueBool(true)
	valueScrubOne(b, s)
	if b.Type() != pcommon.ValueTypeBool || !b.Bool() {
		t.Errorf("bool changed: %v", b.AsRaw())
	}
	e := pcommon.NewValueEmpty()
	valueScrubOne(e, s)
	if e.Type() != pcommon.ValueTypeEmpty {
		t.Errorf("empty changed: %v", e.Type())
	}

	text := pcommon.NewValueBytes()
	text.Bytes().FromRaw([]byte("mail jane.doe@example.com"))
	valueScrubOne(text, s)
	if text.Type() != pcommon.ValueTypeStr || text.Str() != "mail <EMAIL_ADDRESS>" {
		t.Errorf("text bytes = %v, want a scanned Str", text.AsRaw())
	}

	jsonBytes := pcommon.NewValueBytes()
	jsonBytes.Bytes().FromRaw([]byte(`{"to": "jane.doe@example.com"}`))
	valueScrubOne(jsonBytes, s)
	if jsonBytes.Type() != pcommon.ValueTypeStr || jsonBytes.Str() != `{"to": "<EMAIL_ADDRESS>"}` {
		t.Errorf("JSON bytes = %v, want the JSON rule applied", jsonBytes.AsRaw())
	}

	clean := pcommon.NewValueBytes()
	clean.Bytes().FromRaw([]byte("nothing here"))
	valueScrubOne(clean, s)
	if clean.Type() != pcommon.ValueTypeStr || clean.Str() != "nothing here" {
		t.Errorf("clean bytes = %v, want a Str", clean.AsRaw())
	}

	binary := pcommon.NewValueBytes()
	binary.Bytes().FromRaw([]byte{0xff, 0xfe, 'a'})
	valueScrubOne(binary, s)
	if binary.Type() != pcommon.ValueTypeStr || binary.Str() != UnscannableValue {
		t.Errorf("binary bytes = %v, want UnscannableValue", binary.AsRaw())
	}

	before := len(s.calls)
	invalid := pcommon.NewValueStr("mail \xff jane.doe@example.com")
	valueScrubOne(invalid, s)
	if invalid.Str() != UnscannableValue {
		t.Errorf("invalid UTF-8 = %q, want UnscannableValue", invalid.Str())
	}
	if len(s.calls) != before {
		t.Error("invalid UTF-8 reached the scanner")
	}
}

func valueTestB64(size int, signature []byte) string {
	buf := make([]byte, size)
	copy(buf, signature)
	for i := len(signature); i < size; i++ {
		buf[i] = byte((i - len(signature)) % 256)
	}
	return base64.StdEncoding.EncodeToString(buf)
}

func TestScrubValueMedia(t *testing.T) {
	pngPayload := valueTestB64(48, []byte("\x89PNG\r\n\x1a\n"))
	wavPayload := valueTestB64(48, []byte("RIFF\x2a\x00\x00\x00WAVE"))
	longUnsigned := valueTestB64(192, nil)
	shortUnsigned := valueTestB64(189, nil)
	longSVG := base64.StdEncoding.EncodeToString([]byte("<svg>" + strings.Repeat("<rect/>", 32) + "</svg>"))

	cases := []struct {
		name, in, want string
	}{
		{"png", "data:image/png;base64,iVBORw0KGgo=", "data:image/png;base64,iVBORw0KGgo="},
		{"audio", "data:audio/wav;base64," + wavPayload, "data:audio/wav;base64," + wavPayload},
		{"octet-stream", "data:application/octet-stream;base64," + longUnsigned, "data:application/octet-stream;base64," + longUnsigned},
		{"empty payload", "data:video/mp4;base64,", "data:video/mp4;base64,"},
		{
			"address in parameter is scanned",
			"data:image/png;name=jane.doe@example.com;base64," + pngPayload,
			"data:image/png;name=<EMAIL_ADDRESS>;base64," + pngPayload,
		},
		{
			// Text after the payload makes the whole value text, which is scanned.
			"text after the payload is scanned",
			"data:image/png;base64," + pngPayload + " jane.doe@example.com",
			"data:image/png;base64," + pngPayload + " <EMAIL_ADDRESS>",
		},
		{
			"not base64",
			"data:image/png,jane.doe@example.com",
			"data:image/png,<EMAIL_ADDRESS>",
		},
		{
			"not a media type",
			"data:text/plain;base64,amFuZQ== jane.doe@example.com",
			"data:text/plain;base64,amFuZQ== <EMAIL_ADDRESS>",
		},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			if got := valueScrubTestString(t, newValueTestScanner(), tc.in); got != tc.want {
				t.Errorf("scrub(%q) = %q, want %q", tc.in, got, tc.want)
			}
		})
	}

	// Accepted media URIs scan only the header, never the payload.
	for _, uri := range []string{
		"data:image/png;base64,iVBORw0KGgo=",
		"data:image/png;tel=14155550134;base64," + pngPayload,
		"data:application/octet-stream;base64," + longUnsigned,
	} {
		s := newValueTestScanner()
		header, _, _ := strings.Cut(uri, ",")
		valueScrubTestString(t, s, uri)
		if s.calls[header] != 1 || len(s.calls) != 1 {
			t.Errorf("for %q: scanned %v, want only header %q", uri, s.calls, header)
		}
	}

	// Rejected media URIs (empty payload, mismatched signature, short unsigned,
	// SVG, uppercase ;BASE64, non-token parameter) are scanned whole.
	for _, uri := range []string{
		"data:video/mp4;base64,",
		"data:image/png;base64,4111111111111111",
		"data:application/octet-stream;base64," + shortUnsigned,
		"data:image/svg+xml;base64," + longSVG,
		"data:image/png;BASE64," + pngPayload,
		"data:image/png;charset;base64," + pngPayload,
	} {
		s := newValueTestScanner()
		valueScrubTestString(t, s, uri)
		if s.calls[uri] != 1 || len(s.calls) != 1 {
			t.Errorf("for %q: scanned %v, want whole value scanned once", uri, s.calls)
		}
	}

	// Real recognizers: kept payloads retain embedded card-shaped digits, while
	// rejected URIs and kept headers redact them.
	const pngWithCard = "iVBORw0KGgoAAAA/4111111111111111"
	unsignedLongWithCard := strings.Repeat("A", 239) + "/4111111111111111"
	unsignedShortWithCard := strings.Repeat("A", 235) + "/4111111111111111"
	svgLongWithCard := "PHN2Zy8+" + strings.Repeat("A", 231) + "/4111111111111111"
	if len(unsignedLongWithCard) != 256 || len(unsignedShortWithCard) != 252 || len(svgLongWithCard) != 256 {
		t.Fatalf("unexpected test payload lengths: %d, %d, %d", len(unsignedLongWithCard), len(unsignedShortWithCard), len(svgLongWithCard))
	}

	realCases := []struct {
		name, in, want string
	}{
		{
			"valid png keeps payload",
			"data:image/png;base64," + pngWithCard,
			"data:image/png;base64," + pngWithCard,
		},
		{
			"valid png scans header parameter and keeps payload",
			"data:image/png;ref=4111111111111111;base64," + pngWithCard,
			"data:image/png;ref=<CREDIT_CARD>;base64," + pngWithCard,
		},
		{
			"mismatched signature redacts payload",
			"data:image/jpeg;base64," + pngWithCard,
			"data:image/jpeg;base64,iVBORw0KGgoAAAA/<CREDIT_CARD>",
		},
		{
			"bare digits declared as png are redacted",
			"data:image/png;base64,4111111111111111",
			"data:image/png;base64,<CREDIT_CARD>",
		},
		{
			"unsigned type at 256 chars keeps payload",
			"data:application/octet-stream;base64," + unsignedLongWithCard,
			"data:application/octet-stream;base64," + unsignedLongWithCard,
		},
		{
			"unsigned type below 256 chars redacts payload",
			"data:application/octet-stream;base64," + unsignedShortWithCard,
			"data:application/octet-stream;base64," + strings.TrimSuffix(unsignedShortWithCard, "4111111111111111") + "<CREDIT_CARD>",
		},
		{
			"svg at 256 chars redacts payload",
			"data:image/svg+xml;base64," + svgLongWithCard,
			"data:image/svg+xml;base64," + strings.TrimSuffix(svgLongWithCard, "4111111111111111") + "<CREDIT_CARD>",
		},
		{
			"uppercase BASE64 marker redacts payload",
			"data:image/png;BASE64," + pngWithCard,
			"data:image/png;BASE64,iVBORw0KGgoAAAA/<CREDIT_CARD>",
		},
	}
	for _, tc := range realCases {
		t.Run(tc.name, func(t *testing.T) {
			v := pcommon.NewValueStr(tc.in)
			if err := ScrubValue(v, NewCache()); err != nil {
				t.Fatalf("ScrubValue: %v", err)
			}
			if got := v.Str(); got != tc.want {
				t.Errorf("ScrubValue(%q)\n got %q\nwant %q", tc.in, got, tc.want)
			}
		})
	}
}

func TestValueSplitMediaDataURI(t *testing.T) {
	pngSig := []byte("\x89PNG\r\n\x1a\n")
	png48 := valueTestB64(48, pngSig)
	png6K := valueTestB64(6*1024, pngSig)
	longUnsigned := valueTestB64(192, nil)  // 256 base64 chars
	shortUnsigned := valueTestB64(189, nil) // 252 base64 chars
	longSVG := base64.StdEncoding.EncodeToString([]byte("<svg xmlns='http://www.w3.org/2000/svg'>" + strings.Repeat("<rect/>", 40) + "</svg>"))

	type splitCase struct {
		name            string
		in              string
		header, payload string
		ok              bool
	}
	valid := func(name, header, payload string) splitCase {
		return splitCase{name: name, in: header + "," + payload, header: header, payload: payload, ok: true}
	}
	rejected := func(name, in string) splitCase {
		return splitCase{name: name, in: in}
	}

	cases := []splitCase{
		// Signed types (all 13 signature groups and aliases).
		valid("png minimal 8-byte signature", "data:image/png;base64", "iVBORw0KGgo="),
		valid("png 48 bytes", "data:image/png;base64", png48),
		valid("png uppercase subtype", "data:image/PNG;base64", png48),
		valid("png 6 KiB payload", "data:image/png;base64", png6K),
		valid("jpeg", "data:image/jpeg;base64", valueTestB64(49, []byte("\xff\xd8\xff\xe0"))),
		valid("jpg alias", "data:image/jpg;base64", valueTestB64(48, []byte("\xff\xd8\xff"))),
		valid("gif87a", "data:image/gif;base64", valueTestB64(48, []byte("GIF87a"))),
		valid("gif89a", "data:image/gif;base64", valueTestB64(48, []byte("GIF89a"))),
		valid("webp", "data:image/webp;base64", valueTestB64(48, []byte("RIFF\x28\x00\x00\x00WEBP"))),
		valid("bmp minimal 2-byte signature", "data:image/bmp;base64", valueTestB64(2, []byte("BM"))),
		valid("audio/wav", "data:audio/wav;base64", valueTestB64(50, []byte("RIFF\x2a\x00\x00\x00WAVE"))),
		valid("audio/x-wav", "data:audio/x-wav;base64", valueTestB64(48, []byte("RIFF\x28\x00\x00\x00WAVE"))),
		valid("audio/wave", "data:audio/wave;base64", valueTestB64(48, []byte("RIFF\x28\x00\x00\x00WAVE"))),
		valid("audio/mpeg ID3", "data:audio/mpeg;base64", valueTestB64(48, []byte("ID3\x04"))),
		valid("audio/mpeg frame sync", "data:audio/mpeg;base64", valueTestB64(48, []byte{0xff, 0xfb, 0x90})),
		valid("audio/mp3 frame sync lower bound", "data:audio/mp3;base64", valueTestB64(48, []byte{0xff, 0xe0})),
		valid("audio/ogg with parameter", "data:audio/ogg;codecs=opus;base64", valueTestB64(48, []byte("OggS"))),
		valid("video/ogg", "data:video/ogg;base64", valueTestB64(48, []byte("OggS"))),
		valid("audio/flac", "data:audio/flac;base64", valueTestB64(48, []byte("fLaC"))),
		valid("audio/x-flac", "data:audio/x-flac;base64", valueTestB64(48, []byte("fLaC"))),
		valid("audio/mp4", "data:audio/mp4;base64", valueTestB64(48, []byte("\x00\x00\x00\x18ftypM4A "))),
		valid("audio/m4a", "data:audio/m4a;base64", valueTestB64(48, []byte("\x00\x00\x00\x1cftypM4A "))),
		valid("audio/x-m4a", "data:audio/x-m4a;base64", valueTestB64(48, []byte("\x00\x00\x00\x1cftypM4A "))),
		valid("video/mp4", "data:video/mp4;base64", valueTestB64(48, []byte("\x00\x00\x00\x18ftypmp42"))),
		valid("video/quicktime ftyp", "data:video/quicktime;base64", valueTestB64(48, []byte("\x00\x00\x00\x14ftypqt  "))),
		valid("video/quicktime wide", "data:video/quicktime;base64", valueTestB64(48, []byte("\x00\x00\x00\x08wide"))),
		valid("video/quicktime mdat", "data:video/quicktime;base64", valueTestB64(48, []byte("\x00\x00\x00\x08mdat"))),
		valid("video/quicktime moov", "data:video/quicktime;base64", valueTestB64(48, []byte("\x00\x00\x02\x00moov"))),
		valid("video/quicktime free", "data:video/quicktime;base64", valueTestB64(48, []byte("\x00\x00\x00\x08free"))),
		valid("video/quicktime skip", "data:video/quicktime;base64", valueTestB64(48, []byte("\x00\x00\x00\x08skip"))),
		valid("video/quicktime pnot", "data:video/quicktime;base64", valueTestB64(48, []byte("\x00\x00\x00\x08pnot"))),
		valid("audio/webm", "data:audio/webm;base64", valueTestB64(48, []byte{0x1a, 0x45, 0xdf, 0xa3})),
		valid("video/webm", "data:video/webm;base64", valueTestB64(48, []byte{0x1a, 0x45, 0xdf, 0xa3})),
		valid("video/x-matroska", "data:video/x-matroska;base64", valueTestB64(48, []byte{0x1a, 0x45, 0xdf, 0xa3})),
		valid("video/x-msvideo", "data:video/x-msvideo;base64", valueTestB64(48, []byte("RIFF\x28\x00\x00\x00AVI "))),
		valid("video/avi", "data:video/avi;base64", valueTestB64(48, []byte("RIFF\x28\x00\x00\x00AVI "))),
		// Unsigned types at the 256-char floor.
		valid("octet-stream 256 chars", "data:application/octet-stream;base64", longUnsigned),
		valid("image/heic 256 chars", "data:image/heic;base64", longUnsigned),
		valid("image/avif 256 chars", "data:image/avif;base64", longUnsigned),
		valid("video/x-unlisted 256 chars", "data:video/x-unlisted;base64", longUnsigned),
		// Signature mismatches.
		rejected("png with zero bytes", "data:image/png;base64,AAAA"),
		rejected("png with bare digits", "data:image/png;base64,4111111111111111"),
		rejected("gif declared as png", "data:image/png;base64,"+valueTestB64(48, []byte("GIF89a"))),
		rejected("long gif declared as png", "data:image/png;base64,"+valueTestB64(6*1024, []byte("GIF89a"))),
		rejected("png declared as jpeg", "data:image/jpeg;base64,"+png48),
		rejected("wav declared as webp", "data:image/webp;base64,"+valueTestB64(48, []byte("RIFF\x28\x00\x00\x00WAVE"))),
		rejected("webp declared as wav", "data:audio/wav;base64,"+valueTestB64(48, []byte("RIFF\x28\x00\x00\x00WEBP"))),
		rejected("truncated wav riff", "data:audio/wav;base64,UklGRg=="),
		rejected("mpeg without frame sync", "data:audio/mpeg;base64,"+valueTestB64(48, []byte{0xff, 0x1f})),
		rejected("mpeg 1-byte payload", "data:audio/mpeg;base64,"+valueTestB64(1, []byte{0xff})),
		rejected("mp4 ftyp at offset 0", "data:video/mp4;base64,"+valueTestB64(48, []byte("ftyp"))),
		rejected("mp4 payload shorter than 8 bytes", "data:video/mp4;base64,"+valueTestB64(7, []byte("\x00\x00\x00\x18fty"))),
		rejected("ogg declared as webm", "data:video/webm;base64,"+valueTestB64(48, []byte("OggS"))),
		rejected("unknown quicktime atom", "data:video/quicktime;base64,"+valueTestB64(48, []byte("\x00\x00\x00\x08zzzz"))),
		// Unsigned types below the 256-char floor.
		rejected("octet-stream 4 chars", "data:application/octet-stream;base64,AA=="),
		rejected("octet-stream 252 chars", "data:application/octet-stream;base64,"+shortUnsigned),
		rejected("image/heic 252 chars", "data:image/heic;base64,"+shortUnsigned),
		// SVG is always rejected, even when >= 256 chars and in any subtype case.
		rejected("svg lowercase", "data:image/svg+xml;charset=utf-8;base64,"+longSVG),
		rejected("svg uppercase", "data:image/SVG+XML;charset=utf-8;base64,"+longSVG),
		// Empty payloads are rejected.
		rejected("empty png payload", "data:image/png;base64,"),
		rejected("empty mp4 payload", "data:video/mp4;base64,"),
		rejected("empty octet-stream payload", "data:application/octet-stream;base64,"),
		// Case-sensitive ;base64 marker (matches backend scrubber).
		rejected("uppercase BASE64 marker", "data:image/png;BASE64,"+png48),
		rejected("mixed-case Base64 marker", "data:image/png;Base64,"+png48),
		// Malformed base64 and URI syntax.
		rejected("length not multiple of 4", "data:image/png;base64,"+png48[:len(png48)-1]),
		rejected("three padding chars", "data:image/png;base64,"+png48+"A==="),
		rejected("all padding chars", "data:image/png;base64,===="),
		rejected("padding inside payload", "data:image/png;base64,iVBORw0KGgo=AAAA"),
		rejected("whitespace in payload", "data:image/png;base64,"+png48[:32]+" "+png48[32:]),
		rejected("trailing newline", "data:image/png;base64,"+png48+"\n"),
		rejected("url-safe alphabet", "data:image/png;base64,"+png48+"AA_-"),
		rejected("parameter without value", "data:image/png;charset;base64,"+png48),
		rejected("empty parameter", "data:image/png;;base64,"+png48),
		rejected("non-token char in parameter", "data:image/png;x=a@b.com;base64,"+png48),
		rejected("non-token char in subtype", "data:image/a@b;base64,"+longUnsigned),
		rejected("slash in subtype", "data:image/a/b;base64,"+longUnsigned),
		rejected("octet-streams typo", "data:application/octet-streams;base64,"+longUnsigned),
		rejected("uppercase octet-stream", "data:application/OCTET-STREAM;base64,"+longUnsigned),
		rejected("application/json", "data:application/json;base64,"+longUnsigned),
		rejected("empty subtype", "data:image/;base64,"+longUnsigned),
		rejected("missing comma", "data:image/png;base64"),
		rejected("missing base64 marker", "data:image/png,"+png48),
		rejected("uppercase DATA scheme", "DATA:image/png;base64,"+png48),
		rejected("leading space", " data:image/png;base64,"+png48),
		rejected("uppercase Image type", "data:Image/png;base64,"+png48),
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			header, payload, ok := valueSplitMediaDataURI(tc.in)
			if ok != tc.ok || header != tc.header || payload != tc.payload {
				t.Errorf("valueSplitMediaDataURI(%q) = %q, %q, %v; want %q, %q, %v",
					tc.in, header, payload, ok, tc.header, tc.payload, tc.ok)
			}
		})
	}
}

func TestScrubAttributesSelection(t *testing.T) {
	newAttrs := func() pcommon.Map {
		m := pcommon.NewMap()
		m.PutStr("input.value", "mail jane.doe@example.com")
		m.PutStr("gen_ai.request.model", "jane.doe@example.com")
		m.PutStr("exception.type", "jane.doe@example.com")
		m.PutStr("jane.doe@example.com", "jane.doe@example.com")
		return m
	}

	content := newAttrs()
	valueScrubAttributes(content, newValueTestScanner(), isScrubbedAttributeKey)
	want := map[string]string{
		"input.value":          "mail <EMAIL_ADDRESS>",
		"gen_ai.request.model": "<EMAIL_ADDRESS>",
		"exception.type":       "jane.doe@example.com",
		"jane.doe@example.com": "jane.doe@example.com",
	}
	for k, w := range want {
		if v, ok := content.Get(k); !ok || v.Str() != w {
			t.Errorf("attribute rule: %s = %q, want %q", k, v.Str(), w)
		}
	}

	all := newAttrs()
	valueScrubAttributes(all, newValueTestScanner(), nil)
	for _, k := range []string{"input.value", "gen_ai.request.model", "exception.type", "jane.doe@example.com"} {
		v, ok := all.Get(k)
		if !ok {
			t.Fatalf("attribute name %q changed; names must be kept", k)
		}
		if strings.Contains(v.Str(), "jane.doe@example.com") {
			t.Errorf("all rule: %s = %q, want it scanned", k, v.Str())
		}
	}
}

func TestScrubValueFailureMasksOnlyThatValue(t *testing.T) {
	panicky := &valueTestScanner{scan: func(text string) string {
		if strings.Contains(text, "boom") {
			panic("recognizer failure")
		}
		return valueEmailScan(text)
	}}
	m := pcommon.NewMap()
	m.PutStr("input.value", "boom jane.doe@example.com")
	m.PutStr("output.value", "jane.doe@example.com")
	m.PutStr("gen_ai.request.model", "boom")
	m.PutStr("exception.type", "boom")
	valueScrubAttributes(m, panicky, isScrubbedAttributeKey)

	if v, _ := m.Get("input.value"); v.Str() != UnscannableValue {
		t.Errorf("panicking value = %q, want UnscannableValue", v.Str())
	}
	if v, _ := m.Get("output.value"); v.Str() != "<EMAIL_ADDRESS>" {
		t.Errorf("other value = %q, want it scrubbed", v.Str())
	}
	if v, _ := m.Get("gen_ai.request.model"); v.Str() != UnscannableValue {
		t.Errorf("panicking whole value = %q, want UnscannableValue", v.Str())
	}
	if v, _ := m.Get("exception.type"); v.Str() != "boom" {
		t.Errorf("unselected value = %q, want it unchanged", v.Str())
	}

	nested := pcommon.NewValueMap()
	nested.Map().PutStr("a", "fine")
	nested.Map().PutEmptySlice("b").AppendEmpty().SetStr("boom")
	valueScrubOne(nested, panicky)
	if nested.Type() != pcommon.ValueTypeStr || nested.Str() != UnscannableValue {
		t.Errorf("a panic inside a map must mask the whole value, got %v", nested.AsRaw())
	}

	failing := pcommon.NewValueStr(`{"to": "jane.doe@example.com"}`)
	valueScrubOne(failing, valueTestErrScanner{})
	if failing.Str() != UnscannableValue {
		t.Errorf("a scan error must mask the value, got %q", failing.Str())
	}
}

func TestScrubValueBudgetExhaustedInsideJSON(t *testing.T) {
	// Exhaust the two available units inside an embedded document, then
	// revisit a cached token and a new clean leaf.
	c := cacheWithSmallAllowance(2)
	v := pcommon.NewValueStr(`{"turns":["one@example.com","{\"pair\":[\"two@example.com\",\"three\\u0040example.com\"]}","one@example.com","all clear"]}`)
	want := `{"turns": ["<EMAIL_ADDRESS>", "{\"pair\": [\"<EMAIL_ADDRESS>\", \"` + UnscannableValue + `\"]}", "<EMAIL_ADDRESS>", "all clear"]}`
	if masked := valueScrubOne(v, c); masked != 1 || v.Str() != want || c.MaskedByBudget() != 1 || c.MaskedByCap() != 0 {
		t.Fatal("embedded document lost a safe leaf, retained a refused leaf, or miscounted a work mask")
	}
}

func TestValueWholeRefusalCollapsesDiscardedWorkMasks(t *testing.T) {
	c := cacheWithSmallAllowance(1)
	v := pcommon.NewValueSlice()
	for _, s := range []string{"one@example.com", "two@example.com", "three@example.com"} {
		v.Slice().AppendEmpty().SetStr(s)
	}
	deep := v.Slice()
	for range valueMaxDepth {
		deep = deep.AppendEmpty().SetEmptySlice()
	}
	if n := valueScrubOne(v, c); n != 1 || v.Type() != pcommon.ValueTypeStr || v.Str() != UnscannableValue || c.MaskedByBudget() != n {
		t.Fatal("discarded leaves must count as one visible mask, without losing the work-limit signal")
	}
}

func TestScrubValueLengthLimitIsPerLeaf(t *testing.T) {
	// The document is over the cap in code points, and even the in-limit
	// leaf is over the cap in bytes. Only the over-limit leaf is masked.
	atLimit := strings.Repeat("é", ScanTextMaxRunes)
	cache := NewCache()
	messages := pcommon.NewValueStr(`[{"content":"` + atLimit + `"},{"content":"user@example.com"}]`)
	if err := ScrubValue(messages, cache); err != nil ||
		messages.Str() != `[{"content": "`+atLimit+`"}, {"content": "<EMAIL_ADDRESS>"}]` {
		t.Fatal("large messages array did not retain its individually scannable leaves")
	}
	v := pcommon.NewValueStr(`["` + atLimit + `","` + atLimit + `é","user@example.com"]`)
	if err := ScrubValue(v, cache); err != nil {
		t.Fatal("value scrub failed")
	}
	if v.Str() != `["`+atLimit+`", "`+UnscannableValue+`", "<EMAIL_ADDRESS>"]` {
		t.Fatal("length limit did not preserve the in-limit leaves")
	}
}

func TestCallNumberAttributes(t *testing.T) {
	for _, scrub := range []func(pcommon.Map, *Cache) error{ScrubContentAttributes, ScrubAllAttributes} {
		for _, key := range []string{"gen_ai.voice.from_number", "GEN_AI.VOICE.TO_NUMBER"} {
			m := pcommon.NewMap()
			for _, in := range []string{"unavailable", " ", "data:image/png;base64,iVBORw0KGgo=", "data:image/png;base64,AAAA", "", "<PHONE_NUMBER>"} {
				m.PutStr(key, in)
				if err := scrub(m, NewCache()); err != nil {
					t.Fatal("attribute scrub failed")
				}
				got, ok := m.Get(key)
				want := "<PHONE_NUMBER>"
				if in == "" {
					want = ""
				}
				if !ok || got.Str() != want {
					t.Fatal("call endpoint string did not follow the unconditional token rule")
				}
			}
			m.PutInt(key, 42)
			if err := scrub(m, NewCache()); err != nil {
				t.Fatal("attribute scrub failed")
			}
			if got, _ := m.Get(key); got.Type() != pcommon.ValueTypeInt || got.Int() != 42 {
				t.Fatal("non-string call endpoint did not use the normal value rules")
			}
		}
	}
}

func TestScrubValueNilCache(t *testing.T) {
	v := pcommon.NewValueStr("jane.doe@example.com")
	if err := ScrubValue(v, nil); err == nil {
		t.Error("ScrubValue with a nil cache returned nil")
	}
	m := pcommon.NewMap()
	m.PutStr("input.value", "jane.doe@example.com")
	if err := ScrubContentAttributes(m, nil); err == nil {
		t.Error("ScrubContentAttributes with a nil cache returned nil")
	}
	if err := ScrubAllAttributes(m, nil); err == nil {
		t.Error("ScrubAllAttributes with a nil cache returned nil")
	}
}

// TestScrubValueWithCache runs the real scan through a Cache.
func TestScrubValueWithCache(t *testing.T) {
	c := NewCache()
	v := pcommon.NewValueStr(`{"to": "jane.doe@example.com", "n": 2}`)
	if err := ScrubValue(v, c); err != nil {
		t.Fatalf("ScrubValue: %v", err)
	}
	if got, want := v.Str(), `{"to": "<EMAIL_ADDRESS>", "n": 2}`; got != want {
		t.Errorf("got %q, want %q", got, want)
	}

	m := pcommon.NewMap()
	m.PutStr("output.value", "mail jane.doe@example.com")
	m.PutStr("gen_ai.request.model", "jane.doe@example.com")
	m.PutStr("llm.prompt.model", "jane.doe@example.com")
	if err := ScrubContentAttributes(m, c); err != nil {
		t.Fatalf("ScrubContentAttributes: %v", err)
	}
	if v, _ := m.Get("output.value"); v.Str() != "mail <EMAIL_ADDRESS>" {
		t.Errorf("output.value = %q", v.Str())
	}
	if v, _ := m.Get("gen_ai.request.model"); v.Str() != "<EMAIL_ADDRESS>" {
		t.Errorf("gen_ai.request.model = %q, want it scrubbed whole", v.Str())
	}
	if v, _ := m.Get("llm.prompt.model"); v.Str() != "jane.doe@example.com" {
		t.Errorf("llm.prompt.model = %q, want it unchanged", v.Str())
	}
}

// Whole-value attributes get the content value rules: native maps and JSON
// text are walked, integers that could be a card number are scanned, and
// tag lists are scanned element by element.
func TestScrubContentAttributesWholeValueKeys(t *testing.T) {
	m := pcommon.NewMap()
	params := m.PutEmptyMap("gen_ai.request.parameters")
	params.PutStr("user", "jane.doe@example.com")
	params.PutInt("max_tokens", 256)
	m.PutStr("llm.invocation_parameters", `{"user": "jane.doe@example.com", "n": 2}`)
	m.PutStr("metadata", `{"customer": "jane.doe@example.com"}`)
	m.PutEmptyMap("user.metadata").PutStr("email", "jane.doe@example.com")
	tags := m.PutEmptySlice("tag.tags")
	tags.AppendEmpty().SetStr("vip")
	tags.AppendEmpty().SetStr("jane.doe@example.com")
	m.PutStr("langfuse.trace.tags", `["vip", "jane.doe@example.com"]`)
	m.PutInt("LLM.Provider", 4111111111111111)
	m.PutStr("Langfuse.Observation.Model.Name", "jane.doe@example.com")
	m.PutStr("langfuse.observation.modelx", "jane.doe@example.com")
	m.PutStr("llm.invocation_parameters.temperature", "jane.doe@example.com")
	valueScrubAttributes(m, newValueTestScanner(), isScrubbedAttributeKey)

	want := map[string]any{
		"gen_ai.request.parameters":             map[string]any{"user": "<EMAIL_ADDRESS>", "max_tokens": int64(256)},
		"llm.invocation_parameters":             `{"user": "<EMAIL_ADDRESS>", "n": 2}`,
		"metadata":                              `{"customer": "<EMAIL_ADDRESS>"}`,
		"user.metadata":                         map[string]any{"email": "<EMAIL_ADDRESS>"},
		"tag.tags":                              []any{"vip", "<EMAIL_ADDRESS>"},
		"langfuse.trace.tags":                   `["vip", "<EMAIL_ADDRESS>"]`,
		"LLM.Provider":                          "<CREDIT_CARD>",
		"Langfuse.Observation.Model.Name":       "<EMAIL_ADDRESS>",
		"langfuse.observation.modelx":           "jane.doe@example.com",
		"llm.invocation_parameters.temperature": "jane.doe@example.com",
	}
	got := m.AsRaw()
	if len(got) != len(want) {
		t.Fatalf("attributes = %v, want %v", got, want)
	}
	for k, w := range want {
		if !reflect.DeepEqual(got[k], w) {
			t.Errorf("%s = %#v, want %#v", k, got[k], w)
		}
	}
}
