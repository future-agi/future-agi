package models

import (
	"encoding/json"
	"reflect"
	"runtime"
	"strings"
	"sync"
	"testing"
	"time"
	"unsafe"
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

// A large file is read once, however the message was made, and only what the
// summary says of it is kept. Text beside it is not kept twice.
func TestParsedContentReadsALargeFileOnce(t *testing.T) {
	file := `{"type":"file","file":{"file_data":"data:application/pdf;base64,JVBERi` + strings.Repeat("A", 200_000) + `"}}`
	small := `{"type":"file","file":{"file_data":"data:application/pdf;base64,` + strings.Repeat("A", 60_000) + `"}}`
	text := func(n int) string { return `{"type":"text","text":"` + strings.Repeat("a", n) + `"}` }
	for _, tc := range []struct {
		name, content string
		kept          bool
	}{
		{"a file", "[" + text(100) + "," + file + "]", true},
		{"many small files", "[" + small + "," + small + "," + small + "]", true},
		{"a large text beside it", "[" + text(100_000) + "," + file + "]", false},
		{"many links", "[" + strings.Repeat(`{"type":"file","file":{"file_id":"f"}},`, 5_000) + text(1) + "]", false},
		{"text parts", "[" + text(100_000) + "," + text(100_000) + "]", false},
		{"a text", `"` + strings.Repeat("a", 200_000) + `"`, false},
		{"a long type", `[{"type":"` + strings.Repeat("a", 100_000) + `"}]`, false},
		{"a small file", `[{"type":"file","file":{"file_id":"f"}}]`, false},
	} {
		var req ChatCompletionRequest
		if err := json.Unmarshal([]byte(`{"messages":[{"role":"user","content":`+tc.content+`}]}`), &req); err != nil {
			t.Fatal(err)
		}
		for made, m := range map[string]Message{"decoded": req.Messages[0], "translated": {Role: "user", Content: json.RawMessage(tc.content)}} {
			first := m.ParsedContent()
			if again := m.ParsedContent(); (first == again) != tc.kept {
				t.Errorf("%s, %s: kept %v, want %v", tc.name, made, first == again, tc.kept)
			}
			m.Content = append(json.RawMessage(nil), m.Content...)
			if other := m.ParsedContent(); other == first || !reflect.DeepEqual(other, first) {
				t.Errorf("%s, %s: new content is not read again", tc.name, made)
			}
		}
	}
	for _, link := range []string{"data:text/csv;base64," + small, "data:text/csv;base64"} {
		if media := namedType(link); media != "text/csv" || unsafe.StringData(media) == unsafe.StringData(link[len("data:"):]) {
			t.Errorf("%q is a part of its link, which stays in memory with it", media)
		}
	}
}

// Two requests' steps can read content at the same time, before it is registered.
func TestParsedContentReadAtTheSameTime(t *testing.T) {
	content := `[{"type":"file","file":{"file_data":"data:application/pdf;base64,JVBERi` + strings.Repeat("A", 200_000) + `"}}]`
	for range 50 {
		m := Message{Role: "user", Content: json.RawMessage(content)}
		got := make([]*ParsedMessageContent, 8)
		var wg sync.WaitGroup
		for i := range got {
			wg.Add(1)
			go func() {
				defer wg.Done()
				got[i] = m.ParsedContent()
			}()
		}
		wg.Wait()
		for _, p := range got {
			if p != got[0] || p.Parts[0].InlinePDF == 0 {
				t.Fatalf("summaries %p and %p, want one with the size of the file", p, got[0])
			}
		}
	}
}

// A summary that is kept does not keep the content, and its entry goes with it.
func TestKeptSummaryLetsTheContentGo(t *testing.T) {
	file := `{"type":"file","file":{"filename":"a.pdf","file_data":"data:application/pdf;base64,JVBERi` + strings.Repeat("A", 200_000) + `"}}`
	m := Message{Role: "user", Content: json.RawMessage(`[{"type":"text","text":"Read this."},` + file + `]`)}
	summary := m.ParsedContent()
	if summary != m.ParsedContent() {
		t.Fatal("the summary is not kept")
	}
	gone := weak.Make(&m.Content[0])
	key := contentCacheKey{base: gone, len: len(m.Content)}
	m.Content = nil
	entry := true
	for range 100 {
		runtime.GC()
		if _, entry = contentCacheRegistry.Load(key); !entry {
			break
		}
		time.Sleep(10 * time.Millisecond)
	}
	if gone.Value() != nil || entry {
		t.Errorf("content in memory %v, entry %v; want both gone", gone.Value() != nil, entry)
	}
	runtime.KeepAlive(summary)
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
