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

	"github.com/futureagi/agentcc-gateway/internal/anthropicfmt"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/privacy"
	"github.com/futureagi/agentcc-gateway/internal/providers/common"
	"github.com/futureagi/agentcc-gateway/internal/streaming"
)

// anthropicStreamEndError is the error to report in a /v1/messages stream
// that stopped before message_stop, for the reason err gives.
//
// By then the stream has answered 200 and the status cannot change, so an
// error event is the only signal the client gets. Without one, a stream cut
// by its upstream ends like a finished one, only shorter.
//
// It is nil when the client left: nobody is reading. A deadline on the
// upstream call is the stream loop's to report first, with streamCutError,
// which keeps the request's deadline-ms; this is the fallback for every
// other end.
func anthropicStreamEndError(ctx context.Context, err error) *models.APIError {
	switch {
	case errors.Is(ctx.Err(), context.Canceled):
		return nil
	case ctx.Err() != nil:
		return models.ErrGatewayTimeout("request timed out before the stream finished")
	}
	var apiErr *models.APIError
	if errors.As(err, &apiErr) {
		return apiErr
	}
	return common.ReadError(err, 0, "stream read")
}

// anthropicUnnamedErrorFrame reports whether ev, an event with no event: line, is an error: its
// data's type is "error" or it has an error object. Such a frame is relayed as
// the upstream sent it, so its credentials are removed as an error event's are.
func anthropicUnnamedErrorFrame(ev streaming.Event) bool {
	if ev.Name != "" {
		return false
	}
	data := ev.Data()
	if !bytes.Contains(data, []byte(`"error"`)) {
		return false
	}
	var payload struct {
		Type  string          `json:"type"`
		Error json.RawMessage `json:"error"`
	}
	_ = json.Unmarshal(data, &payload)
	return payload.Type == "error" || (len(payload.Error) > 0 && string(payload.Error) != "null")
}

// redactAnthropicNonSSELines is ev with the URL credentials removed from each
// of its lines that is not server-sent-event framing: a raw JSON error body
// or plain text an upstream (or a proxy in front of it) put in its 200
// stream. Such bytes are relayed as sent, so a credential echoed in them
// would reach the client. Each such line is redacted as streaming.RedactEvent
// redacts an event; the SSE lines (event:, data:, id:, retry:, comments,
// blank lines) and every other byte stay as sent. An event with no
// credential in a non-SSE line comes back unchanged, Raw included.
func redactAnthropicNonSSELines(ev streaming.Event) streaming.Event {
	var out []byte
	copied := 0 // ev.Raw[:copied] is already in out
	for start := 0; start < len(ev.Raw); {
		end := bytes.IndexByte(ev.Raw[start:], '\n')
		if end < 0 {
			end = len(ev.Raw)
		} else {
			end += start + 1
		}
		line := ev.Raw[start:end]
		if !isSSELine(line) {
			if redacted := streaming.RedactEvent(streaming.Event{Raw: line}).Raw; !bytes.Equal(redacted, line) {
				out = append(out, ev.Raw[copied:start]...)
				out = append(out, redacted...)
				copied = end
			}
		}
		start = end
	}
	if out == nil {
		return ev
	}
	ev.Raw = append(out, ev.Raw[copied:]...)
	return ev
}

// anthropicStreamEventNames are the events an Anthropic Messages stream has.
var anthropicStreamEventNames = map[string]bool{
	"message_start": true, "content_block_start": true, "content_block_delta": true,
	"content_block_stop": true, "message_delta": true, "message_stop": true,
	"ping": true, "error": true,
}

