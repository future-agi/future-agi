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

// The models in Amazon's table get the marks, an hour goes to Claude only, and no other time
// is written, for Bedrock can refuse one that it does not know. Any other model gets none.
func TestBedrockTTL(t *testing.T) {
	const none, usual = "none", ""
	for model, want := range map[string]string{
		"anthropic.claude-haiku-4-5-20251001-v1:0": "1h", "us.anthropic.claude-opus-5-6": "1h", "global.anthropic.claude-opus-4-5-20251101-v1:0": "1h",
		"us.anthropic.claude-sonnet-4-6": "1h", "anthropic.claude-fable-5": "1h", "anthropic.claude-mythos-5-2": "1h", "anthropic.claude-opus-6-1": "1h",
		"amazon.nova-pro-v1:0": usual, "us.amazon.nova-lite-v1:0": usual, "amazon.nova-micro-v1:0": usual, "global.amazon.nova-2-lite-v1:0": usual,
		"us.amazon.nova-premier-v1:0": none, "us.amazon.nova-2-pro-preview-20251202-v1:0": none, "amazon.nova-canvas-v1:0": none,
		"anthropic.claude-sonnet-4-5-20250929-v1:0": none, "anthropic.claude-sonnet-4-20250514-v1:0": none, "us.anthropic.claude-opus-4-1-20250805-v1:0": none,
		"us.anthropic.claude-3-7-sonnet-20250219-v1:0": none, "anthropic.claude-3-haiku-20240307-v1:0": none, "us.meta.llama4-maverick-17b-instruct-v1:0": none,
	} {
		content := `[{"type":"text","text":"a","cache_control":{"type":"ephemeral","ttl":"1h"}}]`
		req := &ChatCompletionRequest{Model: model, Messages: []Message{{Role: "user", Content: json.RawMessage(content)}, {Role: "user", Content: json.RawMessage(`"b"`), CacheMarks: []CacheMark{{End: true, TTL: "5m"}}}}}
		sent := MessagesFor(RouteBedrock, req)
		if want == none {
			if string(sent[0].Content) != `[{"text":"a","type":"text"}]` || string(sent[1].Content) != `"b"` || AddsParts(RouteBedrock, req) != AddsNothing || !leavesCacheMarks(RouteBedrock, req) {
				t.Errorf("%s has no cache and is sent %s and %s", model, sent[0].Content, sent[1].Content)
			}
			continue
		}
		var parts [2][]struct {
			Control struct {
				Type string `json:"type"`
				TTL  string `json:"ttl"`
			} `json:"cache_control"`
		}
		for i, m := range sent {
			if err := json.Unmarshal(m.Content, &parts[i]); err != nil {
				t.Fatalf("%s: %v: %s", model, err, m.Content)
			}
		}
		if parts[0][0].Control.TTL != want || parts[1][0].Control.TTL != "" || parts[1][0].Control.Type != "ephemeral" {
			t.Errorf("%s: %+v", model, parts)
		}
		if string(req.Messages[0].Content) != content {
			t.Errorf("%s: the request itself has changed", model)
		}
	}
}

// What is remembered of a refusal holds for marks on the same blocks, wherever they stand
// in the conversation by then, and not for more of them or another time.
func TestTheSameMarksAreTheSameSetting(t *testing.T) {
	text := func(marks ...Message) string {
		return (&ChatCompletionRequest{Model: "claude-opus-5-6", Messages: marks}).SettingText(AddsMarks)
	}
	plain := Message{Role: "user", Content: json.RawMessage(`"a"`)}
	marked, hour, own := plain, plain, plain
	marked.CacheMarks, hour.CacheMarks = []CacheMark{{End: true}}, []CacheMark{{End: true, TTL: "1h"}}
	own.Content = json.RawMessage(`[{"type":"text","text":"a","cache_control":{"type":"ephemeral"}}]`)
	if text(marked, plain, marked) != text(plain, marked, plain, plain, marked) {
		t.Error("the marks have moved on, and are others")
	}
	for name, other := range map[string]string{"one more": text(marked, marked, marked), "an hour": text(marked, hour), "none": text(plain, plain), "a client's own": text(marked, own)} {
		if other == text(marked, marked) {
			t.Errorf("%s is the same", name)
		}
	}
}

// A setting that some route is sent has its own place among those that can be left out.
func TestEverySettingThatIsSentCanBeLeftOut(t *testing.T) {
	for route, settings := range someSent {
		for name := range settings {
			if name != "json_schema" && settingOf[name]&AddsSettings == 0 {
				t.Errorf("%s on %s has no earlier form", name, route)
			}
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
	picture := json.RawMessage(`[{"type":"image_url","image_url":{"url":"` + pngOf(t, 8, 8) + `"}}]`)
	for name, tc := range map[string]struct {
		route    ChatRoute
		messages []Message
		want     Added
	}{
		"beside a message":                    {RouteBedrock, []Message{{Role: "user", Content: json.RawMessage(`"hi"`), CacheMarks: mark}}, AddsMarks},
		"in a content":                        {RouteBedrock, []Message{{Role: "user", Content: inContent}}, AddsMarks},
		"in a content, always sent to Claude": {RouteMessages, []Message{{Role: "user", Content: inContent}}, AddsNothing},
		"beside a message, to Claude":         {RouteMessages, []Message{{Role: "user", Content: json.RawMessage(`"hi"`), CacheMarks: mark}}, AddsMarks},
		"none":                                {RouteBedrock, []Message{{Role: "user", Content: json.RawMessage(`"hi"`)}}, AddsNothing},
		"with a picture in a result":          {RouteBedrock, []Message{{Role: "tool", ToolCallID: "c", Content: picture, CacheMarks: mark}}, AddsPart | AddsMarks},
	} {
		if got := AddsParts(tc.route, &ChatCompletionRequest{Model: claude, TranslatedFrom: "google", Messages: tc.messages}); got != tc.want {
			t.Errorf("%s: %d, want %d", name, got, tc.want)
		}
	}
}
