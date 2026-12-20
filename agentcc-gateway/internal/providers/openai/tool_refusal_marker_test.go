package openai

import (
	"encoding/json"
	"strings"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/routing"
)

// Every tool, tool call and tool_choice refusal of the Responses route is
// marked as the gateway's own, so failover, retry and model fallback skip it. A
// refusal about anything else the route cannot carry stays an ordinary 400.
func TestResponsesToolRefusalsAreMarkedAtOrigin(t *testing.T) {
	custom := models.Tool{}
	if err := json.Unmarshal([]byte(`{"type":"custom","custom":{"name":"run_sql"}}`), &custom); err != nil {
		t.Fatal(err)
	}
	cases := []struct {
		name       string
		edit       func(*models.ChatCompletionRequest)
		wantMarked bool
	}{
		{"custom tool beside a function tool", func(r *models.ChatCompletionRequest) { r.Tools = append(r.Tools, custom) }, true},
		{"custom tool call in history", func(r *models.ChatCompletionRequest) { r.Messages[2].ToolCalls[0].Type = "custom" }, true},
		{"unknown tool_choice mode", func(r *models.ChatCompletionRequest) { r.ToolChoice = json.RawMessage(`"sometimes"`) }, true},
		{"custom tool_choice", func(r *models.ChatCompletionRequest) {
			r.ToolChoice = json.RawMessage(`{"type":"custom","custom":{"name":"run_sql"}}`)
		}, true},
		{"allowed_tools with a bad mode", func(r *models.ChatCompletionRequest) {
			r.ToolChoice = json.RawMessage(`{"type":"allowed_tools","allowed_tools":{"mode":"sometimes","tools":[]}}`)
		}, true},
		{"allowed_tools with a custom tool", func(r *models.ChatCompletionRequest) {
			r.ToolChoice = json.RawMessage(`{"type":"allowed_tools","allowed_tools":{"mode":"auto","tools":[{"type":"custom","custom":{"name":"run_sql"}}]}}`)
		}, true},
		// Not about tools: an ordinary 400, still eligible for failover.
		{"audio input part", func(r *models.ChatCompletionRequest) {
			r.Messages[1].Content = json.RawMessage(`[{"type":"input_audio","input_audio":{"data":"UklGRg==","format":"wav"}}]`)
		}, false},
		{"unknown content part", func(r *models.ChatCompletionRequest) {
			r.Messages[1].Content = json.RawMessage(`[{"type":"video_url","video_url":{"url":"https://example.invalid/v.mp4"}}]`)
		}, false},
		{"audio in an assistant turn", func(r *models.ChatCompletionRequest) {
			r.Messages[2].Content = json.RawMessage(`[{"type":"audio","audio":{"id":"audio_1"}}]`)
		}, false},
		{"image in a tool result", func(r *models.ChatCompletionRequest) {
			r.Messages[3].Content = json.RawMessage(`[{"type":"image_url","image_url":{"url":"data:image/png;base64,AAAA"}}]`)
		}, false},
	}
	for _, tc := range cases {
		for _, stream := range []bool{false, true} {
			t.Run(tc.name, func(t *testing.T) {
				req := toolTurnRequest("gpt-5.6-terra")
				tc.edit(req)
				_, apiErr := toResponsesRequest(req, stream)
				if apiErr == nil {
					t.Fatal("translated, want a 400")
				}
				if apiErr.Status != 400 || apiErr.Code != "unsupported_over_responses" {
					t.Errorf("got %d %q, want 400 unsupported_over_responses", apiErr.Status, apiErr.Code)
				}
				if apiErr.IsToolRefusal() != tc.wantMarked || routing.IsGatewayToolRefusal(apiErr) != tc.wantMarked {
					t.Errorf("marked = %v / routing = %v, want %v", apiErr.IsToolRefusal(), routing.IsGatewayToolRefusal(apiErr), tc.wantMarked)
				}
			})
		}
	}
}

// A tool refusal never names the type, key or mode the caller wrote: the
// gateway logs the error (its Error text) although no upstream call was made.
// The code and the remedy stay.
func TestResponsesToolRefusalsDoNotEchoCallerText(t *testing.T) {
	const marker = "zq9-private-integration-7f3"
	typed, keyed := models.Tool{}, models.Tool{}
	if err := json.Unmarshal([]byte(`{"type":"`+marker+`","`+marker+`":{"name":"run_sql"}}`), &typed); err != nil {
		t.Fatal(err)
	}
	if err := json.Unmarshal([]byte(`{"`+marker+`":{}}`), &keyed); err != nil {
		t.Fatal(err)
	}
	cases := []struct {
		name string
		edit func(*models.ChatCompletionRequest)
	}{
		{"tool type", func(r *models.ChatCompletionRequest) { r.Tools = append(r.Tools, typed) }},
		{"tool key without a type", func(r *models.ChatCompletionRequest) { r.Tools = append(r.Tools, keyed) }},
		{"tool call type", func(r *models.ChatCompletionRequest) { r.Messages[2].ToolCalls[0].Type = marker }},
		{"tool_choice mode", func(r *models.ChatCompletionRequest) { r.ToolChoice = json.RawMessage(`"` + marker + `"`) }},
		{"tool_choice type", func(r *models.ChatCompletionRequest) { r.ToolChoice = json.RawMessage(`{"type":"` + marker + `"}`) }},
		{"allowed_tools entry type", func(r *models.ChatCompletionRequest) {
			r.ToolChoice = json.RawMessage(`{"type":"allowed_tools","allowed_tools":{"mode":"auto","tools":[{"type":"` + marker + `","name":"run_sql"}]}}`)
		}},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			req := toolTurnRequest("gpt-5.6-terra")
			tc.edit(req)
			_, apiErr := toResponsesRequest(req, false)
			if apiErr == nil || !apiErr.IsToolRefusal() || apiErr.Code != "unsupported_over_responses" {
				t.Fatalf("got %v, want a marked unsupported_over_responses refusal", apiErr)
			}
			if strings.Contains(apiErr.Message, marker) || strings.Contains(apiErr.Error(), marker) {
				t.Errorf("refusal echoes the caller's text: %q", apiErr.Message)
			}
		})
	}
}