// redactAnthropicRelayedEvent is ev, an event the relay did not find to be
// an error event (message_stop included), as the client gets it. What is the
// model's output is decided by where a string sits, not by whether the event
// looks like an error: in one of the stream's own events (by its event: line,
// or for a frame without one by its data's "type") the strings of its data
// that carry the answer (a delta's text, partial_json or thinking, a started
// block's text, thinking or tool input, message_start's content) keep every
// byte; every other string of the data, and every other line of the event
// (comments, id:, retry:, text that is not SSE), has its credentials removed
// (redactEventOutsideOutput). Anything else (an event name the protocol does
// not have, a data-only frame of another type, data that is not one line of
// JSON, a frame with no data) is upstream or proxy text, not the model's
// output, and has its URL credentials removed (streaming.RedactEvent). An
// event with no credential comes back unchanged. An error event is redacted
// whole: it loses secrets, the request's own provider credentials, every
// registered value and the shared credential patterns
// (streaming.RedactErrorEvent).
func redactAnthropicRelayedEvent(ev streaming.Event, secrets ...string) streaming.Event {
	name := ev.Name
	if name == "" {
		name = jsonTopLevelType(bytes.TrimSpace(ev.Data()))
	}
	if name == "error" {
		return streaming.RedactErrorEvent(ev, secrets...)
	}
	if !anthropicStreamEventNames[name] {
		return streaming.RedactEvent(ev)
	}
	return redactEventOutsideOutput(ev, func(path []string) bool {
		return anthropicStreamOutput(name, path)
	})
}

// anthropicStreamOutput reports whether the string at path in the data of an
// Anthropic stream event named name is the model's output.
func anthropicStreamOutput(name string, path []string) bool {
	switch name {
	case "content_block_delta":
		if len(path) == 2 && path[0] == "delta" {
			switch path[1] {
			case "text", "partial_json", "thinking":
				return true
			}
		}
	case "content_block_start":
		if len(path) >= 2 && path[0] == "content_block" {
			switch path[1] {
			case "text", "thinking":
				return len(path) == 2
			case "input":
				return true
			}
		}
	case "message_start":
		return len(path) >= 2 && path[0] == "message" && path[1] == "content"
	}
	return false
}

// jsonTopLevelType is the "type" of data, a JSON object, as its exact,
// unescaped key gives it, or "" when data is not a JSON object, has no such
// key, has it more than once or has a key that differs from it only in case
// (a decoder that matches keys without case, or keeps the first or the last
// of a repeated key, could read another type).
func jsonTopLevelType(data []byte) string {
	if len(data) == 0 || data[0] != '{' || !json.Valid(data) {
		return ""
	}
	typ, seen, ambiguous := "", 0, false
	walkJSON(data, func(path []string, isKey bool, start, end int) {
		if len(path) != 1 || !strings.EqualFold(path[0], "type") {
			return
		}
		if isKey {
			ambiguous = ambiguous || path[0] != "type"
			seen++
			return
		}
		literal := data[start:end]
		if bytes.IndexByte(literal, '\\') >= 0 {
			ambiguous = true
			return
		}
		typ = string(literal[1 : len(literal)-1])
	})
	if ambiguous || seen != 1 {
		return ""
	}
	return typ
}

// redactEventOutsideOutput is ev with every URL credential removed except in
// the model's output: the strings of its data at a path output reports. It
// fails closed: an event whose data is not exactly one data: line of valid
// JSON has no output to keep and is redacted whole (streaming.RedactEvent).
// Otherwise every line but the data: line (event:, comments, id:, retry:,
// text that is not SSE) is redacted as RedactEvent redacts it, and each
// string of the data outside the output is redacted in place, so the
// framing, the keys, numbers and every other byte stay as sent. An event
// with no credential outside the output comes back unchanged, Raw included.
func redactEventOutsideOutput(ev streaming.Event, output func(path []string) bool) streaming.Event {
	whole := streaming.RedactEvent(ev)
	if bytes.Equal(whole.Raw, ev.Raw) {
		return ev
	}
	dataLine := -1 // where the one data: line starts
	for start := 0; start < len(ev.Raw); {
		end := lineEnd(ev.Raw, start)
		if bytes.HasPrefix(ev.Raw[start:end], []byte("data:")) {
			if dataLine >= 0 {
				return whole
			}
			dataLine = start
		}
		start = end
	}
	if dataLine < 0 {
		return whole
	}
	lineStop := lineEnd(ev.Raw, dataLine)
	valueStop := dataLine + len(bytes.TrimRight(ev.Raw[dataLine:lineStop], "\r\n"))
	valueStart := dataLine + len("data:")
	if valueStart < valueStop && ev.Raw[valueStart] == ' ' {
		valueStart++
	}
	data := ev.Raw[valueStart:valueStop]
	if !json.Valid(data) {
		return whole
	}
	out := make([]byte, 0, len(ev.Raw))
	out = append(out, redactLines(ev.Raw[:dataLine])...)
	out = append(out, ev.Raw[dataLine:valueStart]...)
	out = appendJSONOutsideOutput(out, data, output)
	out = append(out, ev.Raw[valueStop:lineStop]...)
	out = append(out, redactLines(ev.Raw[lineStop:])...)
	if bytes.Equal(out, ev.Raw) {
		return ev
	}
	ev.Raw = out
	return ev
}

