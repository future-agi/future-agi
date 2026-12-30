package server

import (
	"cmp"
	"encoding/json"
	"slices"
	"strings"
	"sync"

	"github.com/futureagi/agentcc-gateway/internal/models"
)

// All retained payload strings share one byte budget, including tool IDs,
// names, arguments, refusal text and encoded audio. Cardinality is bounded too.
const maxStreamCaptureBytes = 2 << 20
const maxStreamCaptureChoices = 128
const maxStreamCaptureTools = 128

// maxHeldStreamTools bounds the calls of a held stream, over all its choices: an answer
// with many of them can still be read.
const maxHeldStreamTools = 32 << 10

// streamCapture reconstructs the response for post-plugins and full-body logs.
// It is enabled only for an answer reader or a sink that records bodies.
// The client still receives the original deltas, never this reconstruction.
type streamCapture struct {
	choices   []*capturedChoice
	size      int
	truncated bool
	// beyondText says the stream sent something other than content: a tool
	// call in either form, a refusal or audio, kept here or dropped.
	beyondText bool
	// holdAll uses the held stream's larger, still finite byte budget.
	limit int
	texts *heldMemory // counts the content of all choices
	calls int         // over all choices
	// mu is for the end of the request: after a panic in the handler the goroutine that
	// reads the stream can still observe (teeStreamUsage).
	mu sync.Mutex
	// closesCalls gives the arguments of a call that was cut off as JSON (closedJSON).
	closesCalls bool
}

type capturedChoice struct {
	index              int
	content            heldBuffer // in applyTo it goes to the response
	finishReason       string
	nativeFinishReason string
	tools              []*capturedTool
	toolAt             map[int]*capturedTool // by their index
	function           *capturedTool         // the legacy function_call: one, with no id or type
	refusal            strings.Builder
	hasRefusal         bool
	audio              *models.MessageAudio
	audioData          strings.Builder
	transcript         strings.Builder

	// pieces are the parts of content by the message that each came in, for a stream
	// that names its messages (responsesEvents.inMessage).
	pieces []messagePiece
}

// messagePiece is a part of a choice's content that is all of one message: from the end
// of the last piece up to its own.
type messagePiece struct {
	message responsesItemKey
	end     int
}

// messageTexts is the text of each message in content, in the order of their places in
// the answer, or nil when it has one alone.
func (cc *capturedChoice) messageTexts() []string {
	content, start := cc.content.String(), 0
	parts := make(map[responsesItemKey][]string)
	var messages []responsesItemKey
	for _, piece := range cc.pieces {
		if _, begun := parts[piece.message]; !begun {
			messages = append(messages, piece.message)
		}
		parts[piece.message] = append(parts[piece.message], content[start:piece.end])
		start = piece.end
	}
	if len(messages) < 2 {
		return nil
	}
	slices.SortStableFunc(messages, func(a, b responsesItemKey) int { return cmp.Compare(a.place, b.place) })
	texts := make([]string, len(messages))
	for i, message := range messages {
		texts[i] = strings.Join(parts[message], "")
	}
	return texts
}

type capturedTool struct {
	index     int
	id        string
	kind      string
	custom    bool // its parts are those of a custom tool's call
	name      strings.Builder
	arguments strings.Builder
	// firstPart is the length of the name's first part. split says that a
	// different part followed it. lateName is the length of the arguments when
	// the last part of a split name came: 0 when the name was there before them.
	firstPart int
	split     bool
	lateName  int
}

// callName is the call's name. Without an id, the same part again is the name
// sent again.
func (t *capturedTool) callName() string {
	name := t.name.String()
	if t.id == "" && !t.split {
		return name[:t.firstPart]
	}
	return name
}

// hasKnownType says whether the call is of the type that its parts have the form
// of: a function's, or a custom tool's. A call without a type is of that one.
func (t *capturedTool) hasKnownType() bool {
	form := "function"
	if t.custom {
		form = models.ToolTypeCustom
	}
	return t.kind == "" || t.kind == form
}

