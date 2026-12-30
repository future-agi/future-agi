package clickhouse25exporter

import (
	"bytes"
	"context"
	"encoding/json"
	"reflect"
	"testing"

	"go.opentelemetry.io/collector/pdata/pcommon"
	"go.opentelemetry.io/collector/pdata/ptrace"
)

// objectKeys returns the keys of a JSON object in the order written, repeated
// ones included (decoding into a map would hide them).
func objectKeys(t *testing.T, object []byte) []string {
	t.Helper()
	dec := json.NewDecoder(bytes.NewReader(object))
	if tok, err := dec.Token(); err != nil || tok != json.Delim('{') {
		t.Fatalf("not a JSON object: %v %v", tok, err)
	}
	var keys []string
	for dec.More() {
		tok, err := dec.Token()
		if err != nil {
			t.Fatal(err)
		}
		key, ok := tok.(string)
		if !ok {
			t.Fatalf("object key %v is not a string", tok)
		}
		var value json.RawMessage
		if err := dec.Decode(&value); err != nil {
			t.Fatal(err)
		}
		keys = append(keys, key)
	}
	return keys
}

// The keys of resource_attrs are unique once written as JSON, whatever bytes
// the sender's keys hold: ClickHouse refuses an insert whose JSON column
// repeats a key.
func TestResourceKeysAreUniqueInJSON(t *testing.T) {
	type attr struct {
		key   string
		value string
	}
	for _, tc := range []struct {
		name  string
		attrs []attr
		want  map[string]any
	}{
		{"two invalid bytes", []attr{{"\xff", "first"}, {"\xfe", "second"}},
			map[string]any{"\uFFFD": "first"}},
		{"invalid suffixes", []attr{{"k\xff", "first"}, {"k\xfe", "second"}, {"k", "plain"}},
			map[string]any{"k\uFFFD": "first", "k": "plain"}},
		{"one replacement per byte", []attr{{"k\xff", "one"}, {"k\xff\xfe", "two"}, {"k\xed\xa0\x80", "three"}},
			map[string]any{"k\uFFFD": "one", "k\uFFFD\uFFFD": "two", "k\uFFFD\uFFFD\uFFFD": "three"}},
		{"cut multi-byte rune", []attr{{"caf\xc3", "cut"}, {"caf\xc3\xa9", "whole"}},
			map[string]any{"caf\uFFFD": "cut", "café": "whole"}},
		{"valid key sent first", []attr{{"\uFFFD", "valid"}, {"\xff", "invalid"}},
			map[string]any{"\uFFFD": "valid"}},
		{"valid key sent last", []attr{{"\xff", "invalid"}, {"\uFFFD", "valid"}},
			map[string]any{"\uFFFD": "valid"}},
		{"valid keys", []attr{{"service.name", "a"}, {"ключ", "b"}, {"日本", "c"}, {"😀", "d"}, {"a\uFFFDb", "e"}, {"", "f"}},
			map[string]any{"service.name": "a", "ключ": "b", "日本": "c", "😀": "d", "a\uFFFDb": "e", "": "f"}},
	} {
		t.Run(tc.name, func(t *testing.T) {
			sent := ptrace.NewTraces()
			rs := sent.ResourceSpans().AppendEmpty()
			for _, a := range tc.attrs {
				rs.Resource().Attributes().PutStr(a.key, a.value)
			}
			sp := rs.ScopeSpans().AppendEmpty().Spans().AppendEmpty()
			sp.SetTraceID(pcommon.TraceID{1})
			sp.SetSpanID(pcommon.SpanID{2})
			// Through protobuf, as a request arrives: it carries the bytes as sent.
			body, err := (&ptrace.ProtoMarshaler{}).MarshalTraces(sent)
			if err != nil {
				t.Fatal(err)
			}
			received, err := (&ptrace.ProtoUnmarshaler{}).UnmarshalTraces(body)
			if err != nil {
				t.Fatal(err)
			}
			rows, _, err := ConvertWithIdentities(context.Background(), received, nil)
			if err != nil || len(rows) != 1 {
				t.Fatalf("convert: %d rows, %v", len(rows), err)
			}
			if got := rows[0]["resource_attrs"]; !reflect.DeepEqual(got, tc.want) {
				t.Errorf("resource_attrs = %#v, want %#v", got, tc.want)
			}
			written, err := json.Marshal(rows[0]["resource_attrs"])
			if err != nil {
				t.Fatal(err)
			}
			seen := map[string]bool{}
			for _, key := range objectKeys(t, written) {
				if seen[key] {
					t.Errorf("key %q is repeated in %s", key, written)
				}
				seen[key] = true
			}
			if len(seen) != len(tc.want) {
				t.Errorf("%d keys written in %s, want %d", len(seen), written, len(tc.want))
			}
		})
	}
}

// A map is stored as one text value, so the keys inside it are never keys of
// the column.
func TestResourceMapWithInvalidKeysIsText(t *testing.T) {
	attrs := pcommon.NewMap()
	nested := attrs.PutEmptyMap("nested\xff")
	nested.PutStr("\xff", "a")
	nested.PutStr("\xfe", "b")

	got := flattenAttrs(attrs)
	if _, ok := got["nested\uFFFD"].(string); !ok || len(got) != 1 {
		t.Fatalf("flattenAttrs = %#v, want one text value", got)
	}
	written, err := json.Marshal(got)
	if err != nil {
		t.Fatal(err)
	}
	if keys := objectKeys(t, written); !reflect.DeepEqual(keys, []string{"nested\uFFFD"}) {
		t.Errorf("keys %v in %s", keys, written)
	}
}

// jsonKey writes a key as encoding/json does.
func TestJSONKeyMatchesEncodingJSON(t *testing.T) {
	for _, key := range []string{
		"", "plain", "ключ", "日本😀", "\uFFFD", "\xff", "\xff\xfe", "a\xffb\xfe", "\xc3", "\xe6\x97", "\xf0\x9f\x98",
		"\xed\xa0\x80", "\xc0\xaf", "\xef\xbf\xbd\xff",
	} {
		written, err := json.Marshal(key)
		if err != nil {
			t.Fatal(err)
		}
		var want string
		if err := json.Unmarshal(written, &want); err != nil {
			t.Fatal(err)
		}
		if got := jsonKey(key); got != want {
			t.Errorf("jsonKey(%q) = %q, encoding/json writes %q", key, got, want)
		}
	}
}
