package server

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"log/slog"
	"net/http"
	"strconv"
	"strings"

	"github.com/futureagi/agentcc-gateway/internal/guardrails"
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

// upstreamStreamError is a failure the upstream reported inside its own
// stream: an Anthropic or Responses error event, or response.failed. The
// client gets the event as the upstream sent it; this is what records the
// request as failed rather than as a success.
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
// headers went out before either was known, and the number of checks left out
// of the request because they can never run, post stage included. Nil when
// the caller did not ask.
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
	misconfigured, _ := strconv.Atoi(rc.Metadata[guardrails.MisconfiguredMetadataKey])
	return &models.AgentccStreamMetadata{
		Cost:                   cost,
		LatencyMs:              rc.Elapsed().Milliseconds(),
		GuardrailMisconfigured: misconfigured,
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
	// Only the data: field changes: the event's id: and retry: lines stay.
	payload := data.Bytes()[:data.Len()-1]
	sep := ","
	if len(payload) == 1 {
		sep = ""
	}
	return replaceData(ev.Raw, fmt.Appendf(nil, "%s%s\"agentcc_metadata\":%s}", payload, sep, metaJSON))
}

// streamMetadataKey is the top-level key withStreamMetadata adds to a relayed
// stream's terminal event. The gateway alone writes it (see
// models.ReservedMetadataKey).
const streamMetadataKey = models.ReservedMetadataKey

// withoutUpstreamMetadata returns a relayed event without any member whose
// key reads as agentcc_metadata (in any case, escaped or not) at any depth of
// its JSON data: the gateway alone writes that key, with its own counts, so
// an upstream cannot supply them on any event, in a nested message, a
// response object, a usage object or the items of a list. A tool call's input
// (an Anthropic tool_use input, a GenAI functionCall's args, a function
// call's arguments) is the model's output and is kept as written: no
// accounting reads it (see models.StripReservedKeysKeepingToolInputs). Only
// the data field counts: a
// comment, id:, retry: or event: line that names the key is not JSON a
// client reads, so an event whose data does not name it (a [DONE], a frame
// with no data) is returned as it arrived, byte for byte. One that had such
// a member is written out again with its data: lines replaced by one data:
// line, its other bytes and their order kept; its event:, id: and retry:
// lines and comments are kept, in order.
//
// An event that names the key in data the gateway cannot read as JSON (a
// bare NaN, two objects in one event, a data line hidden behind a byte it
// does not expect) loses its data: a lenient client could still read the key
// in it. dropped reports that. Its other lines are kept, so its id: and
// retry: still reach the client; with no data a client dispatches nothing.
// A relay that reads the event's name to find where the stream ends still
// sees it, and must not end the stream as finished on a dropped terminal
// event (see endDroppedTerminal). A Responses event that has no event: line
// carries its type in its data alone, so once dropped its type is not known
// from the event itself.
func withoutUpstreamMetadata(ev streaming.Event) (out streaming.Event, dropped bool) {
	// The whole event is scanned first, cheaply: almost no event names the
	// key anywhere, and only one that does is looked at again.
	if !models.MentionsReservedKey(ev.Raw) {
		return ev, false
	}
	data := ev.Data()
	if !models.MentionsReservedKey(data) {
		return ev, false
	}
	payload, changed, readable := models.StripReservedKeysKeepingToolInputs(data)
	if !readable {
		slog.Warn("relayed stream event's data not sent: it names agentcc_metadata in data that is not readable JSON")
		return streaming.Event{Raw: controlLines(ev.Raw), Name: ev.Name}, true
	}
	if !changed {
		return ev, false
	}
	// Data split over several data: lines may hold line breaks between its
	// tokens; the one data: line it is written on must not, so such data is
	// compacted. Data on one line has none: it keeps its bytes, whitespace
	// included, so a tool call's input kept in it goes out as written.
	if bytes.ContainsAny(payload, "\r\n") {
		var compact bytes.Buffer
		if json.Compact(&compact, payload) == nil {
			payload = compact.Bytes()
		}
	}
	return streaming.Event{Raw: replaceData(ev.Raw, payload), Name: ev.Name}, false
}

// withoutUpstreamMetadataBody returns a relayed JSON body (a whole response,
// not a stream) without any member whose key reads as agentcc_metadata, at
// any depth, for the reason withoutUpstreamMetadata gives. A body that does
// not name the key is returned as it is: the same slice.
//
// A body that names the key but is not readable JSON (a byte order mark
// ahead of it, a NaN, a body cut short) is not relayed at all, as a stream
// event's data is not: a lenient client could still read the key in it. Nor
// is a body in a UTF-16 or UTF-32 encoding (see notUTF8): the key's letters
// are not contiguous ASCII bytes there, so the cheap scan below cannot see
// them, while a client that decodes the encoding can; such a body is
// unreadable to the gateway, as the inspection of request text treats it,
// whether or not it names the key. The error is what to answer instead,
// before any status is written.
func withoutUpstreamMetadataBody(body []byte) ([]byte, *models.APIError) {
	if notUTF8(body) {
		slog.Warn("relayed body not sent: it is not UTF-8")
		return nil, errUnreadableBody()
	}
	if !models.MentionsReservedKey(body) {
		return body, nil
	}
	out, changed, readable := models.StripReservedKeysKeepingToolInputs(body)
	if !readable {
		slog.Warn("relayed body not sent: it names agentcc_metadata but is not readable JSON")
		return nil, errUnreadableBody()
	}
	if !changed {
		return body, nil
	}
	return out, nil
}

