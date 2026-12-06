package piiscrub

import (
	"bytes"
	"encoding/json"
	"os"
	"strings"
	"testing"

	"go.opentelemetry.io/collector/pdata/pcommon"
)

// The reference doesn't include finding offsets for these two layers. Pin
// each permitted difference as *additional* replacements of unique literal
// byte ranges in the Python output. Everything outside those ranges must be
// byte-identical, including every Python token, in its original position
// relative to the surrounding text. Merely counting tokens is not enough.
type layerExtraMask struct{ literal, token string }

type layerException struct {
	reason string
	key    string // top-level attribute name; empty for the values layer
	extra  []layerExtraMask
}

const (
	layerMediaReason = "Only a complete base64 media URI keeps its payload; trailing text is scanned."
	layerPhoneReason = "The phone-shaped matcher also masks the nine-digit sample rejected by Python."
)

// layerExceptions are the superset matcher's. The parity matcher has the same
// exceptions without the layerPhoneReason ones (layerExceptionsFor): its phone
// numbers match Python's, and a metadata divergence would be listed with its
// own reason.
var layerExceptions = map[string]layerException{
	"attr-event-choice-01": {"The collector treats gen_ai.choice as content.", "gen_ai.choice", []layerExtraMask{{"user@example.com", "<EMAIL_ADDRESS>"}}},
	"attr-media-01":        {layerMediaReason, "input.value", []layerExtraMask{{"user@example.com", "<EMAIL_ADDRESS>"}}},
	"attr-messages-input-01": {layerPhoneReason, "gen_ai.input.messages", []layerExtraMask{
		{"123-45-6789", "<PHONE_NUMBER>"},
	}},
	"value-media-audio-01": {layerMediaReason, "", []layerExtraMask{
		{"user@example.com", "<EMAIL_ADDRESS>"}, {"212-555-0123", "<PHONE_NUMBER>"},
	}},
	"value-media-image-01":   {layerMediaReason, "", []layerExtraMask{{"user@example.com", "<EMAIL_ADDRESS>"}}},
	"value-media-in-json-01": {layerMediaReason, "", []layerExtraMask{{"user@example.com", "<EMAIL_ADDRESS>"}}},
	"value-media-octet-01":   {"The media type must be exactly application/octet-stream.", "", []layerExtraMask{{"user@example.com", "<EMAIL_ADDRESS>"}}},
	"value-media-video-01":   {layerMediaReason, "", []layerExtraMask{{"4111 1111 1111 1111", "<CREDIT_CARD>"}}},
	"value-tool-args-01":     {layerPhoneReason, "", []layerExtraMask{{"123-45-6789", "<PHONE_NUMBER>"}}},
}

// layerExceptionsFor returns the exceptions of one phone matcher.
func layerExceptionsFor(phone PhoneMatcher) map[string]layerException {
	if phone != PhoneParity {
		return layerExceptions
	}
	out := make(map[string]layerException, len(layerExceptions))
	for id, e := range layerExceptions {
		if e.reason != layerPhoneReason {
			out[id] = e
		}
	}
	return out
}

// The reference file was written with sorted object keys. Recover Python's
// insertion order from the input, pinning the output names for renamed keys
// independently of the scrubber. Unchanged names need no annotation.
var layerRenamedKeys = map[string]map[string]string{
	"value-dict-names-collide-01": {"user1@example.com": "<EMAIL_ADDRESS>", "user2@example.com": "<EMAIL_ADDRESS>_2"},
	"value-dict-names-collide-02": {"user1@example.com": "<EMAIL_ADDRESS>_2"},
	"value-dict-names-collide-03": {"a@example.com": "<EMAIL_ADDRESS>_3"},
	"value-key-media-01": {
		"data:image/png;base64,x user@example.com": "data:image/png;base64,x <EMAIL_ADDRESS>",
		`{"e":"user@example.com"}`:                 `{"e":"<EMAIL_ADDRESS>"}`,
	},
	"attr-nested-names-01": {"user@example.com": "<EMAIL_ADDRESS>"},
}

