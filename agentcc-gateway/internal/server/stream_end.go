package server

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net/http"
	"strconv"
	"strings"

	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/providers/common"
	"github.com/futureagi/agentcc-gateway/internal/streaming"
	"github.com/futureagi/agentcc-gateway/internal/tokenizer"
)

// streamEndError is the error to report in a stream that stopped before its
// last event, for the reason err gives.
//
// By then the stream has answered 200 and the status cannot change, so an
// error event is the only signal the client gets. Without one, a stream cut at
// its deadline ends like a finished one, only shorter.
//
// It is nil when the client left: nobody is reading.
func streamEndError(ctx context.Context, err error) *models.APIError {
	return streamOutcome{err: err}.apiError(ctx)
}

// closedStreamError says whether a stream whose chunk channel has closed
// really finished. When it did not, apiErr is what to report — nil when the
// client is the one that left.
//
// A closed channel alone cannot tell. A provider that failed sends its error
// and closes errs before it closes chunks, so the error is already waiting;
// but once ctx is done a provider sends nothing, so the context is the only
// evidence of a deadline. A select that reads all three would otherwise end a
// failed or timed-out stream as a finished one whenever the closed chunk
// channel won.
func closedStreamError(ctx context.Context, errCh <-chan error) (apiErr *models.APIError, finished bool) {
	if err := pendingStreamOutcome(errCh); err != nil {
		return queuedStreamError(err), false
	}
	if ctx.Err() != nil {
		return streamEndError(ctx, ctx.Err()), false
	}
	return nil, true
}

// Keep the raw error for retry and accounting. A queued provider error has
// already happened; a deadline observed by the reader must not replace it.
type streamOutcome struct {
	err          error
	fromProvider bool
}

func closedStreamOutcome(ctx context.Context, errCh <-chan error) streamOutcome {
	if ctx.Err() != context.Canceled {
		if err := pendingStreamOutcome(errCh); err != nil {
			return streamOutcome{err: err, fromProvider: true}
		}
	}
	return streamOutcome{err: ctx.Err()}
}

func (o streamOutcome) apiError(ctx context.Context) *models.APIError {
	cause := ctx.Err()
	switch {
	case errors.Is(cause, context.Canceled):
		return nil
	case cause != nil:
		if o.fromProvider {
			return queuedStreamError(o.err)
		}
		return models.ErrGatewayTimeout("request timed out before the stream finished")
	}
	var apiErr *models.APIError
	if errors.As(o.err, &apiErr) {
		return apiErr
	}
	return common.ReadError(o.err, 0, "stream read")
}

// A nil, open or closed error channel must never delay stream termination.
func pendingStreamOutcome(errCh <-chan error) error {
	select {
	case err := <-errCh:
		return err
	default:
		return nil
	}
}

func queuedStreamError(err error) *models.APIError {
	var apiErr *models.APIError
	if errors.As(err, &apiErr) {
		return apiErr
	}
	return models.ErrUpstreamProvider(0, err.Error())
}

// nativeStreamError maps a provider failure to gateway-owned client fields.
func nativeStreamError(name string, data []byte) *models.APIError {
	return mappedStreamError(name, data, streamEnvelope)
}

func mappedStreamError(name string, data []byte, root streamScope) *models.APIError {
	if !streamFailureName(name) && !streamEnvelopeHasError(data, root) {
		return nil
	}
	return &models.APIError{
		Status:  http.StatusBadGateway,
		Type:    models.ErrTypeUpstream,
		Code:    "upstream_error",
		Message: "upstream reported an error in the stream",
	}
}

func streamFailureName(name string) bool {
	switch strings.ToLower(name) {
	case "error", "response.failed", "thread.run.failed", "thread.run.step.failed":
		return true
	}
	return false
}

type streamScope uint8

const (
	streamEnvelope streamScope = iota
	streamResponsesEvent
	streamResponse
	streamResponsePrompt
	streamOutputItems
	streamItem
	streamOpaque
)