// errUnreadableBody is the gateway's answer in place of an upstream body it
// does not relay (see withoutUpstreamMetadataBody). It quotes nothing of the
// body.
func errUnreadableBody() *models.APIError {
	return models.ErrUpstreamProvider(http.StatusBadGateway, "the upstream's response could not be read as JSON")
}

// notUTF8 reports whether body is, by its first bytes or any NUL byte in it,
// text in a UTF-16 or UTF-32 encoding rather than UTF-8: a UTF-16 byte order
// mark (FE FF or FF FE; UTF-32's marks start with one or hold NULs), or a NUL
// byte, which every UTF-16 or UTF-32 encoding of ASCII text holds and which
// UTF-8 JSON never does (a JSON string writes it as \u0000). A UTF-8 byte
// order mark is not this: such a body is UTF-8.
func notUTF8(body []byte) bool {
	if len(body) >= 2 && ((body[0] == 0xFE && body[1] == 0xFF) || (body[0] == 0xFF && body[1] == 0xFE)) {
		return true
	}
	return bytes.IndexByte(body, 0) >= 0
}

// stripUpstreamMetadata is withoutUpstreamMetadataBody for a provider call
// that runs inside the pipeline (engine.Process): *body becomes the body to
// relay, or, for a body that is not relayed, nil and the error the client
// gets instead. Returned from the provider call, that error is recorded on
// the request before the post-plugins run, so the request log, the trace,
// the metrics and the cost and credit plugins see the 502 the client gets,
// never a 200 it does not; and a handler that returns before it reads usage
// from the body charges nothing for it.
func stripUpstreamMetadata(body *[]byte) error {
	out, apiErr := withoutUpstreamMetadataBody(*body)
	if apiErr != nil {
		*body = nil
		return apiErr
	}
	*body = out
	return nil
}

// nextLine returns the first line of raw, without its line break (LF, CRLF
// or a lone CR), and what follows that break. A blank line is a line too.
// Callers walk an event's lines with it in place: an event of many short
// lines costs no slice per line.
func nextLine(raw []byte) (line, rest []byte) {
	i := bytes.IndexAny(raw, "\r\n")
	if i < 0 {
		return raw, nil
	}
	line = raw[:i]
	if raw[i] == '\r' && i+1 < len(raw) && raw[i+1] == '\n' {
		i++
	}
	return line, raw[i+1:]
}

// hasDataField reports whether the event raw has a data field (see
// streaming.IsDataField). A client dispatches an event only then: one with
// none (a name, an id, a comment) is not delivered, so a terminal event name
// without data is never the completion a client gets (see
// endDatalessTerminal).
func hasDataField(raw []byte) bool {
	for rest := raw; len(rest) > 0; {
		var line []byte
		line, rest = nextLine(rest)
		if streaming.IsDataField(line) {
			return true
		}
	}
	return false
}

// replaceData returns the event raw with its data lines replaced by one
// data: line holding payload, where the first of them was. A data line is
// "data:" and its value, or "data" alone (see streaming.IsDataField). Every
// other field line (event:, id:, retry:, a comment) is kept as written and in
// order; the event ends with one blank line.
func replaceData(raw, payload []byte) []byte {
	// One allocation, whatever the number of lines: what is kept of raw,
	// the payload's own line ("data: ", payload, LF) and the blank line.
	out := make([]byte, 0, len(raw)+len(payload)+len("data: \n\n")+1)
	written := false
	for rest := raw; len(rest) > 0; {
		var line []byte
		line, rest = nextLine(rest)
		switch {
		case len(line) == 0:
			// Blank lines are dropped; one is added at the end.
		case streaming.IsDataField(line):
			if !written {
				out = append(append(append(out, "data: "...), payload...), '\n')
				written = true
			}
		default:
			out = append(append(out, line...), '\n')
		}
	}
	return append(out, '\n')
}

// controlLines returns the event raw without its data lines ("data:" and a
// value, or "data" alone, which a client would dispatch as an empty event):
// its event:, id: and retry: lines and comments, as written and in order,
// ending with one blank line. It is nil when the event has nothing but data.
func controlLines(raw []byte) []byte {
	// One allocation, whatever the number of lines: the lines kept, each
	// with one LF, and the blank line fit in raw's length plus two (a last
	// line with no break of its own gains one).
	out := make([]byte, 0, len(raw)+2)
	for rest := raw; len(rest) > 0; {
		var line []byte
		line, rest = nextLine(rest)
		if len(line) == 0 || streaming.IsDataField(line) {
			continue
		}
		out = append(append(out, line...), '\n')
	}
	if len(out) == 0 {
		return nil
	}
	return append(out, '\n')
}

