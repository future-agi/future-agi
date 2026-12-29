package openai

import (
	"cmp"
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
	// callersOwn says that the item is a call that the caller's program carries out
	// (callersTools), local that the item says so itself, and providersShell that it is a
	// shell call that the provider runs.
	callersOwn, local, providersShell bool
	Content                           []responsesAnswerPart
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
	if name := callersTools[item.Type]; name != "" {
		return i.callersCall(name, data)
	}
	return nil
}

// callersTools are the items that ask the caller's own program to do something, other
// than a function and a custom tool, with the name of the tool as the checks on a request
// read it. An item of a tool that the provider runs is not here.
var callersTools = map[string]string{
	"local_shell_call": "local_shell", "shell_call": "shell", "apply_patch_call": "apply_patch", "computer_call": "computer",
	"tool_search_call": "tool_search", "mcp_approval_request": "mcp",
}

// callersCall reads such an item: what it asks for are the arguments.
func (i *responsesItem) callersCall(name string, data []byte) error {
	var item struct {
		CallID      string          `json:"call_id"`
		Name        string          `json:"name"`
		Execution   string          `json:"execution"`
		Environment json.RawMessage `json:"environment"`
		Action      json.RawMessage `json:"action"`
		Actions     json.RawMessage `json:"actions"`
		Operation   json.RawMessage `json:"operation"`
		Arguments   json.RawMessage `json:"arguments"`
	}
	if err := json.Unmarshal(data, &item); err != nil {
		return err
	}
	var environment struct {
		Type string `json:"type"`
	}
	_ = json.Unmarshal(item.Environment, &environment) // null for most items
	i.providersShell = name == "shell" && environment.Type != "" && environment.Type != "local"
	if i.providersShell || name == "tool_search" && item.Execution != "client" {
		return nil // the provider runs it
	}
	i.local = environment.Type != ""
	i.callersOwn, i.CallID, i.Name = true, cmp.Or(item.CallID, i.ID), name
	if i.Type == "mcp_approval_request" {
		i.Name = item.Name // of the tool that is to be approved
	}
	var asks []string
	for _, field := range []json.RawMessage{item.Action, item.Actions, item.Operation, item.Arguments} {
		if text := ResponsesText(field); text != "" {
			asks = append(asks, text)
		}
	}
	if i.Arguments = strings.Join(asks, ","); len(asks) > 1 {
		i.Arguments = "[" + i.Arguments + "]"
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

// ResponsesCall is a call that an answer of the Responses API makes, of a function, a
// custom tool or another tool that the caller's program runs (callersTools), as the output
// checks read it: with a custom tool's text as arguments.
type ResponsesCall struct {
	Place  int // of its item in the output of a whole response
	ItemID string
	// Asks says that the arguments are a value of the item (callersTools). A stream has it
	// whole when the item is done. Until then events of their own have the commands of a
	// shell call and the diff of a patch in parts, each as plain text: PartsOf is the field
	// that they belong to, "commands" or "diff", and empty for the other tools.
	Asks    bool
	PartsOf string
	// Local says that the item of a shell call names the caller's machine. One that names
	// none is the caller's too, as long as a later item does not say something else.
	Local bool
	models.ToolCall
}

// partsOf is ResponsesCall.PartsOf for each type of item that has such parts.
var partsOf = map[string]string{"shell_call": "commands", "apply_patch_call": "diff"}

func (i responsesItem) call() (ResponsesCall, bool) {
	kind := "function"
	switch {
	case i.Type == "custom_tool_call":
		kind = models.ToolTypeCustom
	case i.Type != "function_call" && !i.callersOwn:
		return ResponsesCall{}, false
	}
	return ResponsesCall{ItemID: i.ID, Asks: i.callersOwn, PartsOf: partsOf[i.Type], Local: i.local, ToolCall: models.ToolCall{ID: i.CallID, Type: kind,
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

// ResponsesProvidersShell reports whether an output item is a shell call that the provider
// runs, and its id. A stream has the parts of its commands in the same events as those of
// a call for the caller, and only this item tells whose they are.
func ResponsesProvidersShell(item json.RawMessage) (id string, ok bool) {
	var i responsesItem
	if json.Unmarshal(item, &i) != nil {
		return "", false
	}
	return i.ID, i.providersShell
}

// ResponsesOutput is the text of each message of a response object that has one, and its
// calls, as the last event of a stream has them. No response has neither.
func ResponsesOutput(response json.RawMessage) (texts []string, calls []ResponsesCall, err error) {
	if len(response) == 0 {
		return nil, nil, nil
	}
	var resp responsesOutput
	if err := json.Unmarshal(response, &resp); err != nil {
		return nil, nil, err
	}
	return resp.texts(), resp.calls(), nil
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
// message items, joined, and the calls that are for the caller to carry out as tool calls. With
// more than one message the choice has their texts too (models.Choice.MessageTexts). The
// relayed body itself is not changed.
func ResponsesAnswer(body []byte) (*models.ChatCompletionResponse, error) {
	var resp responsesOutput
	if err := json.Unmarshal(body, &resp); err != nil {
		return nil, err
	}
	return resp.answer(), nil
}

// texts is the text of each message that has one: its output_text parts, joined.
func (r *responsesOutput) texts() (texts []string) {
	for _, item := range r.Output {
		if item.Type != "message" {
			continue
		}
		var text strings.Builder
		for _, part := range item.Content {
			if part.Type == "output_text" {
				text.WriteString(part.Text)
			}
		}
		if text.Len() > 0 {
			texts = append(texts, text.String())
		}
	}
	return texts
}

func (r *responsesOutput) answer() *models.ChatCompletionResponse {
	msg, texts := models.Message{Role: "assistant"}, r.texts()
	if len(texts) > 0 {
		content, _ := json.Marshal(strings.Join(texts, ""))
		msg.Content = content
	}
	if len(texts) == 1 {
		texts = nil // the content has it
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
		Choices: []models.Choice{{Index: 0, Message: msg, FinishReason: finish, MessageTexts: texts}},
	}
}
