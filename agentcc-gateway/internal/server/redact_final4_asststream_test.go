package server

// The Assistants run stream relay must not let a URL credential through on a
// frame it sees differently from a client: one framed with a bare CR (which
// SSE clients treat as a line end, the relay's reader does not), one whose
// data is not a single JSON value (a valid value followed by text, a second
// data line of text), a frame whose name only looks like a stream event, a
// comment line, or an object whose keys differ from the expected ones only
// in case. Every byte other than the credential stays as the upstream sent it,
// and a stream with no credential is relayed byte for byte.

import (
	"net/http"
	"strings"
	"testing"
)

// f4AsstFrame is one upstream frame around a failure text: the text goes
// between before and after, as a JSON string literal unless raw is set.
type f4AsstFrame struct {
	name          string
	before, after string
	raw           bool
	// crOnly frames end their lines with a bare CR: the event names a
	// client sees are not compared, since the relay's own frame parser
	// cannot split them.
	crOnly bool
}

var f4AsstFrames = []f4AsstFrame{
	{name: "cr_only_named_expired", before: "event: thread.run.expired\rdata: {\"id\":\"run_f4\",\"object\":\"thread.run\",\"status\":\"expired\",\"last_error\":{\"code\":\"server_error\",\"message\":", after: "}}\r\r", crOnly: true},
	{name: "cr_only_dataonly_run", before: "data: {\"id\":\"run_f4\",\"object\":\"thread.run\",\"status\":\"failed\",\"last_error\":{\"code\":\"server_error\",\"message\":", after: "}}\r\r", crOnly: true},
	{name: "cr_hides_error_event", before: "event: thread.run.step.delta\revent: error\rdata: {\"error\":{\"type\":\"server_error\",\"message\":", after: "}}\r\r", crOnly: true},
	{name: "cr_splits_data_line", before: "event: thread.run.completed\ndata: {\"object\":\"thread.run\"}\rdata: {\"last_error\":{\"message\":", after: "}}\n\n", crOnly: true},
	{name: "named_value_then_text", before: "event: thread.run.expired\ndata: 502 Bad Gateway: upstream ", after: "\n\n", raw: true},
	{name: "named_second_data_line_text", before: "event: thread.run.cancelled\ndata: {\"object\":\"thread.run\",\"status\":\"cancelled\"}\ndata: last_error: ", after: "\n\n", raw: true},
	{name: "named_object_then_junk", before: "event: thread.run.completed\ndata: {\"object\":\"thread.run\"} ,\"last_error\":{\"message\":", after: "}}\n\n"},
	{name: "named_comment_before_data", before: "event: thread.run.cancelled\n: upstream note ", after: "\ndata: {\"id\":\"run_f4\",\"object\":\"thread.run\",\"status\":\"cancelled\"}\n\n", raw: true},
	{name: "dataonly_comment_before_data", before: ": upstream note ", after: "\ndata: {\"id\":\"run_f4\",\"object\":\"thread.run\",\"status\":\"cancelled\"}\n\n", raw: true},
	{name: "name_error_trailing_space", before: "event: error \ndata: {\"message\":", after: ",\"type\":\"server_error\"}\n\n"},
	{name: "dataonly_folded_keys", before: "data: {\"OBJECT\":\"thread.run\",\"Last_Error\":{\"message\":", after: "}}\n\n"},
	{name: "named_folded_error_key", before: "event: thread.run.expired\ndata: {\"id\":\"run_f4\",\"object\":\"thread.run\",\"status\":\"expired\",\"Last_Error\":{\"code\":\"server_error\",\"message\":", after: "}}\n\n"},
}

func f4AsstUpstream(t *testing.T, frame f4AsstFrame, message string) (stream, before, after string) {
	t.Helper()
	text := message
	if !frame.raw {
		text = f2AsstLiteral(t, message, false)
	}
	before = b3AsstRunCreated + frame.before
	after = frame.after
	if !frame.crOnly {
		after += "event: done\ndata: [DONE]\n\n"
	}
	return before + text + after, before, after
}

