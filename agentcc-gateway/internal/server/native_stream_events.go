package server

import (
	"bytes"
	"cmp"
	"encoding/json"
	"hash/maphash"
	"io"
	"maps"
	"slices"
	"strconv"
	"strings"

	"github.com/futureagi/agentcc-gateway/internal/answer"
	"github.com/futureagi/agentcc-gateway/internal/models"
	anthropicprov "github.com/futureagi/agentcc-gateway/internal/providers/anthropic"
	geminiprov "github.com/futureagi/agentcc-gateway/internal/providers/gemini"
	"github.com/futureagi/agentcc-gateway/internal/providers/openai"
)

// nativeEvents reads the events of one stream of a provider's own API into a capture.
type nativeEvents interface {
	// read reports whether data is JSON in the form of these events.
	read(data []byte) bool
	// unread takes what the client gets and read could not read: a line that is not of an
	// event stream, or the data of an event.
	unread(line []byte)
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

// unread does nothing here. genaiEvents has its own.
func (a *nativeAnswer) unread([]byte) {}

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
		Index: number, ID: call.ID, Type: call.Type, Custom: call.IsCustom(), Function: &models.FunctionCallDelta{Name: call.Function.Name, Arguments: call.Function.Arguments},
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
// them out of its content. A server can also send its answer as one JSON array, or
// another JSON text, in place of events. That is read as a whole at the end.
type genaiEvents struct {
	nativeAnswer
	open     map[int]*genaiCall // the call of each candidate whose arguments still come
	made     map[int]bool       // the candidates that made a call
	rest     []byte             // what came in no event that could be read
	finished bool               // a finish reason came
}

func newGenAIEvents(out *streamCapture) nativeEvents {
	return &genaiEvents{nativeAnswer: nativeAnswer{out: out}, open: map[int]*genaiCall{}, made: map[int]bool{}}
}

func (e *genaiEvents) unread(line []byte) {
	line = bytes.TrimSpace(line)
	if len(line) == 0 || string(line) == "[DONE]" || e.out.truncated {
		return
	}
	if len(e.rest)+len(line) > maxHeldStreamBytes {
		e.out.truncated, e.rest = true, nil
		return
	}
	e.rest = append(append(e.rest, line...), '\n')
}

func (e *genaiEvents) end() {
	// Beside an answer that finished in its events, the rest is nothing that a client
	// reads.
	if finished := e.finished; !e.readRest() && !finished {
		e.out.truncated = true
	}
	for choice := range e.open {
		e.closeCall(choice)
	}
}

// readRest reports whether the rest is JSON in the form of the events, or of lists of
// them.
func (e *genaiEvents) readRest() bool {
	if answer.Check(e.rest) != nil {
		return false
	}
	values := json.NewDecoder(bytes.NewReader(e.rest))
	for {
		var value json.RawMessage
		if err := values.Decode(&value); err != nil {
			return err == io.EOF
		}
		if !e.read(value) {
			return false
		}
	}
}

// read takes a chunk, or a list of chunks.
func (e *genaiEvents) read(data []byte) bool {
	if !bytes.HasPrefix(bytes.TrimSpace(data), []byte("[")) {
		return e.readChunk(data)
	}
	var chunks []json.RawMessage
	if json.Unmarshal(data, &chunks) != nil {
		return false
	}
	for _, chunk := range chunks {
		if !e.readChunk(chunk) {
			return false
		}
	}
	return true
}

func (e *genaiEvents) readChunk(data []byte) bool {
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
			e.finished = true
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
// tools that the provider runs itself. A call of another tool than a function waits for its
// whole item (responsesAsk).
type responsesEvents struct {
	nativeAnswer
	sawText bool
	items   map[responsesItemKey]*responsesCall
	asks    []*responsesCall // those that wait, and those that have waited
	waiting int              // how many wait
	kept    int              // bytes of what waits, beside those in the capture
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
	custom bool // a call of a custom tool
	name   string
	length int
	sum    maphash.Hash
	ask    *responsesAsk // while the call waits for its whole item; it has no number yet
	// providersShell says that it is no call at all, but a shell of the provider at this place.
	providersShell bool
	place          int
}

func newResponsesEvents(out *streamCapture) nativeEvents {
	return &responsesEvents{nativeAnswer: nativeAnswer{out: out}, items: map[responsesItemKey]*responsesCall{}}
}

func (e *responsesEvents) end() { e.giveAsks() }

func (e *responsesEvents) read(data []byte) bool {
	var ev struct {
		Type      string          `json:"type"`
		Place     json.RawMessage `json:"output_index"`
		ItemID    string          `json:"item_id"`
		Delta     json.RawMessage `json:"delta"`
		Name      string          `json:"name"`
		Arguments json.RawMessage `json:"arguments"`
		Input     json.RawMessage `json:"input"`
		Command   json.RawMessage `json:"command"`
		CommandAt json.RawMessage `json:"command_index"`
		Diff      json.RawMessage `json:"diff"`
		Item      json.RawMessage `json:"item"`
		Response  json.RawMessage `json:"response"`
	}
	if json.Unmarshal(data, &ev) != nil {
		return false
	}
	key := responsesItemKey{place: placeOf(ev.Place, noPlace), id: ev.ItemID}
	var kind string // of the call that the event is a part of
	if strings.HasPrefix(ev.Type, "response.custom_tool_call_input.") {
		kind = models.ToolTypeCustom
	}
	switch ev.Type {
	case "response.output_text.delta":
		text := openai.ResponsesText(ev.Delta)
		e.sawText = e.sawText || text != ""
		e.text(0, text)
		e.inMessage(key)
	case "response.output_item.added", "response.output_item.done":
		if e.out.truncated {
			break
		}
		if id, ok := openai.ResponsesProvidersShell(ev.Item); ok {
			key.id = id
			e.providersShell(key)
			break
		}
		call, ok := openai.ResponsesCallOf(ev.Item)
		if !ok {
			break
		}
		key.id = call.ItemID
		switch announced := ev.Type == "response.output_item.added" && !e.unnamed(key); {
		case announced && call.Asks:
			e.wait(key, call)
		case announced:
			e.begin(key, call.ToolCall)
		default:
			e.done(key, call)
		}
	case "response.function_call_arguments.delta", "response.custom_tool_call_input.delta":
		if part := openai.ResponsesText(ev.Delta); part != "" && !e.out.truncated {
			e.part(key, kind, part)
		}
	case "response.function_call_arguments.done", "response.custom_tool_call_input.done":
		if !e.out.truncated {
			arguments := openai.ResponsesText(ev.Arguments) + openai.ResponsesText(ev.Input)
			e.whole(key, models.ToolCall{Type: kind, Function: models.FunctionCall{Name: ev.Name, Arguments: arguments}})
		}
	case "response.shell_call_command.added", "response.shell_call_command.delta":
		e.askPart(key, "commands", placeOf(ev.CommandAt, 0), openai.ResponsesText(ev.Command)+openai.ResponsesText(ev.Delta), false)
	case "response.shell_call_command.done":
		e.askPart(key, "commands", placeOf(ev.CommandAt, 0), openai.ResponsesText(ev.Command), true)
	case "response.apply_patch_call_operation_diff.delta":
		e.askPart(key, "diff", 0, openai.ResponsesText(ev.Delta), false)
	case "response.apply_patch_call_operation_diff.done":
		e.askPart(key, "diff", 0, openai.ResponsesText(ev.Diff), true)
	case "response.completed", "response.incomplete", "response.failed":
		texts, calls, err := openai.ResponsesOutput(ev.Response)
		if err != nil {
			e.out.truncated = true // the client gets an output that nobody read
			break
		}
		if !e.sawText {
			e.text(0, strings.Join(texts, ""))
		}
		e.wholeMessages(texts)
		for _, call := range calls {
			if !e.out.truncated {
				e.done(responsesItemKey{call.Place, call.ItemID}, call)
			}
		}
		e.giveAsks()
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

// inMessage notes that the text that just came is of the message of key. The place alone
// tells messages apart where there is one: some servers give each event an id of its own.
func (e *responsesEvents) inMessage(key responsesItemKey) {
	if !e.out.hasText() {
		return
	}
	cc := e.out.choice(0)
	end, last := cc.content.Len(), len(cc.pieces)-1
	if key.place != noPlace {
		key.id = ""
	}
	if last >= 0 && (cc.pieces[last].end == end || cc.pieces[last].message == key) {
		cc.pieces[last].end = end
		return
	}
	if last >= 0 {
		e.keep(pieceOverhead)
	}
	cc.pieces = append(cc.pieces, messagePiece{message: key, end: end})
}

// wholeMessages takes the messages of the last event, which has the answer whole, for
// those of the deltas. Where the deltas sent another text, theirs stay.
func (e *responsesEvents) wholeMessages(texts []string) {
	if len(texts) == 0 {
		return
	}
	cc := e.out.choice(0)
	if len(texts) == 1 && len(cc.pieces) < 2 {
		return // one message is the text itself
	}
	if !cc.content.holds(strings.Join(texts, "")) {
		return
	}
	cc.pieces = nil
	end := 0
	for place, text := range texts {
		end += len(text)
		cc.pieces = append(cc.pieces, messagePiece{message: responsesItemKey{place: place}, end: end})
	}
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
	begun := &responsesCall{number: e.start(0, call), name: call.Function.Name, custom: call.IsCustom()}
	begun.read(call.Function.Arguments)
	e.keep(len(key.id)) // the capture counts the rest
	e.remember(key, begun)
	return begun
}

func (e *responsesEvents) remember(key responsesItemKey, call *responsesCall) {
	call.place = key.place
	e.items[key] = call
	if key.place != noPlace {
		e.items[responsesItemKey{place: key.place}] = call
	}
	if key.id == "" {
		return
	}
	// Commands that name the id alone are read when one of the shells with it waits.
	alone := responsesItemKey{place: noPlace, id: key.id}
	if known := e.items[alone]; !call.providersShell || known == nil || known.ask == nil || known.ask.PartsOf != "commands" {
		e.items[alone] = call
	}
}

func (c *responsesCall) read(arguments string) {
	c.length += len(arguments)
	c.sum.WriteString(arguments)
}

// more reads more of the arguments of call. Each part of a custom call says that it is one.
func (e *responsesEvents) more(call *responsesCall, arguments string) {
	call.read(arguments)
	part := argumentsOnly(arguments)
	if call.custom {
		part.Type = models.ToolTypeCustom
	}
	e.add(0, call.number, part)
}

func (e *responsesEvents) part(key responsesItemKey, kind, arguments string) {
	call := e.find(key)
	if call == nil || call.ask != nil || call.providersShell {
		call = e.begin(key, models.ToolCall{Type: kind})
	}
	e.more(call, arguments)
}

// whole reads a call as an event has it once it is done. What the call lacks so far is
// added to it. When the event says something else, that is a call of its own: the client
// gets both.
func (e *responsesEvents) whole(key responsesItemKey, call models.ToolCall) {
	known, name, arguments := e.find(key), call.Function.Name, call.Function.Arguments
	if known == nil || known.ask != nil || known.providersShell || name != "" && known.name != "" && name != known.name {
		e.begin(key, call)
		return
	}
	if known.name == "" && name != "" {
		known.name = name
		e.add(0, known.number, models.ToolCall{ID: call.ID, Type: call.Type, Function: models.FunctionCall{Name: name}})
	}
	switch {
	case arguments == "":
	case len(arguments) >= known.length && maphash.String(known.sum.Seed(), arguments[:known.length]) == known.sum.Sum64():
		if rest := arguments[known.length:]; rest != "" {
			e.more(known, rest)
		}
	default:
		call.Function.Name = known.name
		e.begin(key, call)
	}
}

// responsesAsk is a call of another tool than a function (openai.ResponsesCall.Asks) that a
// stream has announced and not yet sent whole. The parts that come are plain text and no
// parts of the item's JSON. So the call waits here, and the rules get one call: the item
// that is done, or what came of it when the stream ends before.
type responsesAsk struct {
	openai.ResponsesCall
	parts map[int]*askText // of each command, by its index; a patch has one text
	size  int
}

type askText struct {
	strings.Builder
	done bool // an event had all of it
}

// placeOf is the place of an item, or of a command in its call. A server that writes it as
// a text means the number.
func placeOf(raw json.RawMessage, without int) int {
	if place, err := strconv.Atoi(openai.ResponsesText(raw)); err == nil && place >= 0 {
		return place
	}
	return without
}

// What an item, a part of one and a further piece of the answer's text take here beside
// their texts, about.
const (
	itemOverhead  = 350
	partOverhead  = 100
	pieceOverhead = 50
)

// keep takes the room of n more bytes. An answer that has none left is one that nobody
// could read.
func (e *responsesEvents) keep(n int) {
	if e.kept += n; e.kept > e.out.maxBytes()-e.out.size {
		e.out.truncated = true
	}
}

func (e *responsesEvents) wait(key responsesItemKey, call openai.ResponsesCall) {
	ask := &responsesAsk{ResponsesCall: call, parts: map[int]*askText{},
		size: itemOverhead + len(call.ItemID) + len(call.ID) + len(call.Function.Name) + len(call.Function.Arguments)}
	waiting := &responsesCall{name: call.Function.Name, ask: ask}
	e.keep(ask.size)
	if e.waiting++; e.calls+e.waiting > e.out.maxTools() {
		e.out.truncated = true // as for as many calls of functions
	}
	e.asks = append(e.asks, waiting)
	e.remember(key, waiting)
}

// providersShell remembers that the shell call of key is one that the provider runs.
func (e *responsesEvents) providersShell(key responsesItemKey) {
	if known := e.items[key]; known != nil {
		if known.providersShell {
			return
		}
		// A shell that was announced did not say whose it is. When it did, or when it was
		// another tool, the client got both, and so do the rules.
		if ask := e.settle(known); ask != nil && (ask.Local || ask.PartsOf != "commands") {
			e.start(0, ask.call())
		}
	}
	e.keep(itemOverhead + len(key.id))
	e.remember(key, &responsesCall{providersShell: true})
}

// settle ends the waiting of a call and returns what waited, or nil.
func (e *responsesEvents) settle(call *responsesCall) *responsesAsk {
	ask := call.ask
	if ask != nil {
		call.ask = nil
		e.waiting--
		e.kept -= ask.size
	}
	return ask
}

// askPart reads a part of a command or of a patch (field), or, when done, all of it. The
// parts of a shell that the provider runs are not for the caller. Parts of a call that
// was not announced are a call without a name.
func (e *responsesEvents) askPart(key responsesItemKey, field string, index int, text string, done bool) {
	call := e.find(key)
	if e.out.truncated || text == "" ||
		field == "commands" && call != nil && call.providersShell && (key.place == noPlace || key.place == call.place) {
		return
	}
	if call == nil || call.ask == nil || call.ask.PartsOf != field {
		if done {
			e.whole(key, argumentsOnly(text))
		} else {
			e.part(key, "", text)
		}
		return
	}
	ask, size := call.ask, len(text)
	part := ask.parts[index]
	if part == nil {
		part = &askText{}
		ask.parts[index] = part
		size += partOverhead
	}
	rest, more := strings.CutPrefix(text, part.String())
	switch {
	case done && more:
		text = rest
	case done || part.done: // the client got both
		e.start(0, ask.call())
		part.Reset()
	}
	part.done = done
	ask.size += size
	e.keep(size)
	part.WriteString(text)
}

// done reads a call as the item that is done, or the last event, has it.
func (e *responsesEvents) done(key responsesItemKey, call openai.ResponsesCall) {
	known := e.find(key)
	if !call.Asks || known == nil || known.ask == nil {
		e.whole(key, call.ToolCall)
		return
	}
	came := e.settle(known).call()
	if came.Function.Name != call.Function.Name || !hasAllOf(call.Function.Arguments, came.Function.Arguments) {
		e.start(0, came) // the client got both
	}
	known.number, known.name = e.start(0, call.ToolCall), call.Function.Name
	known.read(call.Function.Arguments)
}

// giveAsks gives the capture the calls that still wait, as far as they came.
func (e *responsesEvents) giveAsks() {
	for _, call := range e.asks {
		if ask := e.settle(call); ask != nil {
			came := ask.call()
			call.number = e.start(0, came)
			call.read(came.Function.Arguments)
		}
	}
	e.asks = nil
}

// call is the announced call with the parts that came put into its arguments, in the form
// that the whole item has.
func (a *responsesAsk) call() models.ToolCall {
	call := a.ToolCall
	if len(a.parts) == 0 {
		return call
	}
	var fields map[string]json.RawMessage
	if json.Unmarshal([]byte(call.Function.Arguments), &fields) != nil || fields == nil {
		fields = map[string]json.RawMessage{}
	}
	var texts []string // of the item
	if a.PartsOf == "diff" {
		texts = []string{openai.ResponsesText(fields["diff"])}
	} else {
		_ = json.Unmarshal(fields[a.PartsOf], &texts) // null and nothing are no commands
	}
	for _, index := range slices.Sorted(maps.Keys(a.parts)) {
		text := a.parts[index].String()
		if index >= 0 && index < len(texts) && strings.HasPrefix(text, texts[index]) {
			texts[index] = text
		} else {
			texts = append(texts, text)
		}
	}
	if fields[a.PartsOf] = plainJSON(texts); a.PartsOf == "diff" {
		fields["diff"] = plainJSON(strings.Join(texts, ""))
	}
	call.Function.Arguments = string(plainJSON(fields))
	return call
}

// plainJSON is v as JSON in the way that providers write it: with < > and & as they are.
func plainJSON(v any) json.RawMessage {
	var out bytes.Buffer
	enc := json.NewEncoder(&out)
	enc.SetEscapeHTML(false)
	_ = enc.Encode(v) // texts and JSON that was read
	return bytes.TrimSpace(out.Bytes())
}

// hasAllOf reports whether the arguments whole have everything that came.
func hasAllOf(whole, came string) bool {
	var from, to any
	if came == "" || whole == came {
		return true
	}
	return json.Unmarshal([]byte(came), &from) == nil && json.Unmarshal([]byte(whole), &to) == nil && goesOn(from, to)
}

// goesOn reports whether to is from with nothing taken away: a text can be longer, a list
// or an object can have more in it, and there can be a value where there was none.
func goesOn(from, to any) bool {
	switch from := from.(type) {
	case nil:
		return true
	case string:
		text, ok := to.(string)
		return ok && strings.HasPrefix(text, from)
	case []any:
		list, ok := to.([]any)
		if !ok || len(list) < len(from) {
			return false
		}
		for i, value := range from {
			if !goesOn(value, list[i]) {
				return false
			}
		}
		return true
	case map[string]any:
		object, ok := to.(map[string]any)
		for key, value := range from {
			if !ok || !goesOn(value, object[key]) {
				return false
			}
		}
		return ok
	}
	return from == to
}