type streamContainer struct {
	object bool
	scope  streamScope
	item   *streamItemOutcome // set on an output item's object
}

// streamItemOutcome is what one output item says about itself. An item reports
// its type, status and error in the upstream's order, so it is judged when its
// object closes.
//
// An MCP call or tool listing reports its errors as the outcome of that item,
// wherever it appears: the response goes on and the event is relayed. On the
// item an event carries, so does an item whose status is one of
// streamProgressStatuses. Every other item that carries an error ends the
// stream, whatever its status, including one in response.output. An event's
// item with a failed status ends it too, with or without an error.
type streamItemOutcome struct {
	// event is the item an event carries, not one in response.output.
	event bool

	itemType, status     string
	typeSeen, statusSeen bool
	// ambiguous is a repeated type or status: no exemption applies.
	ambiguous bool
	hasError  bool
}

func (o *streamItemOutcome) read(key string, raw json.RawMessage) {
	switch key {
	case "type", "status":
		var value string
		_ = json.Unmarshal(raw, &value)
		seen, field := &o.typeSeen, &o.itemType
		if key == "status" {
			seen, field = &o.statusSeen, &o.status
		}
		if *seen {
			o.ambiguous = true
		}
		*seen, *field = true, value
	default:
		if !bytes.Equal(bytes.TrimSpace(raw), []byte("null")) {
			o.hasError = true
		}
	}
}

// streamProgressStatuses are the statuses the Responses API gives an item that
// has not failed: the lifecycle of any item, then the progress of a web or file
// search ("searching"), an image ("generating") and code ("interpreting").
// "calling" is left out because only an MCP call reports it, and that type is
// exempt already.
var streamProgressStatuses = map[string]bool{
	"completed":    true,
	"in_progress":  true,
	"incomplete":   true,
	"searching":    true,
	"generating":   true,
	"interpreting": true,
}

func (o *streamItemOutcome) fatal() bool {
	if !o.ambiguous {
		if o.itemType == "mcp_call" || o.itemType == "mcp_list_tools" {
			return false
		}
		if o.event && streamProgressStatuses[o.status] {
			return false
		}
	}
	return o.hasError || (o.event && o.status == "failed")
}

// child distinguishes provider envelopes from values owned by a model or tool.
// Both item and response.output[] carry the same item envelope.
func (c streamContainer) child(key string) streamScope {
	switch c.scope {
	case streamResponsesEvent:
		switch key {
		case "response":
			return streamResponse
		case "item":
			return streamItem
		}
	case streamResponse:
		switch key {
		case "output":
			return streamOutputItems
		case "prompt":
			return streamResponsePrompt
		}
	case streamResponsePrompt:
		if key == "variables" {
			return streamOpaque
		}
	case streamOutputItems:
		if !c.object {
			return streamItem
		}
		return streamOpaque
	case streamItem:
		if key == "error" || key == "last_error" {
			return streamEnvelope
		}
		return streamOpaque
	}
	switch key {
	case "content", "output", "input", "tools", "tool_calls", "tool_outputs",
		"arguments", "functioncall", "functionresponse", "metadata", "response_format", "text":
		return streamOpaque
	}
	return streamEnvelope
}

