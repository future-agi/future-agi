package adapter

import (
	"bytes"
	"encoding/json"
	"fmt"
	"os"
	"reflect"
	"strings"
	"testing"

	"go.opentelemetry.io/collector/pdata/pcommon"
)

// The same cases run in futureagi/tracer/tests/test_metadata_scalar_derivation.py.
type metadataCase struct {
	Name       string                     `json:"name"`
	Attributes map[string]json.RawMessage `json:"attributes"`
	Number     map[string]float64         `json:"number"`
	Bool       map[string]uint8           `json:"bool"`
}

func loadMetadataCases(t *testing.T) []metadataCase {
	t.Helper()
	raw, err := os.ReadFile("testdata/metadata_derivation.json")
	if err != nil {
		t.Fatal(err)
	}
	var doc struct {
		Cases []metadataCase `json:"cases"`
	}
	if err := json.Unmarshal(raw, &doc); err != nil {
		t.Fatal(err)
	}
	if len(doc.Cases) == 0 {
		t.Fatal("no metadata derivation cases")
	}
	return doc.Cases
}

// otelAttributes builds span attributes as a sender would: integer literals
// as ints, other numbers as doubles.
func otelAttributes(t *testing.T, attributes map[string]json.RawMessage, skip string) pcommon.Map {
	t.Helper()
	m := pcommon.NewMap()
	for key, raw := range attributes {
		if key == skip {
			continue
		}
		dec := json.NewDecoder(bytes.NewReader(raw))
		dec.UseNumber()
		var value any
		if err := dec.Decode(&value); err != nil {
			t.Fatal(err)
		}
		switch v := value.(type) {
		case string:
			m.PutStr(key, v)
		case bool:
			m.PutBool(key, v)
		case json.Number:
			if !strings.ContainsAny(v.String(), ".eE") {
				n, err := v.Int64()
				if err != nil {
					t.Fatal(err)
				}
				m.PutInt(key, n)
			} else {
				f, err := v.Float64()
				if err != nil {
					t.Fatal(err)
				}
				m.PutDouble(key, f)
			}
		default:
			t.Fatalf("unsupported fixture value for %s", key)
		}
	}
	return m
}

func splitMaps(attrs pcommon.Map) (map[string]string, map[string]float64, map[string]uint8, map[string]any) {
	s, n, b, o := map[string]string{}, map[string]float64{}, map[string]uint8{}, map[string]any{}
	Split(attrs, s, n, b, o)
	return s, n, b, o
}

func TestMetadataDerivationSharedCases(t *testing.T) {
	for _, tc := range loadMetadataCases(t) {
		t.Run(tc.Name, func(t *testing.T) {
			s, n, b, o := splitMaps(otelAttributes(t, tc.Attributes, ""))
			bs, bn, bb, bo := splitMaps(otelAttributes(t, tc.Attributes, metadataAttribute))

			// Derivation only adds keys: every explicit attribute is untouched.
			for k, v := range bn {
				if got, ok := n[k]; !ok || got != v {
					t.Fatalf("explicit number %s changed: %v -> %v (present %v)", k, v, got, ok)
				}
			}
			for k, v := range bb {
				if got, ok := b[k]; !ok || got != v {
					t.Fatalf("explicit bool %s changed: %v -> %v (present %v)", k, v, got, ok)
				}
			}
			for k, v := range bs {
				if got, ok := s[k]; !ok || got != v {
					t.Fatalf("explicit string %s changed: %q -> %q (present %v)", k, v, got, ok)
				}
			}
			for k, v := range bo {
				if got, ok := o[k]; !ok || !reflect.DeepEqual(got, v) {
					t.Fatalf("explicit overflow %s changed: %v -> %v (present %v)", k, v, got, ok)
				}
			}

			gotNumber := map[string]float64{}
			for k, v := range n {
				if _, explicit := bn[k]; !explicit && k != metadataAttribute {
					gotNumber[k] = v
				}
			}
			gotBool := map[string]uint8{}
			for k, v := range b {
				if _, explicit := bb[k]; !explicit {
					gotBool[k] = v
				}
			}
			assertSameNumbers(t, gotNumber, tc.Number)
			assertSameBools(t, gotBool, tc.Bool)
			if len(s) != len(bs)+boolToInt(hasString(tc.Attributes)) {
				t.Fatalf("string map changed beyond the metadata attribute: %v", s)
			}
		})
	}
}

func hasString(attributes map[string]json.RawMessage) bool {
	raw, ok := attributes[metadataAttribute]
	return ok && len(raw) > 0 && raw[0] == '"'
}

func boolToInt(v bool) int {
	if v {
		return 1
	}
	return 0
}

func assertSameNumbers(t *testing.T, got, want map[string]float64) {
	t.Helper()
	if len(got) != len(want) {
		t.Fatalf("derived numbers = %v, want %v", got, want)
	}
	for k, v := range want {
		if g, ok := got[k]; !ok || g != v {
			t.Fatalf("derived numbers = %v, want %v", got, want)
		}
	}
}

func assertSameBools(t *testing.T, got, want map[string]uint8) {
	t.Helper()
	if len(got) != len(want) {
		t.Fatalf("derived bools = %v, want %v", got, want)
	}
	for k, v := range want {
		if g, ok := got[k]; !ok || g != v {
			t.Fatalf("derived bools = %v, want %v", got, want)
		}
	}
}

