package requestview

import (
	"context"
	"encoding/json"
	"strings"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/models"
)

// completion is a /v1/completions request with prompt, and its prompt view.
func completion(prompt string) (*models.CompletionRequest, *CompletionPrompt) {
	req := &models.CompletionRequest{Model: "m", Prompt: json.RawMessage(prompt)}
	return req, Completion(req, req.ToChatRequest())
}

// A check's rewrite of the chat request built from the prompt is written
// into the prompt the provider gets: a string, or each prompt of a list.
func TestCompletion_WritesTheRewriteIntoThePrompt(t *testing.T) {
	for _, tc := range []struct{ prompt, rewritten, want string }{
		{`"my ssn 1"`, "my ssn ***", `"my ssn ***"`},
		{`["hi","my ssn 1"]`, "hi\nmy ssn ***", `["hi","my ssn ***"]`},
		{`["a\nb 1","c"]`, "a\nb ***\nc", `["a\nb ***","c"]`},
	} {
		req, p := completion(tc.prompt)
		chat, _ := p.ChatRequest(context.Background())
		chat.Messages[0].Content, _ = json.Marshal(tc.rewritten)
		if err := p.ApplyChecks(); err != nil {
			t.Fatalf("%s: %v", tc.prompt, err)
		}
		if string(req.Prompt) != tc.want {
			t.Errorf("prompt %s became %s, want %s", tc.prompt, req.Prompt, tc.want)
		}
	}
}

// No rewrite leaves the prompt as sent; a rewrite that cannot be written is
// an error, and the prompt stays as it was.
func TestCompletion_RefusesWhatItCannotWrite(t *testing.T) {
	req, p := completion(`["a","b"]`)
	if err := p.ApplyChecks(); err != nil || string(req.Prompt) != `["a","b"]` {
		t.Errorf("with no rewrite: %v, prompt %s", err, req.Prompt)
	}
	for _, tc := range []struct{ prompt, rewritten, why string }{
		{`["call 555-123","4567 now"]`, "call *** now", "across two prompts"},
		{`[1,2,3]`, "***", "token ids"},
	} {
		req, p := completion(tc.prompt)
		// The chat request the checks read (rc.Request); ChatRequest gives
		// none for a prompt of token ids, which cannot be read.
		chat := p.chat
		chat.Messages[0].Content, _ = json.Marshal(tc.rewritten)
		err := p.ApplyChecks()
		if err == nil || !strings.Contains(err.Error(), tc.why) || string(req.Prompt) != tc.prompt {
			t.Errorf("%s: error %v, prompt %s; want an error that says %q and the prompt as sent", tc.prompt, err, req.Prompt, tc.why)
		}
	}
}

// A prompt the provider decodes rather than reads as text (token ids, a
// list of them, or a list that is not all strings) cannot be read: the chat
// request built from it holds its JSON text, not what the model reads.
// ChatRequest gives no request and says why, so the guardrail plugin
// refuses it when a check would block or rewrite it. A string, a list of
// strings and no prompt are read.
func TestCompletion_ATokenIDPromptCannotBeRead(t *testing.T) {
	for _, prompt := range []string{`[5618,1052,856]`, `[[1,2],[3]]`, `["a",1]`, `{"x":1}`, `7`} {
		_, p := completion(prompt)
		if req, reason := p.ChatRequest(context.Background()); req != nil || !strings.Contains(reason, "cannot read") || !strings.Contains(reason, "prompt") {
			t.Errorf("%s: request %v, reason %q; want none, and a reason about the prompt", prompt, req, reason)
		}
	}
	for _, prompt := range []string{`"hello"`, `["a","b"]`, `null`, ``} {
		_, p := completion(prompt)
		if req, reason := p.ChatRequest(context.Background()); req == nil || reason != "" {
			t.Errorf("%s: request %v, reason %q; want it read", prompt, req, reason)
		}
	}
}