// nameIsLate says whether a further part of the name came after the arguments
// were whole. Such a part names a second call, which the stream does not tell
// apart: no arguments follow it, or those of both are not one JSON value.
func (t *capturedTool) nameIsLate() bool {
	if t.lateName == 0 {
		return false
	}
	arguments := t.arguments.String()
	return strings.TrimSpace(arguments[t.lateName:]) == "" || !json.Valid([]byte(arguments))
}

func newStreamCapture(enabled bool) *streamCapture {
	if !enabled {
		return nil
	}
	return &streamCapture{texts: new(heldMemory)}
}

// observe is safe on nil so disabled capture costs no assembly.
func (c *streamCapture) observe(chunk models.StreamChunk) {
	if c == nil {
		return
	}
	c.mu.Lock()
	defer c.mu.Unlock()
	for _, choice := range chunk.Choices {
		d := choice.Delta
		hasContent := d.Content != nil && *d.Content != ""
		hasFinish := choice.FinishReason != nil && *choice.FinishReason != ""
		hasNativeFinish := choice.NativeFinishReason != nil && *choice.NativeFinishReason != ""
		if !hasContent && !hasFinish && !hasNativeFinish && len(d.ToolCalls) == 0 && d.FunctionCall == nil && d.Refusal == nil && d.Audio == nil {
			continue
		}
		hasFunction := d.FunctionCall != nil && *d.FunctionCall != (models.FunctionCallDelta{})
		if len(d.ToolCalls) > 0 || hasFunction || (d.Refusal != nil && *d.Refusal != "") || d.Audio != nil {
			c.beyondText = true
		}
		cc := c.choice(choice.Index)
		if cc == nil {
			c.truncated = true
			continue
		}
		if hasContent {
			if c.fits(*d.Content) {
				hold(&cc.content, *d.Content)
			}
		}
		for _, delta := range d.ToolCalls {
			c.observeTool(cc, delta)
		}
		if f := d.FunctionCall; hasFunction {
			if cc.function == nil {
				cc.function = &capturedTool{}
			}
			c.appendName(cc.function, f.Name, f.Arguments != "")
			c.append(&cc.function.arguments, f.Arguments)
		}
		if d.Refusal != nil {
			cc.hasRefusal = true
			c.append(&cc.refusal, *d.Refusal)
		}
		if d.Audio != nil {
			if cc.audio == nil {
				cc.audio = &models.MessageAudio{}
			}
			c.identity(&cc.audio.ID, d.Audio.ID)
			if d.Audio.ExpiresAt != 0 {
				cc.audio.ExpiresAt = d.Audio.ExpiresAt
			}
			c.append(&cc.audioData, d.Audio.Data)
			c.append(&cc.transcript, d.Audio.Transcript)
		}
		// Finish reasons are recorded even after the payload reached its bound.
		if hasFinish {
			cc.finishReason = *choice.FinishReason
		}
		if hasNativeFinish {
			cc.nativeFinishReason = *choice.NativeFinishReason
		}
	}
}

func (c *streamCapture) append(dst *strings.Builder, fragment string) {
	if c.fits(fragment) {
		dst.WriteString(fragment)
	}
}

// fits counts fragment, or says that the capture has no room for it.
func (c *streamCapture) fits(fragment string) bool {
	if c.truncated || len(fragment) > c.maxBytes()-c.size {
		c.truncated = true
		return false
	}
	c.size += len(fragment)
	return true
}

// appendName adds a part of a call's name. Some providers send the whole name
// in each chunk of the call. So the name so far, sent again once the arguments
// have begun or beside arguments or the id it has (beside), is no further part.
func (c *streamCapture) appendName(tool *capturedTool, part string, beside bool) {
	begun, name := tool.arguments.Len() > 0, tool.name.String()
	if part == "" || part == name && (beside || begun) {
		return
	}
	if name != "" && (tool.split || part != name[:tool.firstPart]) {
		tool.split, tool.lateName = true, tool.arguments.Len()
	}
	c.append(&tool.name, part)
	if name == "" {
		tool.firstPart = tool.name.Len()
	}
}

