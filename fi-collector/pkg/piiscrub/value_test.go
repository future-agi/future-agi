package piiscrub

import (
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
			in:   `{"img": "data:image/png;base64,AAAA", "to": "jane.doe@example.com"}`,
			want: `{"img": "data:image/png;base64,AAAA", "to": "<EMAIL_ADDRESS>"}`,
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

func TestScrubValueMedia(t *testing.T) {
	cases := []struct {
		name, in, want string
	}{
		{"png", "data:image/png;base64,iVBORw0KGgo=", "data:image/png;base64,iVBORw0KGgo="},
		{"audio", "data:audio/wav;base64,UklGRg==", "data:audio/wav;base64,UklGRg=="},
		{"octet-stream", "data:application/octet-stream;base64,AAAA", "data:application/octet-stream;base64,AAAA"},
		{"empty payload", "data:video/mp4;base64,", "data:video/mp4;base64,"},
		{
			"header is scanned",
			"data:image/png;name=jane.doe@example.com;base64,AAAA",
			"data:image/png;name=<EMAIL_ADDRESS>;base64,AAAA",
		},
		{
			// Python keeps any text after a media prefix; here text after the
			// payload makes the whole value text, which is scanned.
			"text after the payload is scanned",
			"data:image/png;base64,AAAA jane.doe@example.com",
			"data:image/png;base64,AAAA <EMAIL_ADDRESS>",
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

	s := newValueTestScanner()
	valueScrubTestString(t, s, "data:image/png;base64,iVBORw0KGgo=")
	if s.calls["data:image/png;base64"] != 1 || len(s.calls) != 1 {
		t.Errorf("scanned %v, want only the header", s.calls)
	}
}

func TestValueSplitMediaDataURI(t *testing.T) {
	cases := []struct {
		in              string
		header, payload string
		ok              bool
	}{
		{"data:image/png;base64,AAAA", "data:image/png;base64", "AAAA", true},
		{"data:image/svg+xml;charset=utf-8;BASE64,AA+/", "data:image/svg+xml;charset=utf-8;BASE64", "AA+/", true},
		{"data:application/octet-stream;base64,AA==", "data:application/octet-stream;base64", "AA==", true},
		{"data:application/octet-stream;base64,A===", "", "", false},
		{"data:application/octet-streams;base64,AA", "", "", false},
		{"data:application/json;base64,AA", "", "", false},
		{"data:image/;base64,AA", "", "", false},
		{"data:image/png;base64", "", "", false},
		{"data:image/png,AAAA", "", "", false},
		{"data:image/png;base64,AA AA", "", "", false},
		{"data:image/png;base64,AA_-", "", "", false},
		{"data:image/png;base64,AA=A", "", "", false},
		{"DATA:image/png;base64,AA", "", "", false},
		{" data:image/png;base64,AA", "", "", false},
		{"data:Image/png;base64,AA", "", "", false},
	}
	for _, tc := range cases {
		header, payload, ok := valueSplitMediaDataURI(tc.in)
		if ok != tc.ok || header != tc.header || payload != tc.payload {
			t.Errorf("valueSplitMediaDataURI(%q) = %q, %q, %v; want %q, %q, %v",
				tc.in, header, payload, ok, tc.header, tc.payload, tc.ok)
		}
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
			for _, in := range []string{"unavailable", " ", "data:image/png;base64,AAAA", "", "<PHONE_NUMBER>"} {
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
