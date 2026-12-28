package models

import (
	"bytes"
	"encoding/json"
	"strings"
	"testing"
)

func TestChatCompletionRequestUnmarshalJSON_EdgeCasesAndNoAliasing(t *testing.T) {
	t.Run("decoded slices do not alias input body", func(t *testing.T) {
		body := []byte(`{"model":"gpt-4o","messages":[{"role":"user","content":"hello world","thinking_blocks":[{"type":"thinking"}],"annotations":[{"type":"url"}],"reasoning_details":[{"text":"r"}],"images":["img1"]}],"custom_ext":{"k":"v"}}`)
		var req ChatCompletionRequest
		if err := json.Unmarshal(body, &req); err != nil {
			t.Fatalf("Unmarshal error: %v", err)
		}
		// Mutate the original buffer in place; kept slices must stay unchanged.
		for i := range body {
			body[i] = 'X'
		}
		if string(req.Messages[0].Content) != `"hello world"` {
			t.Fatalf("Content aliased input buffer: %q", string(req.Messages[0].Content))
		}
		if string(req.Messages[0].ThinkingBlocks) != `[{"type":"thinking"}]` {
			t.Fatalf("ThinkingBlocks aliased input buffer: %q", string(req.Messages[0].ThinkingBlocks))
		}
		if string(req.Extra["custom_ext"]) != `{"k":"v"}` {
			t.Fatalf("Extra aliased input buffer: %q", string(req.Extra["custom_ext"]))
		}
	})

	t.Run("duplicate keys keep last value", func(t *testing.T) {
		body := []byte(`{"model":"gpt-3.5","model":"gpt-4o","messages":[{"role":"user","role":"assistant","content":"first","content":"second"}]}`)
		var req ChatCompletionRequest
		if err := json.Unmarshal(body, &req); err != nil {
			t.Fatalf("Unmarshal error: %v", err)
		}
		if req.Model != "gpt-4o" {
			t.Errorf("Model = %q, want gpt-4o", req.Model)
		}
		if len(req.Messages) != 1 || req.Messages[0].Role != "assistant" || string(req.Messages[0].Content) != `"second"` {
			t.Errorf("Messages = %+v", req.Messages)
		}
	})

	t.Run("case-folded routing keys and message fields", func(t *testing.T) {
		var bad ChatCompletionRequest
		if err := json.Unmarshal([]byte(`{"Model":123,"messages":[]}`), &bad); err == nil {
			t.Fatal("expected error for non-string Model")
		}
		if err := json.Unmarshal([]byte(`{"STREAM":"yes","messages":[]}`), &bad); err == nil {
			t.Fatal("expected error for non-bool STREAM")
		}
		var folded ChatCompletionRequest
		if err := json.Unmarshal([]byte(`{"model":"gpt-4o","messages":[{"Role":"user","Content":"hi"}]}`), &folded); err != nil {
			t.Fatalf("unexpected error: %v", err)
		}
		if !folded.HasUnknownMessageFields || folded.Messages[0].Role != "user" || string(folded.Messages[0].Content) != `"hi"` {
			t.Fatalf("folded message = %+v, hasUnknown=%v", folded.Messages[0], folded.HasUnknownMessageFields)
		}
	})

	t.Run("null body, null messages, and null message element", func(t *testing.T) {
		var r1 ChatCompletionRequest
		if err := json.Unmarshal([]byte(`null`), &r1); err != nil {
			t.Fatalf("null body error: %v", err)
		}
		var r2 ChatCompletionRequest
		if err := json.Unmarshal([]byte(`{"model":"gpt-4o","messages":null}`), &r2); err != nil {
			t.Fatalf("null messages error: %v", err)
		}
		if r2.Messages != nil {
			t.Errorf("expected nil Messages, got %v", r2.Messages)
		}
		var r3 ChatCompletionRequest
		if err := json.Unmarshal([]byte(`{"model":"gpt-4o","messages":[null]}`), &r3); err != nil {
			t.Fatalf("null element error: %v", err)
		}
		if len(r3.Messages) != 1 || !r3.HasUnknownMessageFields {
			t.Errorf("got len=%d hasUnknown=%v", len(r3.Messages), r3.HasUnknownMessageFields)
		}
	})

	t.Run("odd JSON errors: trailing bytes, deep nesting, range overflow, invalid UTF-8", func(t *testing.T) {
		deep := []byte(`{"model":"gpt-4o","extra":` + strings.Repeat("[", maxJSONNestingDepth+2) + strings.Repeat("]", maxJSONNestingDepth+2) + `}`)
		var r ChatCompletionRequest
		if err := r.UnmarshalJSON(deep); err == nil {
			t.Error("expected error for deep nesting")
		}
		if err := r.UnmarshalJSON([]byte(`{"model":"gpt-4o"} trailing`)); err == nil {
			t.Error("expected error for trailing bytes")
		}
		if err := json.Unmarshal([]byte(`{"model":"gpt-4o","max_tokens":99999999999999999999999}`), &r); err == nil {
			t.Error("expected error for out-of-range integer")
		}
		// Invalid UTF-8 bytes inside a JSON string are replaced by U+FFFD just like encoding/json.
		var utf8Req ChatCompletionRequest
		rawUTF8 := append([]byte(`{"model":"gpt-4o","messages":[{"role":"user","content":"a`), 0xff, '"', '}', ']', '}')
		if err := json.Unmarshal(rawUTF8, &utf8Req); err != nil {
			t.Fatalf("unexpected error on raw invalid UTF-8: %v", err)
		}
		if !bytes.Contains(utf8Req.Messages[0].Content, []byte{0xff}) && !bytes.Contains(utf8Req.Messages[0].Content, []byte("\ufffd")) {
			t.Errorf("unexpected content: %v", utf8Req.Messages[0].Content)
		}
	})
}