func TestMetadataDerivationKeepsTheJSONString(t *testing.T) {
	m := pcommon.NewMap()
	m.PutStr("metadata", `{"retry_count": 3}`)
	s, n, _, _ := splitMaps(m)
	if s["metadata"] != `{"retry_count": 3}` {
		t.Fatalf("metadata string changed: %q", s["metadata"])
	}
	if n["metadata.retry_count"] != 3 {
		t.Fatalf("metadata.retry_count = %v", n["metadata.retry_count"])
	}
}

func TestMetadataDerivationSizeCap(t *testing.T) {
	m := pcommon.NewMap()
	pad := strings.Repeat(" ", maxMetadataJSONBytes)
	m.PutStr("metadata", `{"a": 1}`+pad)
	_, n, _, _ := splitMaps(m)
	if _, ok := n["metadata.a"]; ok {
		t.Fatal("oversized metadata must derive nothing")
	}
}

// The cap counts UTF-8 bytes, not characters (Python measures the same way).
func TestMetadataDerivationSizeCapCountsBytes(t *testing.T) {
	text := strings.Repeat("é", maxMetadataJSONBytes/2) // 2 bytes per character
	m := pcommon.NewMap()
	m.PutStr("metadata", `{"a": 1, "s": "`+text+`"}`)
	_, n, _, _ := splitMaps(m)
	if _, ok := n["metadata.a"]; ok {
		t.Fatal("metadata over the byte cap must derive nothing")
	}
	short := strings.Repeat("é", maxMetadataJSONBytes/4)
	m = pcommon.NewMap()
	m.PutStr("metadata", `{"a": 1, "s": "`+short+`"}`)
	_, n, _, _ = splitMaps(m)
	if n["metadata.a"] != 1 {
		t.Fatal("metadata under the byte cap must derive")
	}
}

// metadataBenchAttributes builds a span's attributes for BenchmarkSplitMetadata:
// a few ordinary attributes, plus (when withMetadata) a metadata JSON string
// holding maxDerivedMetadataKeys numeric keys k01..k32.
func metadataBenchAttributes(withMetadata bool) pcommon.Map {
	m := pcommon.NewMap()
	m.PutStr("llm.model_name", "gpt-4o-mini")
	m.PutStr("fi.span.kind", "LLM")
	m.PutInt("llm.token_count.total", 1200)
	m.PutDouble("llm.invocation_parameters.temperature", 0.2)
	m.PutBool("llm.stream", true)
	if withMetadata {
		var sb strings.Builder
		sb.WriteByte('{')
		for i := 1; i <= maxDerivedMetadataKeys; i++ {
			if i > 1 {
				sb.WriteString(", ")
			}
			fmt.Fprintf(&sb, `"k%02d": %d`, i, i)
		}
		sb.WriteByte('}')
		m.PutStr(metadataAttribute, sb.String())
	}
	return m
}

func countDerivedMetadata(n map[string]float64) int {
	count := 0
	for k := range n {
		if strings.HasPrefix(k, metadataDerivedPrefix) {
			count++
		}
	}
	return count
}

// Benchmarks do not run under plain `go test`; this pins the benchmark
// fixture so a malformed one cannot silently benchmark the reject path.
func TestMetadataBenchFixture(t *testing.T) {
	_, n, _, _ := splitMaps(metadataBenchAttributes(true))
	if got := countDerivedMetadata(n); got != maxDerivedMetadataKeys {
		t.Fatalf("derived %d metadata numbers, want %d: %v", got, maxDerivedMetadataKeys, n)
	}
	if n["metadata.k01"] != 1 || n["metadata.k32"] != 32 {
		t.Fatalf("unexpected derived values: %v", n)
	}
	_, n, _, _ = splitMaps(metadataBenchAttributes(false))
	if got := countDerivedMetadata(n); got != 0 {
		t.Fatalf("derived %d metadata numbers without metadata, want 0: %v", got, n)
	}
}

func BenchmarkSplitMetadata(b *testing.B) {
	for _, tc := range []struct {
		name         string
		withMetadata bool
		want         int
	}{
		{"32-numeric-keys", true, maxDerivedMetadataKeys},
		{"no-metadata", false, 0},
	} {
		b.Run(tc.name, func(b *testing.B) {
			attrs := metadataBenchAttributes(tc.withMetadata)
			strs := map[string]string{}
			nums := map[string]float64{}
			bools := map[string]uint8{}
			overflow := map[string]any{}
			b.ReportAllocs()
			b.ResetTimer()
			for i := 0; i < b.N; i++ {
				// Clear every iteration: otherwise the derived keys from the
				// previous iteration are already present and derivation takes
				// the "explicit attribute wins" skip path instead of writing.
				clear(strs)
				clear(nums)
				clear(bools)
				clear(overflow)
				Split(attrs, strs, nums, bools, overflow)
			}
			b.StopTimer()
			if got := countDerivedMetadata(nums); got != tc.want {
				b.Fatalf("derived %d metadata numbers, want %d", got, tc.want)
			}
		})
	}
}