// errDroppedTerminal is what a relay reports when the upstream's terminal
// event named agentcc_metadata in data the gateway could not read, so the
// event was not relayed (see withoutUpstreamMetadata).
func errDroppedTerminal() *models.APIError {
	return models.ErrUpstreamProvider(http.StatusBadGateway, "the upstream's final stream event could not be read as JSON")
}

// errDroppedError is what a relay reports in place of an upstream error event
// whose data named agentcc_metadata where the gateway could not read it, so
// its data was not relayed (see withoutUpstreamMetadata). The upstream's own
// message is in that data, so none of it is quoted.
func errDroppedError() *models.APIError {
	return models.ErrUpstreamProvider(http.StatusBadGateway, "the upstream reported an error in its stream that could not be read as JSON")
}

// endDroppedTerminal ends a relayed stream whose terminal event was dropped.
// Ended as a finished stream (an empty terminal event written, the relay
// over), the client would get neither the terminal event nor an error: the
// stream would just stop. Instead writeError reports errDroppedTerminal in
// the route's own error event and records it on the request, so the request
// is logged as the failure it was. The upstream is drained, as endRelay
// drains it, and the post-plugins run with the usage relayed so far.
func endDroppedTerminal(ctx context.Context, rc *models.RequestContext, upstream io.Reader, writeError func(*models.APIError), finalize func(detach bool)) {
	endWithError(ctx, rc, upstream, errDroppedTerminal(), writeError, finalize)
}

// endDroppedError ends a relayed stream whose upstream error event was
// dropped (see errDroppedError). Relayed without its data, the event would
// not be dispatched at all, and the client would see the stream end with no
// error; instead writeError reports errDroppedError in the route's own error
// event and records it on the request. An error event ends the upstream's
// stream, so the relay ends as endDroppedTerminal ends it.
func endDroppedError(ctx context.Context, rc *models.RequestContext, upstream io.Reader, writeError func(*models.APIError), finalize func(detach bool)) {
	endWithError(ctx, rc, upstream, errDroppedError(), writeError, finalize)
}

// errDatalessTerminal is what a relay reports when the upstream's terminal
// event came as a name with no data (an event: line and nothing a client
// dispatches), so the stream ended without its last event.
func errDatalessTerminal() *models.APIError {
	return models.ErrUpstreamProvider(http.StatusBadGateway, "the upstream's final stream event carried no data")
}

// endDatalessTerminal ends a relayed stream at a terminal event name that
// came with no data. The name is the upstream's own end of the stream, so the
// relay ends there, as at any terminal event: what follows is drained, up to
// maxDrainBytes, never relayed, and the post-plugins run. Neither a frame
// with no data (which a client never dispatches) nor anything after it
// reaches the client as the completion, so writeError reports
// errDatalessTerminal in the route's own error event and records it on the
// request: the client learns the stream did not finish, and the request is
// logged as the failure it was.
func endDatalessTerminal(ctx context.Context, rc *models.RequestContext, upstream io.Reader, writeError func(*models.APIError), finalize func(detach bool)) {
	endWithError(ctx, rc, upstream, errDatalessTerminal(), writeError, finalize)
}

// endWithError writes apiErr with writeError (which records it on rc),
// drains the upstream and runs the post-plugins. apiErr is the provider's
// failure the client gets, so the post-plugins run as after a failed
// provider call (rc.Flags.ProviderFailed): a post-plugin's error, which the
// client never sees, does not replace apiErr as the request's outcome.
func endWithError(ctx context.Context, rc *models.RequestContext, upstream io.Reader, apiErr *models.APIError, writeError func(*models.APIError), finalize func(detach bool)) {
	writeError(apiErr)
	rc.Flags.ProviderFailed = true
	drain(upstream)
	finalize(ctx.Err() != nil)
}

// endRelay sends a relayed stream's terminal event and ends the relay.
//
// The event waits for the post-plugins only when the caller asked for
// metadata, because only then does it carry the cost. Otherwise it goes out
// first, as the relay always sent it: post-stage plugins can make network
// calls, and SDK helpers wait on this event to return the final response.
//
// The upstream is read to its end either way, up to maxDrainBytes (see
// drain). Closed before EOF, the transport drops the connection instead of
// reusing it, and the next request pays for a new one. An upstream that
// never closes but sends little holds the relay until the deadline, as the
// byte relay before it did.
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

// maxDrainBytes bounds what drain reads after a relay has ended: the bound
// on one event (streaming.MaxEventBytes), so an upstream that goes on
// sending after its terminal event cannot keep the relay reading (and its
// post-plugins waiting) for more than one event's worth of bytes. What it
// sends is never relayed; past the bound the connection is closed instead of
// reused.
const maxDrainBytes = streaming.MaxEventBytes

// drain reads upstream to its end, or up to maxDrainBytes; nil, for a stream
// that is not a byte relay, is a no-op.
func drain(upstream io.Reader) {
	if upstream != nil {
		_, _ = io.CopyN(io.Discard, upstream, maxDrainBytes)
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