// streamEnvelopeHasError reads envelope keys rather than searching generated
// text. Reading tokens also recognizes an error member as soon as its value
// starts: the upstream need not finish that value before closing the stream.
func streamEnvelopeHasError(data []byte, root streamScope) bool {
	// For malformed payloads the byte prefix can be the only readable field.
	// Let the token scan distinguish null from an error in valid JSON.
	const prefix = `{"error"`
	trimmed := bytes.TrimSpace(data)
	if len(trimmed) >= len(prefix) && bytes.EqualFold(trimmed[:len(prefix)], []byte(prefix)) && !json.Valid(data) {
		return true
	}
	dec := json.NewDecoder(bytes.NewReader(data))
	dec.UseNumber()
	first, err := dec.Token()
	if err != nil || (first != json.Delim('{') && first != json.Delim('[')) {
		return false
	}
	stack := []streamContainer{{object: first == json.Delim('{'), scope: root}}
	for len(stack) > 0 {
		if !dec.More() {
			if _, err := dec.Token(); err != nil {
				return false
			}
			if item := stack[len(stack)-1].item; item != nil && item.fatal() {
				return true
			}
			stack = stack[:len(stack)-1]
			continue
		}
		parent := stack[len(stack)-1]
		var key string
		if parent.object {
			field, err := dec.Token()
			name, ok := field.(string)
			if err != nil || !ok {
				return false
			}
			key = strings.ToLower(name)
		}
		if parent.item != nil {
			switch key {
			case "type", "status", "error", "last_error":
				var raw json.RawMessage
				if dec.Decode(&raw) != nil {
					return key == "error" || key == "last_error"
				}
				parent.item.read(key, raw)
				continue
			}
		}
		scope := parent.child(key)
		if scope == streamOpaque {
			if dec.Decode(&opaqueStreamValue{}) != nil {
				return false
			}
			continue
		}
		value, err := dec.Token()
		if (key == "error" || key == "last_error") && (err != nil || value != nil) {
			return true
		}
		if err != nil {
			return false
		}
		if len(stack) == 1 && key == "type" {
			if name, ok := value.(string); ok && streamFailureName(name) {
				return true
			}
		}
		if value == json.Delim('{') || value == json.Delim('[') {
			// Match encoding/json's nesting bound for a complete value.
			if len(stack) >= 10000 {
				return true
			}
			next := streamContainer{object: value == json.Delim('{'), scope: scope}
			if next.object && scope == streamItem {
				next.item = &streamItemOutcome{event: parent.scope == streamResponsesEvent}
			}
			stack = append(stack, next)
		}
	}
	return false
}

// The decoder skips model content, tool data and caller-defined fields without
// constructing a second copy of their contents.
type opaqueStreamValue struct{}

func (*opaqueStreamValue) UnmarshalJSON([]byte) error { return nil }

// upstreamStreamError records the detail from a translated GenAI error chunk.
func upstreamStreamError(data []byte) *models.APIError {
	var payload struct {
		Message string `json:"message"`
		Error   struct {
			Message string `json:"message"`
		} `json:"error"`
		Response struct {
			Error struct {
				Message string `json:"message"`
			} `json:"error"`
		} `json:"response"`
	}
	_ = json.Unmarshal(data, &payload)
	for _, message := range []string{payload.Error.Message, payload.Message, payload.Response.Error.Message} {
		if message != "" {
			return models.ErrUpstreamProvider(0, message)
		}
	}
	return models.ErrUpstreamProvider(0, "upstream reported an error in the stream")
}

// wantsStreamMetadata reports whether the caller sent x-agentcc-include-metadata.
func wantsStreamMetadata(rc *models.RequestContext) bool {
	include := rc.RequestHeaders.Get("x-agentcc-include-metadata")
	return include == "1" || strings.EqualFold(include, "true")
}

// streamMetadata is what x-agentcc-include-metadata adds to the last event of
// a stream: the cost and latency a response header cannot carry, because the
// headers went out before either was known. Nil when the caller did not ask.
func streamMetadata(rc *models.RequestContext) *models.AgentccStreamMetadata {
	if !wantsStreamMetadata(rc) {
		return nil
	}
	var cost float64
	if rawCost, ok := rc.Metadata["cost"]; ok {
		if parsed, err := strconv.ParseFloat(rawCost, 64); err == nil {
			cost = parsed
		}
	}
	return &models.AgentccStreamMetadata{
		Cost:      cost,
		LatencyMs: rc.Elapsed().Milliseconds(),
	}
}

