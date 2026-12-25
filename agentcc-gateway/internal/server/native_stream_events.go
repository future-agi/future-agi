package server

import (
	"cmp"
	"encoding/json"
	"hash/maphash"
	"strconv"
	"strings"

	"github.com/futureagi/agentcc-gateway/internal/models"
	anthropicprov "github.com/futureagi/agentcc-gateway/internal/providers/anthropic"
	geminiprov "github.com/futureagi/agentcc-gateway/internal/providers/gemini"
	"github.com/futureagi/agentcc-gateway/internal/providers/openai"
)

// nativeEvents reads the events of one stream of a provider's own API into a capture.
type nativeEvents interface {
	// read reports whether data is JSON in the form of these events.
	read(data []byte) bool
	// end is called once, when the stream has ended, however it ended.
	end()
}

// nativeAnswer puts what the events say into the capture. Each call gets a number of its
// own: a provider can use one again, or send parts of a call that it never announced, and
// neither may come into another call. A call without a start has no name, and a rule that
// goes by the name refuses it.
type nativeAnswer struct {
	out   *streamCapture
	calls int
}

func (a *nativeAnswer) text(choice int, text string) {
	if text != "" {
		a.out.observe(models.StreamChunk{Choices: []models.StreamChoice{{Index: choice, Delta: models.Delta{Content: &text}}}})
	}
}

func (a *nativeAnswer) finish(choice int, reason string) {
	a.out.observe(models.StreamChunk{Choices: []models.StreamChoice{{Index: choice, FinishReason: &reason}}})
}

// start begins a call, with the arguments that its start has, and returns its number.
func (a *nativeAnswer) start(choice int, call models.ToolCall) (number int) {
	number = a.calls
	a.calls++
	a.add(choice, number, call)
	return number
}

// add is more of the call with this number.
func (a *nativeAnswer) add(choice, number int, call models.ToolCall) {
	a.out.observe(models.StreamChunk{Choices: []models.StreamChoice{{Index: choice, Delta: models.Delta{ToolCalls: []models.ToolCallDelta{{
		Index: number, ID: call.ID, Type: call.Type, Function: &models.FunctionCallDelta{Name: call.Function.Name, Arguments: call.Function.Arguments},
	}}}}}})
}

func functionCall(id, name, arguments string) models.ToolCall {
	return models.ToolCall{ID: id, Type: "function", Function: models.FunctionCall{Name: name, Arguments: arguments}}
}

func argumentsOnly(arguments string) models.ToolCall {
	return models.ToolCall{Function: models.FunctionCall{Arguments: arguments}}
}

// ── Messages API ───────────────────────────────────────────────────────────

// anthropicEvents reads each text delta, the start and the parts of each tool call, and
// the message's stop reason. Thinking deltas are not read, as on a chat stream, nor are
// the tools that the provider runs itself, as in an answer that is not streamed.
type anthropicEvents struct {
	nativeAnswer
	blocks map[int]int // the number of the call in each block, or notACall
}

// notACall is a block that is no call of the caller's tool.
const notACall = -1

func newAnthropicEvents(out *streamCapture) nativeEvents {
	return &anthropicEvents{nativeAnswer: nativeAnswer{out: out}, blocks: map[int]int{}}
}

func (e *anthropicEvents) end() {}

func (e *anthropicEvents) read(data []byte) bool {
	var ev struct {
		Type         string `json:"type"`
		Index        int    `json:"index"`
		ContentBlock struct {
			Type  string          `json:"type"`
			ID    string          `json:"id"`
			Name  string          `json:"name"`
			Input json.RawMessage `json:"input"`
			Text  string          `json:"text"`
		} `json:"content_block"`
		Delta struct {
			Type        string `json:"type"`
			Text        string `json:"text"`
			PartialJSON string `json:"partial_json"`
			StopReason  string `json:"stop_reason"`
		} `json:"delta"`
	}
	if json.Unmarshal(data, &ev) != nil {
		return false
	}
	switch {
	case ev.Type == "message_delta" && ev.Delta.StopReason != "":
		e.finish(0, anthropicprov.FinishReason(ev.Delta.StopReason))
	case e.out.truncated: // nothing more is kept
	case ev.Type == "content_block_start" && ev.ContentBlock.Type == "tool_use":
		input := string(ev.ContentBlock.Input)
		if input == "{}" || input == "null" {
			input = "" // its parts follow
		}
		e.blocks[ev.Index] = e.start(0, functionCall(ev.ContentBlock.ID, ev.ContentBlock.Name, input))
	case ev.Type == "content_block_start":
		e.blocks[ev.Index] = notACall
		if ev.ContentBlock.Type == "text" {
			e.text(0, ev.ContentBlock.Text) // none from Anthropic: its parts follow
		}
	case ev.Type == "content_block_delta" && ev.Delta.Type == "input_json_delta" && ev.Delta.PartialJSON != "":
		number, begun := e.blocks[ev.Index]
		if !begun {
			number = e.start(0, models.ToolCall{})
			e.blocks[ev.Index] = number
		}
		if number != notACall {
			e.add(0, number, argumentsOnly(ev.Delta.PartialJSON))
		}
	case ev.Type == "content_block_delta" && ev.Delta.Type == "text_delta":
		e.text(0, ev.Delta.Text)
	}
	return true
}