// IDs and types are identities, not text fragments. Repeated identities are
// harmless; a changed identity makes the capture incomplete, not a new call.
func (c *streamCapture) identity(dst *string, value string) {
	if value == "" || value == *dst || c.truncated {
		return
	}
	if *dst != "" || len(value) > c.maxBytes()-c.size {
		c.truncated = true
		return
	}
	*dst = value
	c.size += len(value)
}

func (c *streamCapture) observeTool(cc *capturedChoice, d models.ToolCallDelta) {
	if c.truncated {
		return
	}
	tool := cc.toolAt[d.Index]
	if tool == nil {
		if d.Index < 0 || len(cc.tools) >= maxStreamCaptureTools && (c.limit == 0 || c.calls >= maxHeldStreamTools) {
			c.truncated = true
			return
		}
		c.calls++
		tool = &capturedTool{index: d.Index}
		cc.tools = append(cc.tools, tool)
		if cc.toolAt == nil {
			cc.toolAt = map[int]*capturedTool{}
		}
		cc.toolAt[d.Index] = tool
	}
	sameID := d.ID != "" && d.ID == tool.id
	c.identity(&tool.id, d.ID)
	c.identity(&tool.kind, d.Type)
	if d.Function != nil {
		if tool.name.Len()+tool.arguments.Len() > 0 && tool.custom != d.Custom {
			c.truncated = true // parts of two forms are not one call
			return
		}
		tool.custom = d.Custom
		c.appendName(tool, d.Function.Name, sameID || d.Function.Arguments != "")
		c.append(&tool.arguments, d.Function.Arguments)
	}
}

func (c *streamCapture) choice(index int) *capturedChoice {
	for _, cc := range c.choices {
		if cc.index == index {
			return cc
		}
	}
	if index < 0 || len(c.choices) >= maxStreamCaptureChoices {
		return nil
	}
	cc := &capturedChoice{index: index, content: heldBuffer{all: c.texts}}
	c.choices = append(c.choices, cc)
	return cc
}

func (c *streamCapture) maxBytes() int {
	if c.limit > 0 {
		return c.limit
	}
	return maxStreamCaptureBytes
}

// maxTools is how many calls the capture takes of an answer with one choice.
func (c *streamCapture) maxTools() int {
	if c.limit > 0 {
		return maxHeldStreamTools
	}
	return maxStreamCaptureTools
}

// Its text counts in all like the rest of the stream, until rc is released at the latest.
func (c *streamCapture) holdAll(rc *models.RequestContext, all *heldMemory) {
	if c == nil {
		return
	}
	c.limit, c.texts = maxHeldStreamBytes, all
	rc.AddFinalizer(c.drop)
}

// drop lets go of the content, and nothing is kept after it. It can run again.
func (c *streamCapture) drop() {
	c.mu.Lock()
	defer c.mu.Unlock()
	c.truncated = true
	for _, cc := range c.choices {
		cc.content.drop()
	}
}

// complete reports whether the existing text-only checks can read the whole
// held answer. This differs from a faithful log capture of non-text output. applyTo comes
// first: it finds out whether a part of the content is lost.
func (c *streamCapture) complete() bool {
	if c == nil {
		return true
	}
	if c.truncated {
		return false
	}
	for _, cc := range c.choices {
		if !cc.toolsComplete() {
			return false
		}
		// The checks read a refusal and a transcript as text; audio with no
		// transcript they cannot read, and a held stream fails closed
		// rather than release it unchecked.
		if cc.audio != nil && cc.transcript.Len() == 0 {
			return false
		}
	}
	return true
}

// toolsComplete says whether the checks can read each call: its name and its
// whole arguments. They do not read its id, and a call without a type is a
// function call. But only an id tells two calls with the same index apart. So
// without one the name must come in one part. In every call no further part may
// come after the whole arguments (nameIsLate). A function_call never has an id,
// and its name may come in parts: a message holds only one.
func (cc *capturedChoice) toolsComplete() bool {
	if !cc.hasCalls() {
		return true
	}
	if cc.finishReason == "" || cc.finishReason == "content_filter" || cc.finishReason == "length" && !cc.callsAreWhole() {
		return false
	}
	for _, tool := range cc.tools {
		if !tool.hasKnownType() || tool.name.Len() == 0 {
			return false
		}
		if (tool.id == "" && tool.split) || tool.nameIsLate() {
			return false
		}
	}
	return cc.function == nil || (cc.function.name.Len() > 0 && !cc.function.nameIsLate())
}

