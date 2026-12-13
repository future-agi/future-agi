package server

// The Assistants run stream relays every upstream frame as it came. Frames
// other than "event: error" and the *.failed ones can carry the upstream's
// failure text too: a run that expired, was cancelled or is incomplete, a
// step that was cancelled or expired, a data-only run object with a
// last_error or a nested error, a data-only error body, bytes that are not
// SSE framing. A URL credential in that text must not reach the client; the
// event's name, ids, status, codes, framing and every other byte stay as
// they were, and the model's own output is relayed byte for byte.

import (
	"bytes"
	"encoding/json"
	"net/http"
	"strings"
	"testing"
)

// f2AsstPrefix and f2AsstSuffix surround the URL in an upstream failure text.
const (
	f2AsstPrefix = "fetch of "
	f2AsstSuffix = " failed: permission denied"
)

// f2AsstLiteral is the JSON string literal of message, encoded the way OpenAI
// writes it (no HTML escaping). With escapedSlash its slashes are written
// "\/", as some upstreams do.
func f2AsstLiteral(t *testing.T, message string, escapedSlash bool) string {
	t.Helper()
	var buf bytes.Buffer
	enc := json.NewEncoder(&buf)
	enc.SetEscapeHTML(false)
	if err := enc.Encode(message); err != nil {
		t.Fatalf("encode: %v", err)
	}
	lit := strings.TrimSuffix(buf.String(), "\n")
	if escapedSlash {
		lit = strings.ReplaceAll(lit, "/", `\/`)
	}
	return lit
}

// f2AsstFrame is one upstream frame built around a failure text: before and
// after are its bytes on either side of the text, which is a JSON string
// literal unless raw is set (then the text is written as is).
type f2AsstFrame struct {
	name          string
	before, after string
	raw           bool
}

// f2AsstFrames are the frames that carry the upstream's failure text and
// that the relay wrote as-is.
var f2AsstFrames = []f2AsstFrame{
	{name: "run_expired", before: `event: thread.run.expired` + "\n" + `data: {"id":"run_f2","object":"thread.run","status":"expired","last_error":{"code":"server_error","message":`, after: `},"model":"gpt-4o"}` + "\n\n"},
	{name: "run_cancelled", before: `event: thread.run.cancelled` + "\n" + `data: {"id":"run_f2","object":"thread.run","status":"cancelled","last_error":{"code":"server_error","message":`, after: `}}` + "\n\n"},
	{name: "run_incomplete", before: `event: thread.run.incomplete` + "\n" + `data: {"id":"run_f2","object":"thread.run","status":"incomplete","last_error":{"code":"server_error","message":`, after: `}}` + "\n\n"},
	{name: "run_requires_action", before: `event: thread.run.requires_action` + "\n" + `data: {"id":"run_f2","object":"thread.run","status":"requires_action","last_error":{"code":"rate_limit_exceeded","message":`, after: `}}` + "\n\n"},
	{name: "step_cancelled", before: `event: thread.run.step.cancelled` + "\n" + `data: {"id":"step_f2","object":"thread.run.step","run_id":"run_f2","status":"cancelled","last_error":{"code":"server_error","message":`, after: `}}` + "\n\n"},
	{name: "step_expired", before: `event: thread.run.step.expired` + "\n" + `data: {"id":"step_f2","object":"thread.run.step","run_id":"run_f2","status":"expired","last_error":{"code":"server_error","message":`, after: `}}` + "\n\n"},
	{name: "named_nested_error", before: `event: thread.run.step.completed` + "\n" + `data: {"id":"step_f2","object":"thread.run.step","status":"completed","step_details":{"type":"tool_calls","tool_calls":[{"id":"call_f2","type":"function","error":{"message":`, after: `}}]}}` + "\n\n"},
	{name: "named_multiline_data_crlf", before: "event: thread.run.expired\r\ndata: {\"id\":\"run_f2\",\"object\":\"thread.run\",\r\ndata: \"status\":\"expired\",\"last_error\":{\"code\":\"server_error\",\"message\":", after: "}}\r\n\r\n"},
	{name: "dataonly_run_last_error", before: `data: {"id":"run_f2","object":"thread.run","status":"failed","last_error":{"code":"server_error","message":`, after: `}}` + "\n\n"},
	{name: "dataonly_run_nested_error", before: `data: {"id":"run_f2","object":"thread.run","status":"in_progress","response":{"error":{"code":"server_error","message":`, after: `}}}` + "\n\n"},
	{name: "dataonly_step_last_error", before: `data: {"id":"step_f2","object":"thread.run.step","status":"cancelled","last_error":{"code":"server_error","message":`, after: `}}` + "\n\n"},
	{name: "dataonly_unrecognised_body", before: `data: {"message":`, after: `,"type":"server_error"}` + "\n\n"},
	{name: "dataonly_unrecognised_nested", before: `data: {"detail":{"msg":`, after: `}}` + "\n\n"},
	{name: "non_sse_json_line", before: `{"upstream_text":`, after: `}` + "\n\n"},
	{name: "non_sse_text_line", before: "upstream says: ", after: "\n\n", raw: true},
	{name: "non_sse_line_inside_named_frame", before: "event: thread.run.cancelled\ndata: {\"id\":\"run_f2\",\"object\":\"thread.run\",\"status\":\"cancelled\"}\nupstream says: ", after: "\n\n", raw: true},
}