func layerEqual(input, got, want pcommon.Value, renamed map[string]string) bool {
	if got.Type() != want.Type() {
		return false
	}
	switch want.Type() {
	case pcommon.ValueTypeMap:
		if input.Type() != pcommon.ValueTypeMap || input.Map().Len() != want.Map().Len() || got.Map().Len() != want.Map().Len() {
			return false
		}
		var names []string
		got.Map().Range(func(name string, _ pcommon.Value) bool {
			names = append(names, name)
			return true
		})
		equal, i := true, 0
		input.Map().Range(func(name string, child pcommon.Value) bool {
			w, ok := want.Map().Get(name)
			if !ok {
				if name, ok = renamed[name]; ok {
					w, ok = want.Map().Get(name)
				}
			}
			if !ok || names[i] != name {
				equal = false
				return false
			}
			g, _ := got.Map().Get(name)
			equal = layerEqual(child, g, w, renamed)
			i++
			return equal
		})
		return equal
	case pcommon.ValueTypeSlice:
		if input.Type() != pcommon.ValueTypeSlice || input.Slice().Len() != want.Slice().Len() || got.Slice().Len() != want.Slice().Len() {
			return false
		}
		for i := 0; i < want.Slice().Len(); i++ {
			if !layerEqual(input.Slice().At(i), got.Slice().At(i), want.Slice().At(i), renamed) {
				return false
			}
		}
		return true
	case pcommon.ValueTypeBytes:
		return bytes.Equal(got.Bytes().AsRaw(), want.Bytes().AsRaw())
	default:
		return got.AsRaw() == want.AsRaw() // comparable scalar of the same type
	}
}

func TestLayerEqualChecksNestedOrder(t *testing.T) {
	input := layerNative(t, json.RawMessage(`[{"z":1,"a":2},{}]`))
	ref := layerNative(t, json.RawMessage(`[{"a":2,"z":1},{}]`))
	if !layerEqual(input, input, ref, nil) {
		t.Fatal("reference file key sorting should not change the expected order")
	}
	if layerEqual(input, ref, ref, nil) {
		t.Fatal("reordered map inside a list compared equal")
	}
	swapped := layerNative(t, json.RawMessage(`[{}, {"z":1,"a":2}]`))
	if layerEqual(input, swapped, ref, nil) {
		t.Fatal("reordered list compared equal")
	}
}

func layerCheck(t *testing.T, exceptions map[string]layerException, id string, input, got, python pcommon.Value) {
	t.Helper()
	e, listed := exceptions[id]
	if layerEqual(input, got, python, layerRenamedKeys[id]) {
		if listed {
			t.Fatal("output now matches Python; remove the obsolete exception")
		}
		return
	}
	if !listed {
		t.Fatal("output differs from Python without an enumerated exception")
	}
	target := python
	if e.key != "" {
		if python.Type() != pcommon.ValueTypeMap {
			t.Fatal("expected an attribute map")
		}
		var ok bool
		if target, ok = python.Map().Get(e.key); !ok {
			t.Fatal("missing attribute for exception")
		}
	}
	if target.Type() != pcommon.ValueTypeStr || len(e.extra) == 0 || e.reason == "" {
		t.Fatal("invalid exception for this output")
	}
	text := target.Str()
	for _, m := range e.extra {
		if strings.Count(text, m.literal) != 1 {
			t.Fatal("additional replacement range is missing or ambiguous")
		}
		text = strings.Replace(text, m.literal, m.token, 1)
	}
	defer target.SetStr(target.Str()) // the two input forms share the Python result
	target.SetStr(text)
	if !layerEqual(input, got, python, layerRenamedKeys[id]) {
		t.Fatal("output does not preserve Python's redactions plus the enumerated additional ranges")
	}
}

// Decode fixture data independently of the scrubber. Native object inputs
// must keep member order (two names can both scrub to the same token), and
// integers must not go through float64.
func layerNative(t *testing.T, raw json.RawMessage) pcommon.Value {
	t.Helper()
	if !json.Valid(raw) {
		t.Fatal("missing or invalid fixture value")
	}
	d := json.NewDecoder(bytes.NewReader(raw))
	d.UseNumber()
	v := pcommon.NewValueEmpty()
	layerReadValue(t, d, v)
	return v
}

