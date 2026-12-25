package openai

import (
	"encoding/json"
	"strings"

	"github.com/futureagi/agentcc-gateway/internal/models"
)

// responsesOutput is the part of a Responses API response that holds the
// model's answer: its output items, and its status.
type responsesOutput struct {
	Status string          `json:"status"`
	Output []responsesItem `json:"output"`
}

type responsesItem struct {
	Type      string          `json:"type"`
	ID        string          `json:"id"`
	CallID    string          `json:"call_id"`
	Name      string          `json:"name"`
	Arguments string          `json:"arguments"`
	Input     json.RawMessage `json:"input"` // the free text for a custom tool
	Content   []struct {
		Type string `json:"type"`
		Text string `json:"text"`
	} `json:"content"`
}

// ResponsesCall is a call that an answer of the Responses API makes, of a function or of
// a custom tool, as the output checks read it: with a custom tool's text as arguments.
type ResponsesCall struct {
	ItemID string
	models.ToolCall
}

func (i responsesItem) call() (ResponsesCall, bool) {
	arguments := i.Arguments
	switch i.Type {
	case "function_call":
	case "custom_tool_call":
		if json.Unmarshal(i.Input, &arguments) != nil {
			arguments = string(i.Input)
		}
	default:
		return ResponsesCall{}, false
	}
	return ResponsesCall{ItemID: i.ID, ToolCall: models.ToolCall{ID: i.CallID, Type: "function",
		Function: models.FunctionCall{Name: i.Name, Arguments: arguments}}}, true
}

// ResponsesCallOf is the call of an output item, as a stream announces it; ok is false
// for an item of another kind.
func ResponsesCallOf(item json.RawMessage) (call ResponsesCall, ok bool) {
	var i responsesItem
	if json.Unmarshal(item, &i) != nil {
		return ResponsesCall{}, false
	}
	return i.call()
}

// ResponsesCallsOf is the calls of a response object, as a stream's last event has it.
func ResponsesCallsOf(response json.RawMessage) []ResponsesCall {
	var resp responsesOutput
	if json.Unmarshal(response, &resp) != nil {
		return nil
	}
	return resp.calls()
}

func (r *responsesOutput) calls() (calls []ResponsesCall) {
	for _, item := range r.Output {
		if call, ok := item.call(); ok {
			calls = append(calls, call)
		}
	}
	return calls
}

// ResponsesAnswer reads a Responses API response body, which /v1/responses
// relays as the provider sent it, into the canonical response the output
// checks read: one choice holding the text of every output_text part of its
// message items, joined, and its calls of functions and custom tools as tool calls. The relayed
// body itself is not changed.
func ResponsesAnswer(body []byte) (*models.ChatCompletionResponse, error) {
	var resp responsesOutput
	if err := json.Unmarshal(body, &resp); err != nil {
		return nil, err
	}
	return resp.answer(), nil
}

// ResponsesStreamAnswerText is the text of every output_text part of a
// response object, as a Responses stream's response.completed event carries
// it, joined.
func ResponsesStreamAnswerText(response json.RawMessage) string {
	var resp responsesOutput
	if json.Unmarshal(response, &resp) != nil {
		return ""
	}
	return resp.text()
}

func (r *responsesOutput) text() string {
	var text strings.Builder
	for _, item := range r.Output {
		if item.Type != "message" {
			continue
		}
		for _, part := range item.Content {
			if part.Type == "output_text" {
				text.WriteString(part.Text)
			}
		}
	}
	return text.String()
}

func (r *responsesOutput) answer() *models.ChatCompletionResponse {
	msg := models.Message{Role: "assistant"}
	if text := r.text(); text != "" {
		content, _ := json.Marshal(text)
		msg.Content = content
	}
	for _, call := range r.calls() {
		msg.ToolCalls = append(msg.ToolCalls, call.ToolCall)
	}
	finish := "stop"
	switch {
	case len(msg.ToolCalls) > 0:
		finish = "tool_calls"
	case r.Status == "incomplete":
		finish = "length"
	}
	return &models.ChatCompletionResponse{
		Object:  "chat.completion",
		Choices: []models.Choice{{Index: 0, Message: msg, FinishReason: finish}},
	}
}