// callsAreWhole says whether the token limit, which cut the answer, cut no call:
// the arguments of each are a whole JSON object. Gemini sends a call only whole. The
// free text of a custom tool does not say whether it is whole.
func (cc *capturedChoice) callsAreWhole() bool {
	calls := cc.tools
	if cc.function != nil {
		calls = append(slices.Clip(calls), cc.function)
	}
	return !slices.ContainsFunc(calls, func(call *capturedTool) bool {
		arguments := strings.TrimSpace(call.arguments.String())
		return call.custom || !strings.HasPrefix(arguments, "{") || !json.Valid([]byte(arguments))
	})
}

func (cc *capturedChoice) hasCalls() bool { return len(cc.tools) > 0 || cc.function != nil }

// hasMoreThanText says whether the stream sent something the streaming checker
// does not read: it reads the content only.
func (c *streamCapture) hasMoreThanText() bool { return c != nil && c.beyondText }

func (c *streamCapture) hasText() bool {
	if c != nil {
		for _, cc := range c.choices {
			if cc.content.Len() > 0 {
				return true
			}
		}
	}
	return false
}

// applyTo runs before post-plugins. Partial captures carry an explicit marker
// in the stored body, so a disconnected or bounded stream is never represented
// as a complete successful empty answer. Partial tool calls retain the fields
// that arrived, even when the stream ended before its finish reason.
func (c *streamCapture) applyTo(resp *models.ChatCompletionResponse) {
	if c == nil || resp == nil {
		return
	}
	incomplete := c.truncated
	sorted := slices.Clone(c.choices)
	slices.SortFunc(sorted, func(a, b *capturedChoice) int { return cmp.Compare(a.index, b.index) })
	var choices []models.Choice
	for _, cc := range sorted {
		if cc.finishReason == "" || !cc.toolsComplete() {
			incomplete = true
		}
		if cc.content.Len() == 0 && cc.finishReason == "" && !cc.hasCalls() && !cc.hasRefusal && cc.audio == nil {
			continue
		}
		msg := models.Message{Role: "assistant"}
		if cc.content.Len() > 0 || (!cc.hasCalls() && !cc.hasRefusal && cc.audio == nil) {
			var err error
			if msg.Content, err = takeText(&cc.content); err != nil {
				c.truncated, incomplete = true, true
			}
		}
		if cc.hasRefusal {
			refusal := cc.refusal.String()
			msg.Refusal = &refusal
		}
		if cc.audio != nil {
			audio := *cc.audio
			audio.Data = cc.audioData.String()
			audio.Transcript = cc.transcript.String()
			msg.Audio = &audio
		}
		tools := slices.Clone(cc.tools)
		slices.SortFunc(tools, func(a, b *capturedTool) int { return cmp.Compare(a.index, b.index) })
		for _, tool := range tools {
			kind, arguments := tool.kind, tool.arguments.String()
			if tool.custom {
				kind = models.ToolTypeCustom
			} else if c.closesCalls {
				arguments = closedJSON(arguments)
			}
			msg.ToolCalls = append(msg.ToolCalls, models.ToolCall{ID: tool.id, Type: kind, Function: models.FunctionCall{Name: tool.callName(), Arguments: arguments}})
		}
		if f := cc.function; f != nil {
			msg.FunctionCall = &models.FunctionCall{Name: f.callName(), Arguments: f.arguments.String()}
		}
		choices = append(choices, models.Choice{
			Index:              cc.index,
			Message:            msg,
			FinishReason:       cc.finishReason,
			NativeFinishReason: cc.nativeFinishReason,
			MessageTexts:       cc.messageTexts(),
		})
	}
	if len(choices) > 0 {
		resp.Choices = choices
	}
	if incomplete {
		if resp.Extra == nil {
			resp.Extra = make(map[string]json.RawMessage)
		}
		resp.Extra["agentcc_capture_incomplete"] = json.RawMessage(`true`)
	}
}