// appendJSONOutsideOutput appends data, valid JSON, to out with each string
// (key or value) at a path output does not report redacted in place as
// streaming.RedactEvent redacts it; every other byte goes as it is.
func appendJSONOutsideOutput(out, data []byte, output func(path []string) bool) []byte {
	copied := 0 // data[:copied] is already in out
	walkJSON(data, func(path []string, _ bool, start, end int) {
		if output(path) {
			return
		}
		literal := data[start:end]
		redacted := streaming.RedactEvent(streaming.Event{Raw: literal}).Raw
		if bytes.Equal(redacted, literal) {
			return
		}
		out = append(out, data[copied:start]...)
		out = append(out, redacted...)
		copied = end
	})
	return append(out, data[copied:]...)
}

// lineEnd is the index just past the line of raw that starts at start, its
// line ending included.
func lineEnd(raw []byte, start int) int {
	if i := bytes.IndexByte(raw[start:], '\n'); i >= 0 {
		return start + i + 1
	}
	return len(raw)
}

// redactLines is raw, whole lines, each redacted as streaming.RedactEvent
// redacts an event.
func redactLines(raw []byte) []byte {
	var out []byte
	for start := 0; start < len(raw); {
		end := lineEnd(raw, start)
		out = append(out, streaming.RedactEvent(streaming.Event{Raw: raw[start:end]}).Raw...)
		start = end
	}
	return out
}

// walkJSON calls visit for each string of data, valid JSON, in order: each
// object key (isKey, the path ending in it) and each string value. start and
// end bound the string's literal, quotes included. A path holds an object
// key as its literal's raw bytes, not unescaped, so a key written with
// escapes matches no name, and "[]" for an array's element.
func walkJSON(data []byte, visit func(path []string, isKey bool, start, end int)) {
	w := jsonWalker{data: data, visit: visit}
	w.value(w.space(0))
}

type jsonWalker struct {
	data  []byte
	path  []string
	visit func(path []string, isKey bool, start, end int)
}

// space is the index of the first byte at or after i that is not JSON
// whitespace.
func (w *jsonWalker) space(i int) int {
	for i < len(w.data) {
		switch w.data[i] {
		case ' ', '\t', '\n', '\r':
			i++
		default:
			return i
		}
	}
	return i
}

// str is the index just past the string literal that starts at i.
func (w *jsonWalker) str(i int) int {
	for j := i + 1; j < len(w.data); j++ {
		switch w.data[j] {
		case '\\':
			j++
		case '"':
			return j + 1
		}
	}
	return len(w.data)
}

// value walks the value that starts at i and returns the index just past it.
func (w *jsonWalker) value(i int) int {
	if i >= len(w.data) {
		return i
	}
	switch w.data[i] {
	case '"':
		end := w.str(i)
		w.visit(w.path, false, i, end)
		return end
	case '{':
		i = w.space(i + 1)
		for i < len(w.data) && w.data[i] == '"' {
			keyEnd := w.str(i)
			w.path = append(w.path, string(w.data[i+1:keyEnd-1]))
			w.visit(w.path, true, i, keyEnd)
			i = w.space(w.space(keyEnd) + 1) // past the colon
			i = w.space(w.value(i))
			w.path = w.path[:len(w.path)-1]
			if i < len(w.data) && w.data[i] == ',' {
				i = w.space(i + 1)
			}
		}
		return i + 1
	case '[':
		i = w.space(i + 1)
		w.path = append(w.path, "[]")
		for i < len(w.data) && w.data[i] != ']' {
			i = w.space(w.value(i))
			if i < len(w.data) && w.data[i] == ',' {
				i = w.space(i + 1)
			}
		}
		w.path = w.path[:len(w.path)-1]
		return i + 1
	}
	for i < len(w.data) {
		switch w.data[i] {
		case ',', ']', '}', ' ', '\t', '\n', '\r':
			return i
		}
		i++
	}
	return i
}

