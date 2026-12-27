package models

import (
	"bytes"
	"encoding/base64"
	"encoding/json"
	"image"
	"image/png"
	"slices"
	"strings"
	"testing"
)

func pngOf(t *testing.T, width, height int) string {
	t.Helper()
	var b bytes.Buffer
	if err := png.Encode(&b, image.NewGray(image.Rect(0, 0, width, height))); err != nil {
		t.Fatal(err)
	}
	return "data:image/png;base64," + base64.StdEncoding.EncodeToString(b.Bytes())
}

// Which pictures a request goes out with, by what the provider's pages say. One that
// the gateway sent before, whatever it is, stays.
func TestPicturesThatAProviderWouldRefuseStayBehind(t *testing.T) {
	const claude, nova = "anthropic.claude-haiku-4-5-20251001-v1:0", "us.amazon.nova-pro-v1:0"
	defer func(was func(string) bool) { BedrockConverse = was }(BedrockConverse)
	BedrockConverse = func(model string) bool { return strings.HasPrefix(model, "us.") }
	small, screen, page := pngOf(t, 10, 10), pngOf(t, 3456, 2234), pngOf(t, 10, 9400)
	large := small + strings.Repeat("A", 5<<20)
	for _, tc := range []struct {
		name, model, from string
		route             ChatRoute
		url               string
		pictures          int
		sent              int
	}{
		{"one", claude, "", RouteBedrock, small, 1, 1},
		{"a page of 9,400 pixels", claude, "", RouteBedrock, page, 1, 0},
		{"over 3.75 MB", claude, "", RouteBedrock, large, 1, 0},
		{"20 screens", "claude-haiku-4-5", "", RouteMessages, screen, 20, 20},
		{"21 screens", "claude-haiku-4-5", "", RouteMessages, screen, 21, 0},
		{"21 small ones", "claude-haiku-4-5", "", RouteMessages, small, 21, 21},
		{"101", "claude-haiku-4-5", "", RouteMessages, small, 101, 0},
		{"a JPEG that says it is a PNG", "claude-haiku-4-5", "", RouteMessages, "data:image/png;base64,/9j/4AAQSkZJRgABAQ==", 1, 0},
		{"behind an address", "claude-haiku-4-5", "", RouteMessages, "https://example.invalid/a.png", 1, 0},
		{"a chat client to Converse, as before", nova, "", RouteBedrock, page, 21, 21},
		{"a Gemini client to Converse", nova, "google", RouteBedrock, small, 20, 20},
		{"a Gemini client to Converse, 21", nova, "google", RouteBedrock, small, 21, 0},
		{"a Messages client, refused before", claude, "anthropic", RouteBedrock, page, 21, 21},
		{"to chat completions, as it was sent", "gpt-4o", "", RouteChat, page, 1, 1},
	} {
		t.Run(tc.name, func(t *testing.T) {
			req := &ChatCompletionRequest{Model: tc.model, TranslatedFrom: tc.from}
			for range tc.pictures {
				content, _ := json.Marshal([]map[string]any{{"type": "text", "text": "done"}, {"type": "image_url", "image_url": map[string]string{"url": tc.url}}})
				req.Messages = append(req.Messages, Message{Role: "tool", ToolCallID: "c", Content: content})
			}
			before := strings.Count(string(marshalled(t, req.Messages)), "image_url\":")
			if got := strings.Count(string(marshalled(t, MessagesFor(tc.route, req))), "image_url\":"); got != tc.sent {
				t.Errorf("%d of %d pictures are sent, want %d", got, before, tc.sent)
			}
			if strings.Count(string(marshalled(t, req.Messages)), "image_url\":") != before {
				t.Error("the client's request was changed")
			}
			if named := strings.Contains(strings.Join(OmittedParams(tc.route, req), ","), "image"); named != (tc.sent < tc.pictures) {
				t.Errorf("named = %t", named)
			}
			second := *req
			second.AsBefore = true
			sentBefore := strings.Contains(string(marshalled(t, MessagesFor(tc.route, &second))), "image_url\":")
			if adds := AddsParts(tc.route, req) != AddsNothing; adds != (tc.sent > 0 && !sentBefore) {
				t.Errorf("adds parts = %t", adds)
			}
		})
	}
}

func marshalled(t *testing.T, v any) []byte {
	t.Helper()
	b, err := json.Marshal(v)
	if err != nil {
		t.Fatal(err)
	}
	return b
}

// A result in the old form, of the role function, is a tool result to every route but
// chat completions, also for its pictures.
func TestPicturesOfAnOldFunctionResult(t *testing.T) {
	req := &ChatCompletionRequest{Model: "claude-sonnet-5", Messages: []Message{
		{Role: "assistant", FunctionCall: &FunctionCall{Name: "look", Arguments: "{}"}},
		{Role: "function", Name: "look", Content: json.RawMessage(`[{"type":"text","text":"a cat"},{"type":"image_url","image_url":{"url":"` + pngOf(t, 8, 8) + `"}}]`)},
	}}
	before := WithoutAddedParts(req)
	if AddsParts(RouteMessages, req) != AddsPart || AddsParts(RouteChat, req) != AddsNothing || AddsParts(RouteMessages, before) != AddsNothing {
		t.Error("the picture does not count as one that was left out before")
	}
	if m := MessagesFor(RouteMessages, before)[1]; m.Role != "tool" || m.ToolCallID == "" || string(m.Content) != `[{"type":"text","text":"a cat"}]` {
		t.Errorf("the earlier form has %s", marshalled(t, m))
	}
	if first, earlier := OmittedParams(RouteMessages, req), OmittedParams(RouteMessages, before); slices.Contains(first, "image") || !slices.Contains(earlier, "image") {
		t.Errorf("named %v, and in the earlier form %v", first, earlier)
	}
	if req.Messages[1].Role != "function" {
		t.Error("the request itself was changed")
	}
}