// ── Gemini API ─────────────────────────────────────────────────────────────

// genaiEvents reads each candidate's text and calls, at the candidate's own index, and
// its finish reason. Thought summaries are kept out of the text, as a chat answer keeps
// them out of its content.
type genaiEvents struct {
	nativeAnswer
	open map[int]*genaiCall // the call of each candidate whose arguments still come
	made map[int]bool       // the candidates that made a call
}

func newGenAIEvents(out *streamCapture) nativeEvents {
	return &genaiEvents{nativeAnswer: nativeAnswer{out: out}, open: map[int]*genaiCall{}, made: map[int]bool{}}
}

func (e *genaiEvents) end() {
	for choice := range e.open {
		e.closeCall(choice)
	}
}

func (e *genaiEvents) read(data []byte) bool {
	var ev struct {
		Candidates []struct {
			Index   *int `json:"index"`
			Content struct {
				Parts []struct {
					Text         string         `json:"text"`
					Thought      bool           `json:"thought"`
					FunctionCall *genaiCallPart `json:"functionCall"`
					ProtoCall    *genaiCallPart `json:"function_call"` // as some clients read it too
				} `json:"parts"`
			} `json:"content"`
			FinishReason string `json:"finishReason"`
		} `json:"candidates"`
	}
	if json.Unmarshal(data, &ev) != nil {
		return false
	}
	for i, candidate := range ev.Candidates {
		choice := i
		if candidate.Index != nil {
			choice = *candidate.Index
		}
		var text strings.Builder
		for _, part := range candidate.Content.Parts {
			if !part.Thought {
				text.WriteString(part.Text)
			}
			if call := cmp.Or(part.FunctionCall, part.ProtoCall); call != nil && !e.out.truncated {
				e.readCall(choice, call)
			}
		}
		e.text(choice, text.String())
		if candidate.FinishReason != "" {
			e.closeCall(choice)
			reason := geminiprov.FinishReason(candidate.FinishReason)
			if reason == "stop" && e.made[choice] {
				reason = "tool_calls" // as in an answer that is not streamed
			}
			e.finish(choice, reason)
		}
	}
	return true
}

// genaiCallPart is a call, whole or a part of it. Gemini sends a call whole unless the
// request asks for its arguments in parts: then willContinue says that more follows, and
// each part of the arguments names its place in them.
type genaiCallPart struct {
	ID           string          `json:"id"`
	Name         string          `json:"name"`
	Args         json.RawMessage `json:"args"`
	WillContinue bool            `json:"willContinue"`
	PartialArgs  []struct {
		JSONPath    string          `json:"jsonPath"`
		StringValue *string         `json:"stringValue"`
		NumberValue json.RawMessage `json:"numberValue"`
		BoolValue   json.RawMessage `json:"boolValue"`
	} `json:"partialArgs"`
}

// genaiCall is a call whose arguments are put together.
type genaiCall struct {
	id, name string
	args     json.RawMessage
	parts    any // the arguments from the parts
	size     int
}

func (e *genaiEvents) readCall(choice int, part *genaiCallPart) {
	hasArgs := len(part.Args) > 0 && string(part.Args) != "null"
	call, name := e.open[choice], part.Name
	if call != nil && name == "" && part.ID == "" {
		name = call.name
	}
	if call == nil || name != call.name || part.ID != "" && part.ID != call.id || hasArgs && call.size > 0 {
		e.closeCall(choice)
		call = &genaiCall{id: part.ID, name: name}
		e.open[choice] = call
	}
	if hasArgs {
		call.args, call.size = part.Args, len(part.Args)
	}
	for _, p := range part.PartialArgs {
		value := p.NumberValue
		if value == nil {
			value = p.BoolValue
		}
		call.size += len(p.JSONPath) + len(value)
		if p.StringValue != nil {
			call.size += len(*p.StringValue)
		}
		if call.size > e.out.maxBytes()-e.out.size || !call.put(argumentPath(p.JSONPath), p.StringValue, value) {
			e.out.truncated = true
			delete(e.open, choice)
			return
		}
	}
	if !part.WillContinue {
		e.closeCall(choice)
	}
}