// isSSELine reports whether line (its line ending included) is
// server-sent-event framing: blank, a comment, or an event:, data:, id: or
// retry: field.
func isSSELine(line []byte) bool {
	field := bytes.TrimRight(line, "\r\n")
	if len(field) == 0 || field[0] == ':' {
		return true
	}
	name := field
	if i := bytes.IndexByte(field, ':'); i >= 0 {
		name = field[:i]
	}
	switch string(name) {
	case "event", "data", "id", "retry":
		return true
	}
	return false
}

// anthropicUpstreamStreamError is a failure the upstream reported inside its
// own Anthropic stream, an error event. The client gets the event as the
// upstream sent it; this is what records the request as failed rather than
// as a success.
func anthropicUpstreamStreamError(data []byte) *models.APIError {
	var payload struct {
		Message string `json:"message"`
		Error   struct {
			Message string `json:"message"`
		} `json:"error"`
	}
	_ = json.Unmarshal(data, &payload)
	for _, message := range []string{payload.Error.Message, payload.Message} {
		if message != "" {
			return models.ErrUpstreamProvider(0, privacy.RedactCredentials(message, common.ProviderRedacted))
		}
	}
	return models.ErrUpstreamProvider(0, "upstream reported an error in the stream")
}

// anthropicStreamMetadata is what x-agentcc-include-metadata adds to a
// /v1/messages stream's message_stop: the cost and latency a response header
// cannot carry, because the headers went out before either was known. Nil
// when the caller did not ask (wantsStreamMetadata).
func anthropicStreamMetadata(rc *models.RequestContext) *models.AgentccStreamMetadata {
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

// anthropicWithStreamMetadata returns a stream's terminal event with
// agentcc_metadata added to its JSON payload, and the event as it arrived
// when meta is nil or the payload is not a JSON object.
//
// The metadata rides on message_stop, an event the Anthropic SDKs already
// parse and whose unknown fields they keep, whereas they drop an event name
// they do not know, so a separate event would never reach SDK code.
func anthropicWithStreamMetadata(ev streaming.Event, meta *models.AgentccStreamMetadata) []byte {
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
	// the payload keeps its bytes.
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

// drainAnthropicUpstream reads a relayed upstream to its end. Closed before
// EOF, the transport drops the connection instead of reusing it, and the
// next request pays for a new one. An upstream that never closes holds the
// relay until the deadline ends its call, as the byte relay before it did.
func drainAnthropicUpstream(upstream io.Reader) {
	if upstream != nil {
		_, _ = io.Copy(io.Discard, upstream)
	}
}

// endAnthropicRelay sends the native relay's message_stop and ends the relay.
//
// The event waits for the post-plugins only when the caller asked for
// metadata, because only then does it carry the cost. Otherwise it goes out
// first, as the relay always sent it: post-stage plugins can make network
// calls, and SDK helpers wait on this event to return the final message.
//
// The upstream is read to its end either way (drainAnthropicUpstream), then
// closed with closeUpstream. Without metadata that happens before finalize,
// which closes the upstream itself; with it, after the event, so the event
// does not wait for the upstream to close: the caller passes a finalize that
// leaves the upstream open on that path.
func endAnthropicRelay(ctx context.Context, w http.ResponseWriter, flusher http.Flusher, held *heldStream, rc *models.RequestContext, ev streaming.Event, upstream io.Reader, finalize func(detach bool), closeUpstream func()) {
	if wantsStreamMetadata(rc) {
		defer closeUpstream()
		defer drainAnthropicUpstream(upstream)
		finalize(ctx.Err() != nil)
		if _, err := w.Write(anthropicWithStreamMetadata(ev, anthropicStreamMetadata(rc))); err != nil {
			slog.Warn("error writing anthropic stream", "request_id", rc.RequestID, "error", err)
			return
		}
		flusher.Flush()
		endStream(w, flusher, held, rc, anthropicfmt.StreamErrorEvent)
		return
	}

	_, writeErr := w.Write(ev.Raw)
	if writeErr == nil {
		flusher.Flush()
	} else {
		slog.Warn("error writing anthropic stream", "request_id", rc.RequestID, "error", writeErr)
	}
	drainAnthropicUpstream(upstream)
	closeUpstream()
	// A client gone, tokens still spent: detach from its context.
	finalize(writeErr != nil || ctx.Err() != nil)
	if writeErr == nil {
		endStream(w, flusher, held, rc, anthropicfmt.StreamErrorEvent)
	}
}
