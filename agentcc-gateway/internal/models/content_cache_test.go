package models

import (
	"encoding/json"
	"reflect"
	"runtime"
	"strings"
	"testing"
	"weak"
)

func TestParsedContentCachedAcrossValueCopies(t *testing.T) {
	imgData := "data:image/png;base64," + strings.Repeat("AAAA", 1024)
	body := `{"model":"gpt-4o","messages":[{"role":"user","content":[{"type":"text","text":"describe this"},{"type":"image_url","image_url":{"url":"` + imgData + `"}}]}]}`

	var req ChatCompletionRequest
	if err := json.Unmarshal([]byte(body), &req); err != nil {
		t.Fatalf("unmarshal error: %v", err)
	}
	if req.HasUnknownMessageFields {
		t.Fatal("HasUnknownMessageFields = true, want false for canonical chat message")
	}
	if len(req.Messages) != 1 {
		t.Fatalf("len(Messages) = %d, want 1", len(req.Messages))
	}

	// Value copies share the same parsed content pointer without re-parsing.
	copy1 := req.Messages[0]
	copy2 := req.Messages[0]
	p1 := copy1.ParsedContent()
	p2 := copy2.ParsedContent()
	if p1 != p2 {
		t.Fatal("expected identical cached *ParsedMessageContent pointer across value copies")
	}
	if p1.Kind != ContentKindParts {
		t.Fatalf("Kind = %v, want ContentKindParts", p1.Kind)
	}
	if !p1.HasImage {
		t.Fatal("HasImage = false, want true")
	}
	if p1.StrictText {
		t.Fatal("StrictText = true, want false for image_url content")
	}
	if len(p1.Parts) != 2 || p1.Parts[0].Type != "text" || p1.Parts[0].Text != "describe this" || p1.Parts[1].Type != "image_url" {
		t.Fatalf("unexpected Parts summary: %+v", p1.Parts)
	}

	// Replacing Content with a new slice invalidates the cache.
	copy1.Content = json.RawMessage(`"plain text now"`)
	p3 := copy1.ParsedContent()
	if p3 == p1 {
		t.Fatal("expected new *ParsedMessageContent after Content replacement")
	}
	if p3.Kind != ContentKindString || p3.Text != "plain text now" || !p3.StrictText || p3.HasImage {
		t.Fatalf("unexpected replaced ParsedContent: %+v", p3)
	}

	// Unmarshaled messages must remain reflect.DeepEqual to literal Message values
	// with the same fields (no hidden cache pointer field on Message).
	var roundTripped ChatCompletionRequest
	if err := json.Unmarshal([]byte(`{"messages":[{"role":"user","content":"passed through"}]}`), &roundTripped); err != nil {
		t.Fatalf("unmarshal error: %v", err)
	}
	wantLiteral := &ChatCompletionRequest{
		Messages: []Message{{Role: "user", Content: json.RawMessage(`"passed through"`)}},
	}
	if !reflect.DeepEqual(&roundTripped, wantLiteral) {
		t.Fatalf("round-tripped request = %+v, want reflect.DeepEqual to %+v", &roundTripped, wantLiteral)
	}
}

// A cached summary of text would hold the prompt twice for the whole request.
func TestParsedContentKeepsNoCopyOfText(t *testing.T) {
	for _, content := range []string{`"a long prompt"`, `[{"type":"text","text":"a long prompt"}]`} {
		var req ChatCompletionRequest
		if err := json.Unmarshal([]byte(`{"messages":[{"role":"user","content":`+content+`}]}`), &req); err != nil {
			t.Fatal(err)
		}
		raw := req.Messages[0].Content
		if p := req.Messages[0].ParsedContent(); p.StrictTextJoined != "a long prompt" {
			t.Fatalf("%s: parsed as %+v", content, p)
		}
		c, ok := contentCacheRegistry.Load(contentCacheKey{base: weak.Make(&raw[0]), len: len(raw)})
		if !ok {
			t.Fatalf("%s: not registered", content)
		}
		if c.(*parsedContentCache).parsed != nil {
			t.Errorf("%s: the text is kept", content)
		}
		runtime.KeepAlive(raw)
	}
}

func TestChatCompletionRequestUnknownMessageFields(t *testing.T) {
	cases := []struct {
		name string
		body string
		want bool
	}{
		{
			name: "canonical fields only",
			body: `{"model":"gpt-4o","messages":[{"role":"user","content":"hi","name":"alice"}]}`,
			want: false,
		},
		{
			name: "unknown custom field",
			body: `{"model":"gpt-4o","messages":[{"role":"user","content":"hi","extra_key":1}]}`,
			want: true,
		},
		{
			name: "non-wire message field prefix",
			body: `{"model":"gpt-4o","messages":[{"role":"assistant","content":"hi","prefix":true}]}`,
			want: true,
		},
		{
			name: "legacy function call",
			body: `{"model":"gpt-4o","messages":[{"role":"assistant","content":null,"function_call":{"name":"f","arguments":"{}"}}]}`,
			want: false,
		},
		{
			name: "legacy function call in another letter case",
			body: `{"model":"gpt-4o","messages":[{"role":"assistant","content":null,"Function_Call":{"name":"f","arguments":"{}"}}]}`,
			want: true,
		},
		{
			name: "null message entry",
			body: `{"model":"gpt-4o","messages":[null]}`,
			want: true,
		},
	}

	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			var req ChatCompletionRequest
			if err := json.Unmarshal([]byte(tc.body), &req); err != nil {
				t.Fatalf("unmarshal error: %v", err)
			}
			if req.HasUnknownMessageFields != tc.want {
				t.Fatalf("HasUnknownMessageFields = %v, want %v", req.HasUnknownMessageFields, tc.want)
			}
		})
	}
}

func TestParsedContentStrictTextAndDuplicateKeys(t *testing.T) {
	strictMsg := Message{Content: json.RawMessage(`[{"type":"text","text":"a"},{"type":"text","text":"b"}]`)}
	p := strictMsg.ParsedContent()
	if !p.StrictText || p.StrictTextJoined != "a\nb" || p.HasImage {
		t.Fatalf("unexpected strict text parse: %+v", p)
	}

	extraKeyMsg := Message{Content: json.RawMessage(`[{"type":"text","text":"a","cache_control":{"type":"ephemeral"}}]`)}
	if extraKeyMsg.ParsedContent().StrictText {
		t.Fatal("expected StrictText = false when part has extra key")
	}

	nullMsg := Message{Content: json.RawMessage(`null`)}
	if nullMsg.ParsedContent().StrictText {
		t.Fatal("expected StrictText = false for null content")
	}

	// Duplicate typed routing/framing keys must still fail validation.
	for _, bad := range []string{
		`{"model":7,"model":"gpt-4o"}`,
		`{"MODEL":7,"model":"gpt-4o"}`,
		`{"stream":"yes","stream":true}`,
	} {
		var req ChatCompletionRequest
		if err := json.Unmarshal([]byte(bad), &req); err == nil {
			t.Errorf("%s: expected error, got nil", bad)
		}
	}
}
