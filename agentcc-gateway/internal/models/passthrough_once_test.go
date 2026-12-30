package models

import (
	"encoding/json"
	"math/rand/v2"
	"reflect"
	"slices"
	"strings"
	"testing"
)

// captureExtraByMap is captureExtra as it was when it always decoded into a map.
func captureExtraByMap(data []byte, t reflect.Type, keepEmpty ...string) (map[string]json.RawMessage, error) {
	var raw map[string]json.RawMessage
	if err := json.Unmarshal(data, &raw); err != nil {
		return nil, err
	}
	known := knownJSONFields(t)
	var extra map[string]json.RawMessage
	for k, v := range raw {
		if known[k] && !(slices.Contains(keepEmpty, k) && (string(v) == "0" || string(v) == "-0" || string(v) == "null")) {
			continue
		}
		if extra == nil {
			extra = make(map[string]json.RawMessage)
		}
		extra[k] = v
	}
	return extra, nil
}

var extraShapes = []struct {
	of        reflect.Type
	keepEmpty []string
}{
	{reflect.TypeFor[StreamChunk](), nil},
	{reflect.TypeFor[ChatCompletionResponse](), nil},
	{reflect.TypeFor[Usage](), []string{"cache_creation_input_tokens", "cache_creation"}},
	{reflect.TypeFor[CacheCreation](), []string{"ephemeral_5m_input_tokens", "ephemeral_1h_input_tokens"}},
}

func sameExtra(t *testing.T, data []byte) {
	t.Helper()
	for _, s := range extraShapes {
		want, err := captureExtraByMap(data, s.of, s.keepEmpty...)
		if err != nil {
			return // neither an object nor null: no caller gets here with it
		}
		if got := captureExtra(data, s.of, s.keepEmpty...); !reflect.DeepEqual(got, want) {
			t.Fatalf("%s of %s: got %s, want %s", s.of, data, got, want)
		}
	}
}

var (
	extraNames = []string{
		`id`, `object`, `created`, `model`, `choices`, `usage`, `provider`, `system_fingerprint`,
		`Model`, `ID`, `mode\u006c`, `\u0069d`, `mod\"el`, `model\\`, `mo del`, `modèl`, "mod\xffel", ``, `Extra`, `-`,
		`citations`, `error`, `Error`, `service_tier`, `prompt_tokens`, `cost`,
		`cache_creation_input_tokens`, `cache_creation`, `ephemeral_5m_input_tokens`, `ephemeral_1h_input_tokens`,
	}
	extraValues = []string{
		`0`, `-0`, `0.0`, `7`, `-1.5e+3`, `null`, `true`, `""`, `"a"`, `"}"`, `"\"},{"`, `"\\"`, `"\\\""`, `[]`, `{}`,
		`[1,{"model":"]"},[]]`, `{"a":{"b":["}"]},"id":"x"}`, `{"unknown":1}`,
	}
	extraSpaces = []string{``, ``, ` `, "\n\t", " \r\n"}
)

func randomObject(r *rand.Rand) []byte {
	pick := func(of []string) string { return of[r.IntN(len(of))] }
	var b strings.Builder
	b.WriteString(pick(extraSpaces) + "{" + pick(extraSpaces))
	for i := range r.IntN(5) {
		if i > 0 {
			b.WriteString("," + pick(extraSpaces))
		}
		b.WriteString(`"` + pick(extraNames) + `"` + pick(extraSpaces) + ":" + pick(extraSpaces) + pick(extraValues) + pick(extraSpaces))
	}
	b.WriteString("}" + pick(extraSpaces))
	return []byte(b.String())
}

func TestTheExtraFieldsAreThoseOfAMap(t *testing.T) {
	for _, data := range []string{`null`, ` null `, `{}`, ` { } `} {
		sameExtra(t, []byte(data))
	}
	for _, name := range extraNames {
		for _, value := range extraValues {
			sameExtra(t, []byte(`{"`+name+`":`+value+`}`))
			sameExtra(t, []byte(`{"id":"a","`+name+`":`+value+`,"model":"b"}`))
			for _, second := range extraValues {
				sameExtra(t, []byte(`{"`+name+`":`+value+`,"`+name+`":`+second+`}`))
			}
		}
	}
	r := rand.New(rand.NewPCG(1, 2))
	for range 20_000 {
		data := randomObject(r)
		if !json.Valid(data) {
			t.Fatalf("not valid, so it tests nothing: %s", data)
		}
		sameExtra(t, data)
	}
}

func FuzzTheExtraFieldsAreThoseOfAMap(f *testing.F) {
	r := rand.New(rand.NewPCG(3, 4))
	for range 50 {
		f.Add(randomObject(r))
	}
	f.Fuzz(func(t *testing.T, data []byte) { sameExtra(t, data) })
}

// What a chunk keeps does not change with the bytes it was read from.
func TestTheExtraFieldsAreCopies(t *testing.T) {
	data := []byte(`{"id":"a","citations":["https://a.example"]}`)
	var c StreamChunk
	if err := c.UnmarshalJSON(data); err != nil {
		t.Fatal(err)
	}
	for i := range data {
		data[i] = 'x'
	}
	if got := string(c.Extra["citations"]); got != `["https://a.example"]` {
		t.Errorf("citations = %s", got)
	}
}

// The extra fields of a chunk cost no second decoding of it, whether it has some or not.
func TestAChunkIsDecodedOnce(t *testing.T) {
	type plain StreamChunk
	for _, tc := range []struct {
		fields string
		extra  float64 // the map, and the name and the value of each field
	}{
		{``, 0},
		{`"service_tier":"default","obfuscation":"abc",`, 6},
	} {
		data := []byte(`{"id":"chatcmpl-1",` + tc.fields + `"object":"chat.completion.chunk","created":1,"model":"m","system_fingerprint":"fp","choices":[{"index":0,"delta":{"content":" word"},"finish_reason":null}]}`)
		want := testing.AllocsPerRun(200, func() {
			var c plain
			if err := json.Unmarshal(data, &c); err != nil {
				t.Fatal(err)
			}
		})
		got := testing.AllocsPerRun(200, func() {
			var c StreamChunk
			if err := c.UnmarshalJSON(data); err != nil {
				t.Fatal(err)
			}
		})
		if got > want+tc.extra+1 { // the chunk itself may be one more
			t.Errorf("%s: %v allocations, want those of one decoding, %v, and %v", data, got, want, tc.extra)
		}
	}
}
