package server

// How a native /v1/responses stream ends (from public cd292323's
// stream_end.go, for this route only; the GenAI and Anthropic relays keep
// their own). A stream that has answered 200 cannot change its status, so an
// error event is the only signal its client gets: a stream cut at its
// deadline, or by its upstream, ends with one in the Responses format, and
// the error is recorded so the request is logged as the failure it was. An
// error the upstream reports in its own stream (an error event, or
// response.failed) reaches the client as the upstream sent it, and is
// recorded too.

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"log/slog"
	"net/http"
	"strconv"
	"strings"

	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/privacy"
	"github.com/futureagi/agentcc-gateway/internal/providers/common"
	"github.com/futureagi/agentcc-gateway/internal/streaming"
)

// responsesStreamEndError is the error to end a Responses stream with when it
// stopped before its upstream's end, for the reason err (the read error, or
// the request's context error) gives. A deadline that cut the upstream call
// (callCtx) or the request (ctx) is streamCutError's 504; nil when the client
// left, since nobody is reading; otherwise the upstream's failure: the
// provider's own error as it is, or the read error as an upstream failure, as
// the chat adapters report a cut stream (common.ReadError).
func responsesStreamEndError(ctx, callCtx context.Context, rc *models.RequestContext, err error) *models.APIError {
	if cut := streamCutError(callCtx, rc); cut != nil {
		return cut
	}
	if cut := streamCutError(ctx, rc); cut != nil {
		return cut
	}
	if errors.Is(ctx.Err(), context.Canceled) {
		return nil
	}
	var apiErr *models.APIError
	if errors.As(err, &apiErr) {
		return apiErr
	}
	return common.ReadError(err, 0, "stream read")
}

// responsesUpstreamStreamError is a failure the upstream reported inside its
// own Responses stream: an error event, or response.failed. The client gets
// the event as the upstream sent it; this is what records the request as
// failed rather than as a success.
func responsesUpstreamStreamError(data []byte) *models.APIError {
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
	message := "upstream reported an error in the stream"
	for _, candidate := range []string{payload.Error.Message, payload.Message, payload.Response.Error.Message} {
		if candidate != "" {
			message = candidate
			break
		}
	}
	// The provider reported the failure in an event, not an HTTP error status.
	apiErr := models.ErrUpstreamProvider(0, privacy.RedactCredentials(message, common.ProviderRedacted))
	apiErr.ProviderRejected = true
	return apiErr
}

// responsesStreamEvent is what the relay needs to know of one Responses
// event: whether it ends the response (it carries the whole response, usage
// included) and whether it is the upstream's own failure. The type is the
// event: field, or for an upstream that sends data lines alone the type in
// its payload, read only when the payload names an error or a final event.
func responsesStreamEvent(ev streaming.Event) (terminal, failure bool) {
	eventType := ev.Name
	if eventType == "" {
		data := ev.Data()
		if !bytes.Contains(data, []byte(`"error"`)) && !namesAFinalEvent(data) {
			return false, false
		}
		var payload struct {
			Type string `json:"type"`
		}
		_ = json.Unmarshal(data, &payload)
		eventType = payload.Type
	}
	switch eventType {
	case "response.completed", "response.incomplete":
		return true, false
	case "response.failed":
		return true, true
	case "error":
		return false, true
	}
	return false, false
}

// responsesUntypedErrorFrame reports whether ev, an event with no event: line
// that responsesStreamEvent does not take for a failure (its data has no
// "type":"error" or "type":"response.failed"), is an error all the same: its
// data has an error object, is an error object ("object":"error", as
// OpenAI-compatible upstreams send one), or, with no type, carries a response
// whose error is set. Such a frame is relayed as the upstream sent it, so its
// credentials are removed as a failure event's are.
func responsesUntypedErrorFrame(ev streaming.Event) bool {
	if ev.Name != "" {
		return false
	}
	data := ev.Data()
	if !bytes.Contains(data, []byte(`"error"`)) {
		return false
	}
	var payload struct {
		Type     string          `json:"type"`
		Object   string          `json:"object"`
		Error    json.RawMessage `json:"error"`
		Response struct {
			Error json.RawMessage `json:"error"`
		} `json:"response"`
	}
	_ = json.Unmarshal(data, &payload)
	isSet := func(v json.RawMessage) bool { return len(v) > 0 && string(v) != "null" }
	return isSet(payload.Error) || payload.Object == "error" ||
		(payload.Type == "" && isSet(payload.Response.Error))
}