// closeCall gives the open call of a candidate to the capture, as far as it came.
func (e *genaiEvents) closeCall(choice int) {
	call := e.open[choice]
	if call == nil {
		return
	}
	delete(e.open, choice)
	e.made[choice] = true
	if call.parts != nil {
		call.args, _ = json.Marshal(call.parts)
	}
	e.start(choice, functionCall(call.id, call.name, string(call.args)))
}

// argumentPath is the keys and the places in lists that a JSON path names, such as
// $.stops[0].city. One in another form, or a very long one, counts as one key.
func argumentPath(path string) []any {
	var keys []any
	for rest := strings.TrimPrefix(path, "$"); rest != ""; {
		if inner, ok := strings.CutPrefix(rest, "["); ok {
			key, after, closed := strings.Cut(inner, "]")
			if !closed {
				return []any{path}
			}
			if place, err := strconv.Atoi(key); err == nil && place >= 0 {
				keys = append(keys, place)
			} else {
				keys = append(keys, strings.Trim(key, `'"`))
			}
			rest = after
			continue
		}
		rest = strings.TrimPrefix(rest, ".")
		end := strings.IndexAny(rest, ".[")
		if end < 0 {
			end = len(rest)
		}
		keys = append(keys, rest[:end])
		rest = rest[end:]
	}
	if len(keys) == 0 || len(keys) > 32 {
		return []any{path}
	}
	return keys
}

// argumentText is a text of the arguments, which can come in parts.
type argumentText struct{ strings.Builder }

func (t *argumentText) MarshalJSON() ([]byte, error) { return json.Marshal(t.String()) }

// put adds a value to the arguments, or more of a text. ok is false when another value
// is there already.
func (c *genaiCall) put(path []any, text *string, value json.RawMessage) (ok bool) {
	if c.parts == nil {
		begun := map[string]any{}
		var whole map[string]json.RawMessage
		if len(c.args) > 0 && json.Unmarshal(c.args, &whole) != nil {
			return false
		}
		for key, value := range whole {
			begun[key] = value
		}
		c.parts = begun
	}
	c.parts, ok = putArgument(c.parts, path, text, value)
	return ok
}

func putArgument(at any, path []any, text *string, value json.RawMessage) (_ any, ok bool) {
	if len(path) == 0 {
		old, isText := at.(*argumentText)
		switch {
		case text == nil && value == nil: // only the place so far
			return at, true
		case at == nil && text == nil:
			return value, true
		case at == nil:
			old, isText = &argumentText{}, true
		}
		if !isText || text == nil {
			return at, false
		}
		old.WriteString(*text)
		return old, true
	}
	if place, isPlace := path[0].(int); isPlace {
		list, isList := at.([]any)
		if at != nil && !isList {
			return at, false
		}
		if place = min(place, len(list)); place == len(list) {
			list = append(list, nil)
		}
		list[place], ok = putArgument(list[place], path[1:], text, value)
		return list, ok
	}
	object, isObject := at.(map[string]any)
	if at != nil && !isObject {
		return at, false
	}
	if object == nil {
		object = map[string]any{}
	}
	key := path[0].(string)
	object[key], ok = putArgument(object[key], path[1:], text, value)
	return object, ok
}

// ── Responses API ──────────────────────────────────────────────────────────

// responsesEvents reads each output_text delta, the start and the parts of each call, and
// the finish. The events that say that a call is done, and the last event, have the call
// once more: what they have and the parts did not is read too, and so is the text of a
// last event that no delta sent. Refusal and reasoning deltas are not read, nor are the
// tools that the provider runs itself.
type responsesEvents struct {
	nativeAnswer
	sawText bool
	items   map[responsesItemKey]*responsesCall
}

// responsesItemKey names an output item: by its place, by its id, or by both. Compatible
// servers leave out one, or give every item the same.
type responsesItemKey struct {
	place int // noPlace without one
	id    string
}

const noPlace = -1

// responsesCall is a call that was read. Its arguments are in the capture; here is what
// tells whether an event says more.
type responsesCall struct {
	number int
	name   string
	length int
	sum    maphash.Hash
}

func newResponsesEvents(out *streamCapture) nativeEvents {
	return &responsesEvents{nativeAnswer: nativeAnswer{out: out}, items: map[responsesItemKey]*responsesCall{}}
}

func (e *responsesEvents) end() {}