func layerReadValue(t *testing.T, d *json.Decoder, v pcommon.Value) {
	t.Helper()
	token, err := d.Token()
	if err != nil {
		t.Fatal("invalid fixture token")
	}
	switch x := token.(type) {
	case nil:
	case bool:
		v.SetBool(x)
	case string:
		v.SetStr(x)
	case json.Number:
		if n, err := x.Int64(); err == nil {
			v.SetInt(n)
		} else if f, err := x.Float64(); err == nil && strings.ContainsAny(string(x), ".eE") {
			v.SetDouble(f)
		} else {
			t.Fatal("number outside native fixture types")
		}
	case json.Delim:
		switch x {
		case '{':
			m := v.SetEmptyMap()
			for d.More() {
				k, err := d.Token()
				key, ok := k.(string)
				if err != nil || !ok {
					t.Fatal("invalid fixture object name")
				}
				layerReadValue(t, d, m.PutEmpty(key))
			}
		case '[':
			s := v.SetEmptySlice()
			for d.More() {
				layerReadValue(t, d, s.AppendEmpty())
			}
		default:
			t.Fatal("unexpected fixture delimiter")
		}
		if _, err := d.Token(); err != nil {
			t.Fatal("missing fixture delimiter")
		}
	default:
		t.Fatal("unexpected fixture type")
	}
}

func TestGoldenValueAndAttributeLayers(t *testing.T) {
	for _, phone := range goldenPhoneMatchers {
		t.Run(phone.String(), func(t *testing.T) { goldenLayers(t, phone) })
	}
}

func goldenLayers(t *testing.T, phone PhoneMatcher) {
	exceptions := layerExceptionsFor(phone)
	newCache := func() *Cache { return NewCacheWithPhoneMatcher(nil, phone) }
	type result struct {
		Scrubbed json.RawMessage `json:"scrubbed"`
	}
	var inputs struct {
		Values []struct {
			ID    string          `json:"id"`
			Value json.RawMessage `json:"value"`
		} `json:"values"`
		Attributes []struct {
			ID         string          `json:"id"`
			Attributes json.RawMessage `json:"attributes"`
		} `json:"attributes"`
	}
	var expected struct {
		Values     map[string]result `json:"values"`
		Attributes map[string]result `json:"attributes"`
	}
	load := func(path string, dst any) {
		t.Helper()
		data, err := os.ReadFile(path)
		if err != nil || json.Unmarshal(data, dst) != nil {
			t.Fatal("cannot load golden layer fixtures")
		}
	}
	load("testdata/golden/inputs.json", &inputs)
	load("testdata/golden/expected.json", &expected)
	if len(inputs.Values) == 0 || len(inputs.Values) != len(expected.Values) ||
		len(inputs.Attributes) == 0 || len(inputs.Attributes) != len(expected.Attributes) {
		t.Fatal("missing golden layer or mismatched fixture counts")
	}
	seen := make(map[string]bool)
	checkID := func(id string) {
		t.Helper()
		if id == "" || seen[id] {
			t.Fatal("missing or duplicate layer id")
		}
		seen[id] = true
	}
	for _, in := range inputs.Values {
		checkID(in.ID)
		t.Run(in.ID, func(t *testing.T) {
			input := layerNative(t, in.Value)
			want := layerNative(t, expected.Values[in.ID].Scrubbed)
			text := string(in.Value)
			if input.Type() == pcommon.ValueTypeStr {
				text = input.Str()
			} else {
				// Scrub a copy; the original supplies the reference member order.
				v := pcommon.NewValueEmpty()
				input.CopyTo(v)
				if err := ScrubValue(v, newCache()); err != nil {
					t.Fatal("native value scrub failed")
				}
				layerCheck(t, exceptions, in.ID, input, v, want)
			}
			str := pcommon.NewValueStr(text)
			if err := ScrubValue(str, newCache()); err != nil || str.Type() != pcommon.ValueTypeStr {
				t.Fatal("string value scrub failed")
			}
			if want.Type() != pcommon.ValueTypeStr {
				str = layerNative(t, json.RawMessage(str.Str()))
			}
			layerCheck(t, exceptions, in.ID, input, str, want)
		})
	}
	for _, in := range inputs.Attributes {
		checkID(in.ID)
		t.Run(in.ID, func(t *testing.T) {
			input := layerNative(t, in.Attributes)
			want := layerNative(t, expected.Attributes[in.ID].Scrubbed)
			if input.Type() != pcommon.ValueTypeMap || want.Type() != pcommon.ValueTypeMap {
				t.Fatal("fixture has no attribute map")
			}
			attrs := pcommon.NewValueMap()
			input.CopyTo(attrs)
			if err := ScrubContentAttributes(attrs.Map(), newCache()); err != nil {
				t.Fatal("attribute scrub failed")
			}
			layerCheck(t, exceptions, in.ID, input, attrs, want)
		})
	}
	for id := range exceptions {
		if !seen[id] {
			t.Errorf("exception has no fixture: %s", id)
		}
	}
}