// responsesNonLifecycleFrame reports whether ev is a non-comment frame that is
// not a Responses API "response.*" event (for example a proxy error page or an
// untyped JSON error payload). Such frames are already relayed as failure text,
// so EOF after them should not emit a duplicate incomplete-stream error event.
func responsesNonLifecycleFrame(ev streaming.Event) bool {
	if bytes.HasPrefix(bytes.TrimLeft(ev.Raw, " \t\r\n"), []byte(":")) {
		return false
	}
	if strings.HasPrefix(ev.Name, "response.") {
		return false
	}
	var payload struct {
		Type string `json:"type"`
	}
	if err := json.Unmarshal(ev.Data(), &payload); err == nil && strings.HasPrefix(payload.Type, "response.") {
		return false
	}
	return true
}

// redactResponsesStreamEvent is ev, one event of a native Responses stream as
// the upstream sent it, with the URL credentials removed from the upstream's
// failure text in it; failure is responsesStreamEvent's verdict on it.
//
// An error event, response.failed and an untyped error frame are redacted
// whole. So is anything that is not a Responses API event carrying model
// output (responsesAPIEvent: a known output event type, under its own event:
// name or none, with no upstream text beside its output): bytes that are not
// SSE (a proxy's error page, a JSON error body), a data-only frame with no
// type (plain text, {"message"}, {"detail"}), a typeless frame under a
// response.* name, a made-up response.* type, or a typed frame under another
// event: name. A Responses API event carries the model's output, which is relayed
// as generated: only its error and last_error values (a failed MCP call's
// item, say) and any line in it that is not SSE are redacted. Every other
// byte, the framing included, stays as the upstream sent it, and an event
// with no credential comes back unchanged.
func redactResponsesStreamEvent(ev streaming.Event, failure bool, secrets ...string) streaming.Event {
	if failure || responsesUntypedErrorFrame(ev) || !responsesAPIEvent(ev) {
		return streaming.RedactErrorEventWithSecrets(ev, secrets...)
	}
	if !mayHoldURLCredential(ev.Raw) {
		if containsASCIIFold(ev.Raw, "error") {
			return redactResponsesEventErrors(ev, secrets...)
		}
		return ev
	}
	return redactResponsesEventErrors(redactAnthropicNonSSELines(ev), secrets...)
}

// mayHoldURLCredential reports whether raw can hold a URL credential: one
// needs "://" once decoded, written as is, with an escaped slash, or with \u
// escapes (as redactAnswerErrors reads it).
func mayHoldURLCredential(raw []byte) bool {
	return bytes.Contains(raw, []byte("://")) || bytes.Contains(raw, []byte(`\/`)) || bytes.Contains(raw, []byte(`\u`))
}

// responsesAPIEvent reports whether ev is a Responses API event carrying the
// model's output, the one kind of event relayed as generated: its data is a
// JSON object whose type is a known Responses output event
// (responsesOutputEventTypes), its event: name, when it has one, is that
// type, and no key in it beside the ones that carry the output
// (responsesOutputEventKeys) holds a URL credential. Anything else, a
// typeless frame under a response.* name, a response.* type the API does not
// send, or upstream text ("message", "detail") beside the output, is not, and
// is redacted whole: a frame the relay cannot read as model output is
// treated as failure text.
func responsesAPIEvent(ev streaming.Event) bool {
	var payload map[string]json.RawMessage
	if err := json.Unmarshal(ev.Data(), &payload); err != nil {
		return false
	}
	var eventType string
	if err := json.Unmarshal(payload["type"], &eventType); err != nil {
		return false
	}
	if !responsesOutputEventTypes[eventType] || (ev.Name != "" && ev.Name != eventType) {
		return false
	}
	for key, value := range payload {
		if responsesOutputEventKeys[key] || !mayHoldURLCredential(value) {
			continue
		}
		if !bytes.Equal(streaming.RedactEvent(streaming.Event{Raw: value}).Raw, value) {
			return false
		}
	}
	return true
}

