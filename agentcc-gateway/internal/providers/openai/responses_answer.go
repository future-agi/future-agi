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
	Type      string
	ID        string
	CallID    string
	Name      string
	Arguments string // of a function, or the free text for a custom tool
	Content   []responsesAnswerPart
}

type responsesAnswerPart struct {
	Type string `json:"type"`
	Text string `json:"text"`
}

// UnmarshalJSON reads what the output checks read: a message and the calls of the
// caller's tools. An item of another type can have the same fields in another form, as a
// tool_search_call has its arguments, and does not make the output unreadable.
func (i *responsesItem) UnmarshalJSON(data []byte) error {
	var item struct {
		Type string `json:"type"`
		ID   string `json:"id"`
	}
	if err := json.Unmarshal(data, &item); err != nil {
		return err
	}
	*i = responsesItem{Type: item.Type, ID: item.ID}
	switch item.Type {
	case "message":
		var message struct {
			Content []responsesAnswerPart `json:"content"`
		}
		err := json.Unmarshal(data, &message)
		i.Content = message.Content
		return err
	case "function_call", "custom_tool_call":
		var call struct {
			CallID    string          `json:"call_id"`
			Name      string          `json:"name"`
			Arguments json.RawMessage `json:"arguments"`
			Input     json.RawMessage `json:"input"`
		}
		err := json.Unmarshal(data, &call)
		i.CallID, i.Name, i.Arguments = call.CallID, call.Name, ResponsesText(call.Arguments)
		if item.Type == "custom_tool_call" {
			i.Arguments = ResponsesText(call.Input)
		}
		return err
	}
	return nil
}

// ResponsesText is a text of the Responses API. A server that sends another value where a
// text belongs, such as an object for a call's arguments, has that value as the text.
func ResponsesText(raw json.RawMessage) string {
	var text string
	if len(raw) == 0 || json.Unmarshal(raw, &text) == nil {
		return text
	}
	return string(raw)
}

// ResponsesCall is a call that an answer of the Responses API makes, of a function or of
// a custom tool, as the output checks read it: with a custom tool's text as arguments.
type ResponsesCall struct {
	Place  int // of its item in the output of a whole response
	ItemID string
	models.ToolCall
}

func (i responsesItem) call() (ResponsesCall, bool) {
	if i.Type != "function_call" && i.Type != "custom_tool_call" {
		return ResponsesCall{}, false
	}
	return ResponsesCall{ItemID: i.ID, ToolCall: models.ToolCall{ID: i.CallID, Type: "function",
		Function: models.FunctionCall{Name: i.Name, Arguments: i.Arguments}}}, true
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

// ResponsesOutput is the text of every output_text part of a response object, joined, and
// its calls, as the last event of a stream has them. No response has neither.
func ResponsesOutput(response json.RawMessage) (text string, calls []ResponsesCall, err error) {
	if len(response) == 0 {
		return "", nil, nil
	}
	var resp responsesOutput
	if err := json.Unmarshal(response, &resp); err != nil {
		return "", nil, err
	}
	return resp.text(), resp.calls(), nil
}

func (r *responsesOutput) calls() (calls []ResponsesCall) {
	for place, item := range r.Output {
		if call, ok := item.call(); ok {
			call.Place = place
			calls = append(calls, call)
		}
	}
	return calls
}

// ResponsesAnswer reads a Responses API response body, which /v1/responses
// relays as the provider sent it, into the canonical response the output
// checks read: one choice holding the text of every output_text part of its
// message items, joined, and its calls of functions and custom tools as tool calls. The
// relayed body itself is not changed.
func ResponsesAnswer(body []byte) (*models.ChatCompletionResponse, error) {
	var resp responsesOutput
	if err := json.Unmarshal(body, &resp); err != nil {
		return nil, err
	}
	return resp.answer(), nil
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