// f2AsstUpstream is the stream the upstream writes around frame, with text as
// the failure text, and the bytes of the frame before and after the text.
func f2AsstUpstream(t *testing.T, frame f2AsstFrame, message string, escapedSlash bool) (stream, before, after string) {
	t.Helper()
	text := message
	if !frame.raw {
		// escapedSlash applies to a JSON string only: in plain text "\/"
		// is not a URL's slash.
		text = f2AsstLiteral(t, message, escapedSlash)
	}
	before = b3AsstRunCreated + frame.before
	after = frame.after + "event: done\ndata: [DONE]\n\n"
	return before + text + after, before, after
}

func TestRedactFinal2AssistantsRelayFramesCarryNoCredential(t *testing.T) {
	for _, frame := range f2AsstFrames {
		t.Run(frame.name+"/control_no_credential", func(t *testing.T) {
			for _, escaped := range []bool{false, true} {
				upstream, _, _ := f2AsstUpstream(t, frame, f2AsstPrefix+reAsstCleanURL+f2AsstSuffix, escaped)
				status, body := reAsstRelay(t, upstream)
				if status != http.StatusOK {
					t.Fatalf("status = %d, want 200:\n%s", status, body)
				}
				if body != upstream {
					t.Errorf("stream not relayed byte for byte\n got: %q\nwant: %q", body, upstream)
				}
			}
		})
		for _, tc := range reAsstCases {
			for _, escaped := range []bool{false, true} {
				if escaped && frame.raw {
					continue
				}
				name := frame.name + "/" + tc.name
				if escaped {
					name += "/escaped_slash"
				}
				t.Run(name, func(t *testing.T) {
					upstream, before, after := f2AsstUpstream(t, frame, f2AsstPrefix+tc.url+f2AsstSuffix, escaped)
					status, body := reAsstRelay(t, upstream)
					if status != http.StatusOK {
						t.Errorf("status = %d, want 200", status)
					}
					if strings.Contains(body, "SYNTH") {
						t.Errorf("the credential reached the client:\n%s", body)
					}
					// Every byte around the failure text is as the upstream
					// sent it: framing, name, ids, status, code, other events.
					if !strings.HasPrefix(body, before) || !strings.HasSuffix(body, after) || len(body) < len(before)+len(after) {
						t.Fatalf("bytes around the failure text changed\n got: %q\nwant: %q … %q", body, before, after)
					}
					text := body[len(before) : len(body)-len(after)]
					if !strings.Contains(text, "provider.invalid") || !strings.Contains(text, "fetch of ") || !strings.Contains(text, " failed: permission denied") {
						t.Errorf("diagnostic text not kept: %q", text)
					}
					if got, want := reAsstEventNames(body), reAsstEventNames(upstream); strings.Join(got, ",") != strings.Join(want, ",") {
						t.Errorf("events = %q, want %q", got, want)
					}
					if !frame.raw {
						var s string
						if err := json.Unmarshal([]byte(text), &s); err != nil {
							t.Errorf("failure text is no longer one JSON string: %q (%v)", text, err)
						}
					}
				})
			}
		}
	}
}

// The model's own output is relayed byte for byte, even when it holds a URL
// with a credential-looking query: only failure text is redacted.
func TestRedactFinal2AssistantsModelOutputUntouched(t *testing.T) {
	url := "https://provider.invalid/docs?key=SYNTHMODELOUTPUTvalue0001"
	content := `{"id":"msg_f2","object":"thread.message.delta","delta":{"content":[{"index":0,"type":"text","text":{"value":"see ` + url + `"}}]}}`
	completed := `{"id":"msg_f2","object":"thread.message","status":"completed","content":[{"type":"text","text":{"value":"see ` + url + `","annotations":[]}}]}`
	stepDelta := `{"id":"step_f2","object":"thread.run.step.delta","delta":{"step_details":{"type":"tool_calls","tool_calls":[{"index":0,"type":"function","function":{"arguments":"{\"url\":\"` + url + `\"}"}}]}}}`
	for name, upstream := range map[string]string{
		"named_message_delta":      b3AsstRunCreated + "event: thread.message.delta\ndata: " + content + "\n\n" + b3AsstRunFinished,
		"named_message_completed":  b3AsstRunCreated + "event: thread.message.completed\ndata: " + completed + "\n\n" + b3AsstRunFinished,
		"named_step_delta":         b3AsstRunCreated + "event: thread.run.step.delta\ndata: " + stepDelta + "\n\n" + b3AsstRunFinished,
		"dataonly_message_delta":   b3AsstRunCreated + "data: " + content + "\n\n" + b3AsstRunFinished,
		"dataonly_message_done":    b3AsstRunCreated + "data: " + completed + "\n\n" + b3AsstRunFinished,
		"dataonly_step_delta":      b3AsstRunCreated + "data: " + stepDelta + "\n\n" + b3AsstRunFinished,
		"plain_run_no_credentials": b3AsstRunCreated + b3AsstRunFinished,
	} {
		t.Run(name, func(t *testing.T) {
			status, body := reAsstRelay(t, upstream)
			if status != http.StatusOK {
				t.Fatalf("status = %d, want 200:\n%s", status, body)
			}
			if body != upstream {
				t.Errorf("model output not relayed byte for byte\n got: %q\nwant: %q", body, upstream)
			}
		})
	}
}