// responsesOutputEventKeys are the keys of a Responses output event that
// carry the model's output (a whole response, an output item, a content part,
// a delta or the text it adds up to, a call's arguments or input), relayed as
// generated but for their error and last_error values.
var responsesOutputEventKeys = map[string]bool{
	"response": true, "item": true, "part": true, "delta": true, "text": true,
	"refusal": true, "arguments": true, "input": true, "code": true,
	"annotation": true, "logprobs": true, "obfuscation": true,
	"partial_image_b64": true, "transcript": true,
}

// responsesOutputEventTypes are the Responses API's streaming events that
// carry the model's output or its progress. Its failure events (error,
// response.failed) are failure text, redacted whole.
var responsesOutputEventTypes = func() map[string]bool {
	types := map[string]bool{}
	for _, t := range []string{
		"response.created", "response.in_progress", "response.queued",
		"response.completed", "response.incomplete",
		"response.output_item.added", "response.output_item.done",
		"response.content_part.added", "response.content_part.done",
		"response.output_text.delta", "response.output_text.done",
		"response.output_text.annotation.added", "response.output_text_annotation.added",
		"response.refusal.delta", "response.refusal.done",
		"response.function_call_arguments.delta", "response.function_call_arguments.done",
		"response.file_search_call.in_progress", "response.file_search_call.searching", "response.file_search_call.completed",
		"response.web_search_call.in_progress", "response.web_search_call.searching", "response.web_search_call.completed",
		"response.reasoning_summary_part.added", "response.reasoning_summary_part.done",
		"response.reasoning_summary_text.delta", "response.reasoning_summary_text.done",
		"response.reasoning_summary.delta", "response.reasoning_summary.done",
		"response.reasoning_text.delta", "response.reasoning_text.done",
		"response.reasoning.delta", "response.reasoning.done",
		"response.image_generation_call.in_progress", "response.image_generation_call.generating",
		"response.image_generation_call.partial_image", "response.image_generation_call.completed",
		"response.mcp_call_arguments.delta", "response.mcp_call_arguments.done",
		"response.mcp_call.arguments.delta", "response.mcp_call.arguments.done",
		"response.mcp_call.in_progress", "response.mcp_call.completed", "response.mcp_call.failed",
		"response.mcp_list_tools.in_progress", "response.mcp_list_tools.completed", "response.mcp_list_tools.failed",
		"response.code_interpreter_call.in_progress", "response.code_interpreter_call.interpreting",
		"response.code_interpreter_call.completed",
		"response.code_interpreter_call_code.delta", "response.code_interpreter_call_code.done",
		"response.code_interpreter_call.code.delta", "response.code_interpreter_call.code.done",
		"response.custom_tool_call_input.delta", "response.custom_tool_call_input.done",
		"response.audio.delta", "response.audio.done",
		"response.audio.transcript.delta", "response.audio.transcript.done",
	} {
		types[t] = true
	}
	return types
}()

// redactResponsesEventErrors is ev, a Responses API event, with the URL
// credentials removed from the error and last_error values in its data, at
// any depth (redactAnswerErrors). A single data line is redacted in place; an
// event whose data is split over several lines is redacted whole when its
// error values carry a credential.
func redactResponsesEventErrors(ev streaming.Event, secrets ...string) streaming.Event {
	dataLines := 0
	var start, end int // the value of the one data line
	for i := 0; i < len(ev.Raw); {
		next := bytes.IndexByte(ev.Raw[i:], '\n')
		if next < 0 {
			next = len(ev.Raw)
		} else {
			next += i + 1
		}
		line := bytes.TrimRight(ev.Raw[i:next], "\r\n")
		if bytes.HasPrefix(line, []byte("data:")) {
			dataLines++
			start, end = i+len("data:"), i+len(line)
			if start < end && ev.Raw[start] == ' ' {
				start++
			}
		}
		i = next
	}
	switch dataLines {
	case 0:
		return ev
	case 1:
		value := ev.Raw[start:end]
		redacted := redactAnswerErrors(value, secrets...)
		if bytes.Equal(redacted, value) {
			return ev
		}
		raw := make([]byte, 0, len(ev.Raw)-len(value)+len(redacted))
		raw = append(raw, ev.Raw[:start]...)
		raw = append(raw, redacted...)
		ev.Raw = append(raw, ev.Raw[end:]...)
		return ev
	}
	if data := ev.Data(); len(data) > 0 {
		if redacted := redactAnswerErrors(data, secrets...); !bytes.Equal(redacted, data) {
			if raw, ok := replaceEventData(ev.Raw, redacted); ok {
				ev.Raw = raw
				return ev
			}
			return streaming.RedactErrorEventWithSecrets(ev, secrets...)
		}
	}
	return ev
}

