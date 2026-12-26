package models

import (
	"encoding/json"
	"testing"
)

// A mark stands at the end of the text that it was put on. When a check has changed
// that text, only a mark at its very end still has a place.
func TestMarksGoIntoTheContent(t *testing.T) {
	for _, tc := range []struct {
		name, content string
		marks         []CacheMark
		want          string
	}{
		{"none", `"ab"`, nil, `"ab"`},
		{"at the end", `"ab"`, []CacheMark{{After: 2, Of: 2}}, `[{"type":"text","text":"ab","cache_control":{"type":"ephemeral"}}]`},
		{"within", `"ab"`, []CacheMark{{After: 1, Of: 2, TTL: "1h"}, {After: 2, Of: 2}}, `[{"type":"text","text":"a","cache_control":{"type":"ephemeral","ttl":"1h"}},{"type":"text","text":"b","cache_control":{"type":"ephemeral"}}]`},
		{"within a text that was changed", `"a***"`, []CacheMark{{After: 1, Of: 2}}, `"a***"`},
		{"at the end of a text that was changed", `"a***"`, []CacheMark{{After: 1, Of: 2}, {After: 2, Of: 2}}, `[{"type":"text","text":"a***","cache_control":{"type":"ephemeral"}}]`},
		{"an empty text", `""`, []CacheMark{{End: true}}, `""`},
		{"the last part", `[{"type":"text","text":"a"},{"type":"text","text":"b"}]`, []CacheMark{{End: true}}, `[{"type":"text","text":"a"},{"cache_control":{"type":"ephemeral"},"text":"b","type":"text"}]`},
		{"a part that is gone", `[{"type":"text","text":"a"}]`, []CacheMark{{Part: 3}}, `[{"type":"text","text":"a"}]`},
	} {
		if got := withCacheMarks([]Message{{Role: "user", Content: json.RawMessage(tc.content), CacheMarks: tc.marks}})[0]; string(got.Content) != tc.want {
			t.Errorf("%s: %s, want %s", tc.name, got.Content, tc.want)
		}
	}
}

// A copy of a request can keep the marks, which the JSON of a chat request does not have.
func TestACloneTakesTheCacheMarks(t *testing.T) {
	req := &ChatCompletionRequest{Model: "m", Tools: []Tool{{Type: "function", CacheMark: &CacheMark{TTL: "1h"}}},
		Messages: []Message{{Role: "user", Content: json.RawMessage(`"a"`), CacheMarks: []CacheMark{{End: true}}}, {Role: "tool", ToolCallID: "t", Content: json.RawMessage(`"b"`), CacheMarks: []CacheMark{{End: true}}}}}
	clone, err := req.Clone()
	if err != nil {
		t.Fatal(err)
	}
	clone.TakeCacheMarks(req)
	if !clone.AsksHourWrite() || clone.Messages[0].CacheMarks == nil || clone.Messages[1].BlockMark(0) == nil {
		t.Errorf("the marks are gone: %+v", clone)
	}
	clone.Messages[0].CacheMarks[0].TTL = "1h"
	if req.Messages[0].CacheMarks[0].TTL != "" {
		t.Error("the copy shares its marks with the original")
	}
}
