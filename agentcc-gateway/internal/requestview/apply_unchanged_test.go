package requestview

import (
	"context"
	"encoding/json"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/models"
)

// A link and a text with the characters that JSON for HTML writes as escapes:
// <, >, &, U+2028 and U+2029. The text also holds an escape of the client's.
const (
	escapedLink = "https://images.example.invalid/a.png?x=<1>&y=2\u2028\u2029"
	escapedText = `a < b && c > d \u00e9 ` + "\u2028\u2029"
)

// throughJSON makes req's messages the copy that an organization's check which
// rewrites requests reads and leaves: the same messages, written as JSON and
// read again.
func throughJSON(t *testing.T, req *models.ChatCompletionRequest) {
	t.Helper()
	data, err := json.Marshal(req.Messages)
	if err != nil {
		t.Fatal(err)
	}
	var copied []models.Message
	if err := json.Unmarshal(data, &copied); err != nil {
		t.Fatal(err)
	}
	req.Messages = copied
}

// A check that rewrites requests and finds nothing leaves the body as the
// client sent it: a message with only an image, which has no place for a text,
// is no rewrite.
func TestApplyChecks_AnUnchangedCopyLeavesTheBody(t *testing.T) {
	for _, tc := range []struct {
		name string
		read func(body []byte) *View
		body string
	}{
		{"messages, only an image", Anthropic, `{"model":"m","messages":[{"role":"user","content":[{"type":"image","source":{"type":"url","url":"` + escapedLink + `"}}]}]}`},
		{"messages, a text and an image", Anthropic, `{"messages":[{"role":"user","content":[{"type":"text","text":"` + escapedText + `"},{"type":"image","source":{"type":"url","url":"` + escapedLink + `"}}]}]}`},
		{"messages, a text", Anthropic, `{"system":"` + escapedText + `","messages":[{"role":"user","content":"` + escapedText + `"}]}`},
		{"messages, a tool call", Anthropic, `{"messages":[{"role":"assistant","content":[{"type":"tool_use","id":"t","name":"f","input":{"q":"` + escapedText + `"}}]}]}`},
		{"responses, only an image", Responses, `{"model":"m","input":[{"role":"user","content":[{"type":"input_image","image_url":"` + escapedLink + `"}]}]}`},
		{"responses, a text", Responses, `{"model":"m","input":"` + escapedText + `"}`},
		{"generateContent, only an image", func(b []byte) *View { return Gemini(b, "m", false) }, `{"contents":[{"role":"user","parts":[{"fileData":{"mimeType":"image/png","fileUri":"` + escapedLink + `"}}]}]}`},
		{"generateContent, a text", func(b []byte) *View { return Gemini(b, "m", false) }, `{"contents":[{"role":"user","parts":[{"text":"` + escapedText + `"}]}]}`},
		{"thread message, only an image", ThreadMessage, `{"role":"user","content":[{"type":"image_url","image_url":{"url":"` + escapedLink + `"}}]}`},
	} {
		t.Run(tc.name, func(t *testing.T) {
			v := tc.read([]byte(tc.body))
			throughJSON(t, readOK(t, v))
			if err := v.ApplyChecks(); err != nil {
				t.Fatalf("ApplyChecks: %v", err)
			}
			if got := string(v.Body()); got != tc.body {
				t.Errorf("body\n got %s\nwant %s", got, tc.body)
			}
		})
	}
}

// A rewrite of one message is written into the body, and the image beside it
// stays as the client sent it.
func TestApplyChecks_WritesARewriteBesideAnImage(t *testing.T) {
	const image = `{"role":"user","content":[{"type":"image","source":{"type":"url","url":"` + escapedLink + `"}}]}`
	v := Anthropic([]byte(`{"model":"m","messages":[` + image + `,{"role":"user","content":"my ssn 1 & more"}]}`))
	req := readOK(t, v)
	throughJSON(t, req)
	rewriteMessage(t, req, 1, "my ssn *** & more")
	want := `{"model":"m","messages":[` + image + `,{"role":"user","content":"my ssn *** & more"}]}`
	for _, call := range []string{"first", "second"} {
		if err := v.ApplyChecks(); err != nil {
			t.Fatalf("%s ApplyChecks: %v", call, err)
		}
		if got := string(v.Body()); got != want {
			t.Errorf("%s ApplyChecks: body\n got %s\nwant %s", call, got, want)
		}
	}
}

// An embeddings input and a completion's prompt and suffix that a check left as
// they were reach the provider in the client's bytes, a list too.
func TestApplyChecks_AnUnchangedCopyLeavesTheFields(t *testing.T) {
	for _, input := range []string{`"` + escapedText + `"`, `["` + escapedText + `","b"]`} {
		embedding := &models.EmbeddingRequest{Model: "e", Input: json.RawMessage(input)}
		fields := Embedding(embedding)
		chat, reason := fields.ChatRequest(context.Background())
		if chat == nil || reason != "" {
			t.Fatalf("%s: unread (%q)", input, reason)
		}
		throughJSON(t, chat)
		if err := fields.ApplyChecks(); err != nil || string(embedding.Input) != input {
			t.Errorf("embeddings: %v, input %s, want %s", err, embedding.Input, input)
		}

		const suffix = "x < y & z\u2028"
		completion := &models.CompletionRequest{Model: "m", Prompt: json.RawMessage(input), Suffix: suffix}
		prompt := Completion(completion, completion.ToChatRequest())
		throughJSON(t, prompt.chat)
		if err := prompt.ApplyChecks(); err != nil || string(completion.Prompt) != input || completion.Suffix != suffix {
			t.Errorf("completions: %v, prompt %s, suffix %q, want %s and %q", err, completion.Prompt, completion.Suffix, input, suffix)
		}
	}
}

// Only the escapes that JSON for HTML writes make no rewrite: any other text,
// and content that is not JSON, is one.
func TestSameContent(t *testing.T) {
	for _, tc := range []struct {
		name, content, read string
		same                bool
	}{
		{"the same bytes", `"a & b"`, `"a & b"`, true},
		{"escapes for the same characters", `"\u003ca\u003e \u0026 \u2028\u2029"`, "\"<a> & \u2028\u2029\"", true},
		{"nothing read, nothing written", ``, ``, true},
		{"another text", `"a \u0026 ***"`, `"a & b"`, false},
		{"the text of an escape", `"a \\u0026 b"`, `"a & b"`, false},
		{"a text where none was read", `"a"`, ``, false},
		{"an empty text", `""`, `"a & b"`, false},
		{"not JSON", `{invalid`, `"a & b"`, false},
	} {
		t.Run(tc.name, func(t *testing.T) {
			if got := sameContent(json.RawMessage(tc.content), json.RawMessage(tc.read)); got != tc.same {
				t.Errorf("sameContent(%s, %s) = %v, want %v", tc.content, tc.read, got, tc.same)
			}
		})
	}
}
