package common

import (
	"encoding/json"
	"reflect"
	"slices"
	"sync"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/models"
)

func chatWithFields(t *testing.T) map[string]*models.ChatCompletionRequest {
	t.Helper()
	requests := map[string]*models.ChatCompletionRequest{}
	for name, last := range map[string]string{
		"plain":       `{"role":"user","content":"last"}`,
		"tool call":   `{"role":"assistant","tool_calls":[{"id":"c","type":"function","function":{"name":"f","arguments":"{}"}}]}`,
		"prefix":      `{"role":"assistant","content":"A","prefix":true}`,
		"reasoning":   `{"role":"assistant","content":"A","reasoning":"r"}`,
		"details":     `{"role":"assistant","content":"A","reasoning_details":[{"type":"reasoning.text"}]}`,
		"extra":       `{"role":"assistant","tool_calls":[{"id":"c","type":"function","function":{"name":"f","arguments":"{}"},"extra_content":{"google":{"thought_signature":"s"}}}]}`,
		"images":      `{"role":"assistant","content":"A","images":[{"type":"image_url"}]}`,
		"audio reply": `{"role":"assistant","audio":{"id":"a"}}`,
	} {
		var req models.ChatCompletionRequest
		if err := json.Unmarshal([]byte(`{"model":"m","messages":[{"role":"user","content":"first"},`+last+`]}`), &req); err != nil {
			t.Fatal(err)
		}
		requests[name] = &req
	}
	return requests
}

// The copy for an upstream has the same fields as one that always copies the
// list, and the request stays as it was. Only a list that nobody changes is shared.
func TestChatRequestForUpstreamSharesOnlyAnUnchangedList(t *testing.T) {
	alwaysCopied := func(req *models.ChatCompletionRequest, usesOpenRouter bool) models.ChatCompletionRequest {
		out := *req
		out.Messages = slices.Clone(req.Messages)
		for i := range out.Messages {
			m := &out.Messages[i]
			m.ToolCalls, m.Prefix = slices.Clone(m.ToolCalls), false
			if !usesOpenRouter {
				m.Reasoning, m.ReasoningDetails = "", nil
				for j := range m.ToolCalls {
					m.ToolCalls[j].ExtraContent = nil
				}
			}
		}
		return out
	}
	shared := map[string][2]bool{ // for another upstream, for OpenRouter
		"plain": {true, true}, "tool call": {true, true}, "reasoning": {false, true}, "details": {false, true}, "extra": {false, true},
	}
	for name, req := range chatWithFields(t) {
		for i, usesOpenRouter := range []bool{false, true} {
			before, _ := json.Marshal(req)
			got, want := ChatRequestForUpstream(req, usesOpenRouter), alwaysCopied(req, usesOpenRouter)
			if !reflect.DeepEqual(got, want) {
				t.Errorf("%s, OpenRouter %v:\n got %+v\nwant %+v", name, usesOpenRouter, got.Messages, want.Messages)
			}
			if after, _ := json.Marshal(req); string(after) != string(before) {
				t.Errorf("%s, OpenRouter %v: the request changed: %s", name, usesOpenRouter, after)
			}
			if same := &got.Messages[0] == &req.Messages[0]; same != shared[name][i] {
				t.Errorf("%s, OpenRouter %v: list shared = %v", name, usesOpenRouter, same)
			}
		}
	}
}

// Attempts of one request can overlap: one that was given up may still be
// encoded when the next starts. Run with -race.
func TestChatRequestForUpstreamInOverlappingAttempts(t *testing.T) {
	for name, req := range chatWithFields(t) {
		var wg sync.WaitGroup
		for i := range 8 {
			wg.Go(func() {
				out := ChatRequestForUpstream(req, i%2 == 0)
				out.Model = "attempt"
				if _, err := json.Marshal(&out); err != nil {
					t.Errorf("%s: %v", name, err)
				}
			})
		}
		wg.Wait()
	}
}
