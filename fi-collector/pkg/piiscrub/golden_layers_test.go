package piiscrub

import (
	"bytes"
	"encoding/json"
	"os"
	"reflect"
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

func layerCheck(t *testing.T, id string, got, python any) {
	t.Helper()
	e, listed := layerExceptions[id]
	if reflect.DeepEqual(got, python) {
		if listed {
			t.Fatal("output now matches Python; remove the obsolete exception")
		}
		return
	}
	if !listed {
		t.Fatal("output differs from Python without an enumerated exception")
	}
	if e.key != "" {
		g, okG := got.(map[string]any)
		p, okP := python.(map[string]any)
		if !okG || !okP || len(g) != len(p) {
			t.Fatal("attribute map shape changed")
		}
		for key, want := range p {
			v, ok := g[key]
			if !ok || (key != e.key && !reflect.DeepEqual(v, want)) {
				t.Fatal("attribute changed outside the permitted range")
			}
		}
		got, python = g[e.key], p[e.key]
	}
	text, ok := python.(string)
	if !ok || len(e.extra) == 0 || e.reason == "" {
		t.Fatal("invalid exception for this output")
	}
	for _, m := range e.extra {
		if strings.Count(text, m.literal) != 1 {
			t.Fatal("additional replacement range is missing or ambiguous")
		}
		text = strings.Replace(text, m.literal, m.token, 1)
	}
	if actual, ok := got.(string); !ok || actual != text {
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
			v := layerNative(t, in.Value)
			want := layerNative(t, expected.Values[in.ID].Scrubbed)
			text := string(in.Value)
			if v.Type() == pcommon.ValueTypeStr {
				text = v.Str()
			} else {
				// Exercise the original native pdata shape as well as its
				// serialized representation. Object order is not pinned in
				// Python dict results; string bytes and member types are.
				if err := ScrubValue(v, NewCache()); err != nil {
					t.Fatal("native value scrub failed")
				}
				layerCheck(t, in.ID, v.AsRaw(), want.AsRaw())
			}
			str := pcommon.NewValueStr(text)
			if err := ScrubValue(str, NewCache()); err != nil || str.Type() != pcommon.ValueTypeStr {
				t.Fatal("string value scrub failed")
			}
			if want.Type() == pcommon.ValueTypeStr {
				layerCheck(t, in.ID, str.Str(), want.Str())
			} else {
				layerCheck(t, in.ID, layerNative(t, json.RawMessage(str.Str())).AsRaw(), want.AsRaw())
			}
		})
	}
	for _, in := range inputs.Attributes {
		checkID(in.ID)
		t.Run(in.ID, func(t *testing.T) {
			attrs := layerNative(t, in.Attributes)
			want := layerNative(t, expected.Attributes[in.ID].Scrubbed)
			if attrs.Type() != pcommon.ValueTypeMap || want.Type() != pcommon.ValueTypeMap {
				t.Fatal("fixture has no attribute map")
			}
			if err := ScrubContentAttributes(attrs.Map(), NewCache()); err != nil {
				t.Fatal("attribute scrub failed")
			}
			layerCheck(t, in.ID, attrs.AsRaw(), want.AsRaw())
		})
	}
	for id := range layerExceptions {
		if !seen[id] {
			t.Errorf("exception has no fixture: %s", id)
		}
	}
}