// redactResponsesBody is body, a non-stream or stored /v1/responses answer as
// the upstream sent it, with credentials removed from its error values
// (redactAnswerErrors), so its output is served as generated; a body that is
// not a response (an upstream's {"object":"error"} or {"detail"} answered with
// 200) is redacted whole.
func redactResponsesBody(body []byte) []byte {
	return redactResponsesBodyWithSecrets(body)
}

func redactResponsesBodyWithSecrets(body []byte, secrets ...string) []byte {
	var head struct {
		Object string `json:"object"`
	}
	if json.Unmarshal(body, &head) == nil && head.Object == "response" {
		out := redactAnswerErrors(body, secrets...)
		if len(secrets) > 0 && containsAnySecret(out, secrets) {
			out = streaming.RedactErrorEventWithSecrets(streaming.Event{Raw: out}, secrets...).Raw
		}
		return out
	}
	return streaming.RedactErrorEventWithSecrets(streaming.Event{Raw: body}, secrets...).Raw
}

func containsAnySecret(body []byte, secrets []string) bool {
	for _, s := range secrets {
		if models.ContainsSecretValue(body, s) {
			return true
		}
	}
	return false
}

// responsesStreamMetadata is what x-agentcc-include-metadata adds to a
// Responses stream's terminal event: the cost and latency a response header
// cannot carry, because the headers went out before either was known, as a
// chat stream's final chunk carries them (buildStreamingMetadataChunk). Nil
// when the caller did not ask.
func responsesStreamMetadata(rc *models.RequestContext) *models.AgentccStreamMetadata {
	if !wantsStreamMetadata(rc) {
		return nil
	}
	var cost float64
	if rawCost, ok := rc.Metadata["cost"]; ok {
		if parsed, err := strconv.ParseFloat(rawCost, 64); err == nil {
			cost = parsed
		}
	}
	return &models.AgentccStreamMetadata{Cost: cost, LatencyMs: rc.Elapsed().Milliseconds()}
}

// responsesWithStreamMetadata returns a stream's terminal event with
// agentcc_metadata added to its JSON payload, and the event as it arrived
// when meta is nil or the payload is not a JSON object. The metadata rides on
// response.completed, an event the SDKs already parse and whose unknown
// fields they keep.
func responsesWithStreamMetadata(ev streaming.Event, meta *models.AgentccStreamMetadata) []byte {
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
	// the payload, a whole response, keeps its bytes.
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

// holdResponsesTail counts n bytes the relay holds outside a held stream (the
// terminal event x-agentcc-include-metadata waits on, and what followed it)
// against the held stream's bound before its checks run, as they would have
// counted had they been written into it: a held stream that would go over is
// over (heldStream.beforeChecks), never cut short after the checks passed.
func holdResponsesTail(held *heldStream, n int) {
	if held == nil || !held.holding || held.over || n == 0 {
		return
	}
	if held.buf.Len()+n > maxHeldStreamBytes {
		held.over = true
		held.buf = bytes.Buffer{}
	}
}

// endFailedResponsesStream ends a Responses stream that failed (apiErr), once
// its post-plugins have run: a held stream an output check withheld sends the
// guardrail's error; any other gets apiErr's error event after what it sent,
// as endCutAnthropicStream ends a Messages stream.
func endFailedResponsesStream(w http.ResponseWriter, flusher http.Flusher, held *heldStream, rc *models.RequestContext, apiErr *models.APIError) {
	if settleHeldStream(held, rc, func(err *models.APIError) []byte {
		return responsesStreamErrorEvent(rc.RedactAPIErrorForCaller(err))
	}) {
		return
	}
	if held != nil {
		// Released: the event follows the answer on the client's writer.
		w, flusher = held.w, held.flusher
	}
	if _, err := w.Write(responsesStreamErrorEvent(rc.RedactAPIErrorForCaller(withErrorClass(apiErr)))); err != nil {
		slog.Warn("error writing the responses stream's error event", "request_id", rc.RequestID, "error", err)
		return
	}
	flusher.Flush()
}