func (e *responsesEvents) read(data []byte) bool {
	var ev struct {
		Type      string          `json:"type"`
		Place     *int            `json:"output_index"`
		ItemID    string          `json:"item_id"`
		Delta     json.RawMessage `json:"delta"`
		Name      string          `json:"name"`
		Arguments json.RawMessage `json:"arguments"`
		Input     json.RawMessage `json:"input"`
		Command   json.RawMessage `json:"command"`
		Item      json.RawMessage `json:"item"`
		Response  json.RawMessage `json:"response"`
	}
	if json.Unmarshal(data, &ev) != nil {
		return false
	}
	key := responsesItemKey{place: noPlace, id: ev.ItemID}
	if ev.Place != nil && *ev.Place >= 0 {
		key.place = *ev.Place
	}
	switch ev.Type {
	case "response.output_text.delta":
		text := openai.ResponsesText(ev.Delta)
		e.sawText = e.sawText || text != ""
		e.text(0, text)
	case "response.output_item.added", "response.output_item.done":
		call, ok := openai.ResponsesCallOf(ev.Item)
		if !ok || e.out.truncated {
			break
		}
		if key.id = call.ItemID; ev.Type == "response.output_item.added" && !e.unnamed(key) {
			e.begin(key, call.ToolCall)
			break
		}
		e.whole(key, call.ToolCall)
	case "response.function_call_arguments.delta", "response.custom_tool_call_input.delta",
		"response.shell_call_command.added", "response.shell_call_command.delta":
		if part := openai.ResponsesText(ev.Delta) + openai.ResponsesText(ev.Command); part != "" && !e.out.truncated {
			e.part(key, part)
		}
	case "response.function_call_arguments.done", "response.custom_tool_call_input.done",
		"response.shell_call_command.done":
		if !e.out.truncated {
			arguments := openai.ResponsesText(ev.Arguments) + openai.ResponsesText(ev.Input) + openai.ResponsesText(ev.Command)
			e.whole(key, models.ToolCall{Function: models.FunctionCall{Name: ev.Name, Arguments: arguments}})
		}
	case "response.completed", "response.incomplete", "response.failed":
		text, calls, err := openai.ResponsesOutput(ev.Response)
		if err != nil {
			e.out.truncated = true // the client gets an output that nobody read
			break
		}
		if !e.sawText {
			e.text(0, text)
		}
		for _, call := range calls {
			if !e.out.truncated {
				e.whole(responsesItemKey{call.Place, call.ItemID}, call.ToolCall)
			}
		}
		switch {
		case ev.Type == "response.incomplete":
			e.finish(0, "length")
		case ev.Type == "response.failed": // no answer that ended
		case e.calls > 0:
			e.finish(0, "tool_calls") // as in an answer that is not streamed
		default:
			e.finish(0, "stop")
		}
	}
	return true
}

// find returns the call that an event is about, or nil: the one with this place and id,
// else the latest with the place, else the latest with the id.
func (e *responsesEvents) find(key responsesItemKey) *responsesCall {
	if call := e.items[key]; call != nil {
		return call
	}
	if key.place != noPlace {
		if call := e.items[responsesItemKey{place: key.place}]; call != nil {
			return call
		}
	}
	if key.id != "" {
		return e.items[responsesItemKey{place: noPlace, id: key.id}]
	}
	return nil
}

// unnamed reports whether the call of key began with a part, before its announcement.
func (e *responsesEvents) unnamed(key responsesItemKey) bool {
	call := e.find(key)
	return call != nil && call.name == ""
}

func (e *responsesEvents) begin(key responsesItemKey, call models.ToolCall) *responsesCall {
	begun := &responsesCall{number: e.start(0, call), name: call.Function.Name}
	begun.read(call.Function.Arguments)
	e.items[key] = begun
	if key.place != noPlace {
		e.items[responsesItemKey{place: key.place}] = begun
	}
	if key.id != "" {
		e.items[responsesItemKey{place: noPlace, id: key.id}] = begun
	}
	return begun
}

func (c *responsesCall) read(arguments string) {
	c.length += len(arguments)
	c.sum.WriteString(arguments)
}

func (e *responsesEvents) part(key responsesItemKey, arguments string) {
	call := e.find(key)
	if call == nil {
		call = e.begin(key, models.ToolCall{})
	}
	call.read(arguments)
	e.add(0, call.number, argumentsOnly(arguments))
}

// whole reads a call as an event has it once it is done. What the call lacks so far is
// added to it. When the event says something else, that is a call of its own: the client
// gets both.
func (e *responsesEvents) whole(key responsesItemKey, call models.ToolCall) {
	known, name, arguments := e.find(key), call.Function.Name, call.Function.Arguments
	if known == nil || name != "" && known.name != "" && name != known.name {
		e.begin(key, call)
		return
	}
	if known.name == "" && name != "" {
		known.name = name
		e.add(0, known.number, functionCall(call.ID, name, ""))
	}
	switch {
	case arguments == "":
	case len(arguments) >= known.length && maphash.String(known.sum.Seed(), arguments[:known.length]) == known.sum.Sum64():
		if rest := arguments[known.length:]; rest != "" {
			known.read(rest)
			e.add(0, known.number, argumentsOnly(rest))
		}
	default:
		call.Function.Name = known.name
		e.begin(key, call)
	}
}
