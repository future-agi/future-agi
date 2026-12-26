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

// Bedrock keeps an hour for the later models of Claude, and can refuse a time that it does
// not know, so no other is written.
func TestBedrockTTL(t *testing.T) {
	for model, hour := range map[string]string{"anthropic.claude-haiku-4-5-20251001-v1:0": "1h", "us.anthropic.claude-opus-5-6": "1h", "anthropic.claude-sonnet-4-20250514-v1:0": "",
		"us.anthropic.claude-3-7-sonnet-20250219-v1:0": "", "amazon.nova-pro-v1:0": ""} {
		content := `[{"type":"text","text":"a","cache_control":{"type":"ephemeral","ttl":"1h"}}]`
		req := &ChatCompletionRequest{Model: model, Messages: []Message{{Role: "user", Content: json.RawMessage(content)}, {Role: "user", Content: json.RawMessage(`"b"`), CacheMarks: []CacheMark{{End: true, TTL: "5m"}}}}}
		var parts [2][]struct {
			Control struct {
				Type string `json:"type"`
				TTL  string `json:"ttl"`
			} `json:"cache_control"`
		}
		for i, m := range MessagesFor(RouteBedrock, req) {
			if err := json.Unmarshal(m.Content, &parts[i]); err != nil {
				t.Fatal(err)
			}
		}
		if parts[0][0].Control.TTL != hour || parts[1][0].Control.TTL != "" || parts[1][0].Control.Type != "ephemeral" {
			t.Errorf("%s: %+v", model, parts)
		}
		if string(req.Messages[0].Content) != content {
			t.Errorf("%s: the request itself has changed", model)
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

// Marks are a setting: they do not make an answer slower, and a limit says nothing about
// them. A picture beside them is more than that.
func TestCacheMarksAreASetting(t *testing.T) {
	const claude = "anthropic.claude-haiku-4-5-20251001-v1:0"
	mark := []CacheMark{{End: true}}
	inContent := json.RawMessage(`[{"type":"text","text":"hi","cache_control":{"type":"ephemeral"}}]`)
	picture := json.RawMessage(`[{"type":"image_url","image_url":{"url":"data:image/png;base64,iVBORw0KGgo="}}]`)
	for name, tc := range map[string]struct {
		route    ChatRoute
		messages []Message
		want     Added
	}{
		"beside a message":                    {RouteBedrock, []Message{{Role: "user", Content: json.RawMessage(`"hi"`), CacheMarks: mark}}, AddsSetting},
		"in a content":                        {RouteBedrock, []Message{{Role: "user", Content: inContent}}, AddsSetting},
		"in a content, always sent to Claude": {RouteMessages, []Message{{Role: "user", Content: inContent}}, AddsNothing},
		"beside a message, to Claude":         {RouteMessages, []Message{{Role: "user", Content: json.RawMessage(`"hi"`), CacheMarks: mark}}, AddsSetting},
		"none":                                {RouteBedrock, []Message{{Role: "user", Content: json.RawMessage(`"hi"`)}}, AddsNothing},
		"with a picture in a result":          {RouteBedrock, []Message{{Role: "tool", ToolCallID: "c", Content: picture, CacheMarks: mark}}, AddsPart},
	} {
		if got := AddsParts(tc.route, &ChatCompletionRequest{Model: claude, TranslatedFrom: "anthropic", Messages: tc.messages}); got != tc.want {
			t.Errorf("%s: %d, want %d", name, got, tc.want)
		}
	}
}