// A request's suffix, which the provider reads too, is a second message of
// the chat request the checks read; a check's rewrite of it is written into
// the suffix sent, and a rewrite of only the prompt leaves the suffix as
// sent.
func TestCompletion_WritesTheRewriteIntoTheSuffix(t *testing.T) {
	for _, tc := range []struct{ rewritePrompt, rewriteSuffix, wantPrompt, wantSuffix string }{
		{"", "end ***", `"my ssn 1"`, "end ***"},
		{"my ssn ***", "end ***", `"my ssn ***"`, "end ***"},
		{"my ssn ***", "", `"my ssn ***"`, "end 2"},
	} {
		req := &models.CompletionRequest{Model: "m", Prompt: json.RawMessage(`"my ssn 1"`), Suffix: "end 2"}
		p := Completion(req, req.ToChatRequest())
		chat, _ := p.ChatRequest(context.Background())
		if len(chat.Messages) != 2 || string(chat.Messages[1].Content) != `"end 2"` {
			t.Fatalf("chat request %+v, want the suffix as its second message", chat.Messages)
		}
		if tc.rewritePrompt != "" {
			chat.Messages[0].Content, _ = json.Marshal(tc.rewritePrompt)
		}
		if tc.rewriteSuffix != "" {
			chat.Messages[1].Content, _ = json.Marshal(tc.rewriteSuffix)
		}
		if err := p.ApplyChecks(); err != nil {
			t.Fatal(err)
		}
		if string(req.Prompt) != tc.wantPrompt || req.Suffix != tc.wantSuffix {
			t.Errorf("prompt %s, suffix %q; want %s, %q", req.Prompt, req.Suffix, tc.wantPrompt, tc.wantSuffix)
		}
	}
	// A rewrite that cannot be written leaves the suffix as sent too.
	req := &models.CompletionRequest{Model: "m", Prompt: json.RawMessage(`["call 555-123","4567 now"]`), Suffix: "end 2"}
	p := Completion(req, req.ToChatRequest())
	p.chat.Messages[0].Content, _ = json.Marshal("call *** now")
	p.chat.Messages[1].Content, _ = json.Marshal("end ***")
	if err := p.ApplyChecks(); err == nil || req.Suffix != "end 2" {
		t.Errorf("error %v, suffix %q; want an error and the suffix as sent", err, req.Suffix)
	}
}

// A suffix rewrite reaches the serialized body the key-policy projection
// check reads (Body), and a suffix rewrite that is not text is refused
// without changing the prompt or the suffix sent.
func TestCompletion_WritesSuffixAndBodyAndPreservesOnError(t *testing.T) {
	req := &models.CompletionRequest{
		Model:  "m",
		Prompt: json.RawMessage(`"hello"`),
		Suffix: "contact alice@example.com",
	}
	chat := req.ToChatRequest()
	p := Completion(req, chat)
	if len(chat.Messages) != 2 || string(chat.Messages[1].Content) != `"contact alice@example.com"` {
		t.Fatalf("chat request %+v, want the suffix as its second message", chat.Messages)
	}

	chat.Messages[1].Content = json.RawMessage(`"contact [REDACTED:email]"`)
	if err := p.ApplyChecks(); err != nil {
		t.Fatalf("ApplyChecks() error = %v", err)
	}
	if string(req.Prompt) != `"hello"` || req.Suffix != "contact [REDACTED:email]" {
		t.Fatalf("prompt=%s suffix=%q", req.Prompt, req.Suffix)
	}
	if !strings.Contains(string(p.Body()), `"contact [REDACTED:email]"`) || strings.Contains(string(p.Body()), "alice@example.com") {
		t.Fatalf("Body() does not hold the rewritten suffix: %s", p.Body())
	}

	// Non-text suffix rewrite is rejected without mutating prompt or suffix.
	reqErr := &models.CompletionRequest{
		Model:  "m",
		Prompt: json.RawMessage(`"old prompt"`),
		Suffix: "old suffix",
	}
	chatErr := reqErr.ToChatRequest()
	pErr := Completion(reqErr, chatErr)
	chatErr.Messages[0].Content = json.RawMessage(`"new prompt"`)
	chatErr.Messages[1].Content = json.RawMessage(`{invalid`)
	if err := pErr.ApplyChecks(); err == nil {
		t.Fatal("expected error for non-text suffix rewrite")
	}
	if string(reqErr.Prompt) != `"old prompt"` || reqErr.Suffix != "old suffix" {
		t.Fatalf("request mutated on error: prompt=%s suffix=%q", reqErr.Prompt, reqErr.Suffix)
	}
}