func TestRedactFinal4AssistantsStreamFramingVariants(t *testing.T) {
	for _, frame := range f4AsstFrames {
		t.Run(frame.name+"/control_no_credential", func(t *testing.T) {
			upstream, _, _ := f4AsstUpstream(t, frame, f2AsstPrefix+reAsstCleanURL+f2AsstSuffix)
			status, body := reAsstRelay(t, upstream)
			if status != http.StatusOK {
				t.Fatalf("status = %d, want 200:\n%s", status, body)
			}
			if body != upstream {
				t.Errorf("stream not relayed byte for byte\n got: %q\nwant: %q", body, upstream)
			}
		})
		for _, tc := range reAsstCases {
			t.Run(frame.name+"/"+tc.name, func(t *testing.T) {
				upstream, before, after := f4AsstUpstream(t, frame, f2AsstPrefix+tc.url+f2AsstSuffix)
				status, body := reAsstRelay(t, upstream)
				if status != http.StatusOK {
					t.Errorf("status = %d, want 200", status)
				}
				if strings.Contains(body, "SYNTH") {
					t.Fatalf("the credential reached the client:\n%q", body)
				}
				if !strings.HasPrefix(body, before) || !strings.HasSuffix(body, after) || len(body) < len(before)+len(after) {
					t.Fatalf("bytes around the failure text changed\n got: %q\nwant: %q … %q", body, before, after)
				}
				text := body[len(before) : len(body)-len(after)]
				if !strings.Contains(text, "provider.invalid") || !strings.Contains(text, "fetch of ") || !strings.Contains(text, " failed: permission denied") {
					t.Errorf("diagnostic text not kept: %q", text)
				}
				if !frame.crOnly {
					if got, want := reAsstEventNames(body), reAsstEventNames(upstream); strings.Join(got, ",") != strings.Join(want, ",") {
						t.Errorf("events = %q, want %q", got, want)
					}
				}
			})
		}
	}
}

// A whole upstream stream framed with bare CRs only.
func TestRedactFinal4AssistantsStreamCROnlyWholeStream(t *testing.T) {
	build := func(url string) string {
		lit := f2AsstLiteral(t, f2AsstPrefix+url+f2AsstSuffix, false)
		return strings.ReplaceAll(b3AsstRunCreated, "\n", "\r") +
			"event: thread.run.expired\rdata: {\"id\":\"run_f4\",\"object\":\"thread.run\",\"status\":\"expired\",\"last_error\":{\"code\":\"server_error\",\"message\":" + lit + "}}\r\r" +
			"event: done\rdata: [DONE]\r\r"
	}
	t.Run("control_no_credential", func(t *testing.T) {
		upstream := build(reAsstCleanURL)
		status, body := reAsstRelay(t, upstream)
		if status != http.StatusOK || body != upstream {
			t.Errorf("status %d, stream not relayed byte for byte\n got: %q\nwant: %q", status, body, upstream)
		}
	})
	for _, tc := range reAsstCases {
		t.Run(tc.name, func(t *testing.T) {
			upstream := build(tc.url)
			status, body := reAsstRelay(t, upstream)
			if status != http.StatusOK {
				t.Errorf("status = %d, want 200", status)
			}
			if strings.Contains(body, "SYNTH") {
				t.Fatalf("the credential reached the client:\n%q", body)
			}
			if !strings.Contains(body, "\"status\":\"expired\"") || !strings.HasSuffix(body, "event: done\rdata: [DONE]\r\r") {
				t.Errorf("frame bytes changed: %q", body)
			}
		})
	}
}

// A JSON value followed by anything else is not one JSON value: the answer
// is redacted whole rather than only in its first value's error fields.
func TestRedactFinal4AnswerErrorsTrailingText(t *testing.T) {
	for _, tc := range reAsstCases {
		t.Run(tc.name, func(t *testing.T) {
			for _, body := range []string{
				`{"object":"thread.run","status":"expired"} upstream ` + tc.url,
				`502 Bad Gateway: ` + tc.url,
				`{"object":"thread.run"} ,"last_error":{"message":"` + tc.url + `"}}`,
			} {
				got := string(redactAnswerErrors([]byte(body)))
				if strings.Contains(got, "SYNTH") {
					t.Errorf("credential kept in %q", got)
				}
			}
		})
	}
	t.Run("control_valid_json", func(t *testing.T) {
		for _, body := range []string{
			`{"object":"thread.run","status":"expired","last_error":{"message":"see ` + reAsstCleanURL + `"}}`,
			`{"object":"thread.run","instructions":"see https://provider.invalid/docs?key=SYNTHMODELvalue"}` + "\n",
			`[{"object":"thread.run"},{"object":"thread.run"}]  `,
		} {
			if got := string(redactAnswerErrors([]byte(body))); got != body {
				t.Errorf("valid answer changed\n got: %q\nwant: %q", got, body)
			}
		}
	})
}