// withStreamMetadata returns a stream's terminal event with agentcc_metadata
// added to its JSON payload, and the event as it arrived when meta is nil or
// the payload is not a JSON object.
//
// The metadata rides on an event the SDKs already parse: message_stop on
// /v1/messages, response.completed on /v1/responses. Both SDKs keep fields
// they do not know, whereas the Anthropic SDK drops an event name it does not
// know, so a separate event would never reach SDK code.
func withStreamMetadata(ev streaming.Event, meta *models.AgentccStreamMetadata) []byte {
	if meta == nil {
		return ev.Raw
	}
	var data bytes.Buffer
	if json.Compact(&data, ev.Data()) != nil || data.Len() < 2 || data.Bytes()[0] != '{' {
		return ev.Raw
	}
	metaJSON, err := json.Marshal(meta)
	if err != nil {
		return ev.Raw
	}

	// Splice the field in before the closing brace rather than re-encode, so
	// the payload — a whole response, on response.completed — keeps its bytes.
	payload := data.Bytes()[:data.Len()-1]
	sep := ","
	if len(payload) == 1 {
		sep = ""
	}
	out := fmt.Appendf(nil, "data: %s%s\"agentcc_metadata\":%s}\n\n", payload, sep, metaJSON)
	if ev.Name != "" {
		out = append(fmt.Appendf(nil, "event: %s\n", ev.Name), out...)
	}
	return out
}

// endRelay sends a relayed stream's terminal event and ends the relay.
//
// The event waits for the post-plugins only when the caller asked for
// metadata, because only then does it carry the cost. Otherwise it goes out
// first, as the relay always sent it: post-stage plugins can make network
// calls, and SDK helpers wait on this event to return the final response.
//
// The upstream is read to its end either way. Closed before EOF, the
// transport drops the connection instead of reusing it, and the next request
// pays for a new one. An upstream that never closes holds the relay until the
// deadline, as the byte relay before it did.
func endRelay(ctx context.Context, w io.Writer, flusher http.Flusher, rc *models.RequestContext, ev streaming.Event, upstream io.Reader, finalize func(detach bool)) {
	if wantsStreamMetadata(rc) {
		finalize(false)
		if _, err := w.Write(withStreamMetadata(ev, streamMetadata(rc))); err == nil {
			flusher.Flush()
		}
		drain(upstream)
		return
	}

	_, writeErr := w.Write(ev.Raw)
	if writeErr == nil {
		flusher.Flush()
	}
	drain(upstream)
	finalize(writeErr != nil || ctx.Err() != nil)
}

// collectRemainingUsage feeds the usage scanner after the client's final error
// event. Later upstream events are for accounting only.
func collectRemainingUsage(ctx context.Context, events *streaming.EventReader, observe func([]byte)) {
	for ctx.Err() == nil {
		ev, err := events.Next()
		observe(ev.Raw)
		if err != nil {
			return
		}
	}
}

// drain reads upstream to its end; nil, for a stream that is not a byte relay, is a no-op.
func drain(upstream io.Reader) {
	if upstream != nil {
		_, _ = io.Copy(io.Discard, upstream)
	}
}

// lastEventHolder holds back a stream's latest data event, so the cost can be
// added to it when the stream ends. A GenAI stream has no terminal event of
// its own: its last chunk is known only once the stream has ended. Events
// without data, such as comments, queue behind the held one in order.
type lastEventHolder struct {
	held  *streaming.Event
	after []byte
}

// push takes the next event and returns the bytes now safe to send.
func (h *lastEventHolder) push(ev streaming.Event) []byte {
	if len(bytes.TrimSpace(ev.Data())) == 0 {
		if h.held == nil {
			return ev.Raw
		}
		h.after = append(h.after, ev.Raw...)
		return nil
	}
	var out []byte
	if h.held != nil {
		out = append(append(out, h.held.Raw...), h.after...)
	}
	h.held, h.after = &ev, nil
	return out
}

// flush returns the held event, with meta added when it is not nil, and what
// queued behind it.
func (h *lastEventHolder) flush(meta *models.AgentccStreamMetadata) []byte {
	if h.held == nil {
		return h.after
	}
	return append(withStreamMetadata(*h.held, meta), h.after...)
}

// streamedChars counts the output a stream relayed, in characters: text,
// reasoning and tool-call arguments. An upstream reports usage only in its
// last event, so a stream cut before it, at its deadline, by the upstream or
// by a client that left, has none. The provider bills that output anyway, so
// the count is what such a stream is priced from.
type streamedChars int

// addChunk counts the deltas of a chat completion chunk.
func (n *streamedChars) addChunk(chunk models.StreamChunk) {
	for _, choice := range chunk.Choices {
		if choice.Delta.Content != nil {
			*n += streamedChars(len(*choice.Delta.Content))
		}
		if choice.Delta.ReasoningContent != nil {
			*n += streamedChars(len(*choice.Delta.ReasoningContent))
		}
		for _, tc := range choice.Delta.ToolCalls {
			if tc.Function != nil {
				*n += streamedChars(len(tc.Function.Arguments))
			}
		}
	}
}

// addEvent counts the delta of a relayed native event: a string on Responses
// delta events, an object on Anthropic's content_block_delta.
func (n *streamedChars) addEvent(data []byte) {
	var ev struct {
		Delta json.RawMessage `json:"delta"`
	}
	if json.Unmarshal(data, &ev) != nil || len(ev.Delta) == 0 {
		return
	}
	var text string
	if json.Unmarshal(ev.Delta, &text) == nil {
		*n += streamedChars(len(text))
		return
	}
	var block struct {
		Text        string `json:"text"`
		PartialJSON string `json:"partial_json"`
		Thinking    string `json:"thinking"`
	}
	if json.Unmarshal(ev.Delta, &block) == nil {
		*n += streamedChars(len(block.Text) + len(block.PartialJSON) + len(block.Thinking))
	}
}

// estimatedTokens converts characters to tokens at about 4 characters a
// token, the rule the gateway's token counter uses.
func estimatedTokens(chars int) int {
	return (chars + 3) / 4
}

// estimatedStreamUsage is the usage of a stream that relayed output but got
// none from its upstream: the prompt, counted or estimated, and the output
// relayed. The request log row is marked usage_estimated.
func estimatedStreamUsage(rc *models.RequestContext, promptTokens int, out streamedChars) *models.Usage {
	completion := estimatedTokens(int(out))
	rc.Metadata[usageEstimatedKey] = "true"
	return &models.Usage{
		PromptTokens:     promptTokens,
		CompletionTokens: completion,
		TotalTokens:      promptTokens + completion,
	}
}

// usageEstimatedKey marks a request whose token counts the gateway estimated.
const usageEstimatedKey = "usage_estimated"

// chatPromptTokens estimates a chat request's prompt.
func chatPromptTokens(req *models.ChatCompletionRequest) int {
	if req == nil {
		return 0
	}
	return tokenizer.EstimateTokens(req.Messages)
}

// responsesPromptTokens estimates a Responses request's prompt: the text of its
// input and instructions, and a fixed amount per image, audio or file part.
func responsesPromptTokens(body []byte) int {
	var req struct {
		Input        json.RawMessage `json:"input"`
		Instructions string          `json:"instructions"`
	}
	if json.Unmarshal(body, &req) != nil {
		return 0
	}
	var input any
	_ = json.Unmarshal(req.Input, &input)
	chars, media := responsesInputText(input)
	return estimatedTokens(chars+len(req.Instructions)) + media*tokenizer.MediaPartTokens
}

// responsesInputText sums the text of a decoded Responses input and counts its
// image, audio and file parts. Only the fields that hold text are read: an
// image URL, file data or encrypted reasoning is not text.
func responsesInputText(v any) (chars, media int) {
	switch t := v.(type) {
	case string:
		return len(t), 0
	case []any:
		for _, item := range t {
			c, m := responsesInputText(item)
			chars, media = chars+c, media+m
		}
	case map[string]any:
		switch t["type"] {
		case "input_image", "input_audio", "input_file":
			return 0, 1
		}
		for _, key := range []string{"text", "content", "output", "arguments"} {
			if value, ok := t[key]; ok {
				c, m := responsesInputText(value)
				chars, media = chars+c, media+m
			}
		}
	}
	return chars, media
}
