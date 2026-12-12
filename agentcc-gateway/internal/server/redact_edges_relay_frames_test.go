package server

// The native relays also forward an upstream's failure in shapes other than
// an "event: error": an Anthropic-compatible upstream's error frame with no
// event: line, and an Assistants run's thread.run.failed /
// thread.run.step.failed event (last_error.message) or a data-only error
// frame. A URL credential in that text must not reach the client either, and
// a failure without one is relayed byte for byte.

import (
	"bytes"
	"encoding/json"
	"strings"
	"testing"
)

// reFrameQuote is message as a JSON string, '&' not HTML-escaped, as the
// upstreams write it.
func reFrameQuote(t *testing.T, message string) string {
	t.Helper()
	var buf bytes.Buffer
	enc := json.NewEncoder(&buf)
	enc.SetEscapeHTML(false)
	if err := enc.Encode(message); err != nil {
		t.Fatal(err)
	}
	return strings.TrimSuffix(buf.String(), "\n")
}

const (
	reFramePrefix   = "upstream rejected the call to "
	reFrameSuffix   = ": permission denied"
	reFrameCleanURL = "https://provider.invalid/v1/messages"
)

func reFrameKeepsDiagnosis(t *testing.T, body string) {
	t.Helper()
	for _, keep := range []string{"upstream rejected the call to", "permission denied", "provider.invalid"} {
		if !strings.Contains(body, keep) {
			t.Errorf("redaction removed %q, which is diagnostic, not secret:\n%s", keep, body)
		}
	}
}

func TestRedactEdgesAnthropicDataOnlyErrorFrame(t *testing.T) {
	frame := func(message string) string {
		return "data: {\"type\":\"error\",\"error\":{\"type\":\"api_error\",\"message\":" + reFrameQuote(t, message) + "}}\n\n"
	}

	t.Run("control_relayed_byte_for_byte", func(t *testing.T) {
		controlFrame := frame(reFramePrefix + reFrameCleanURL + reFrameSuffix)
		got := reAnthRelay(t, controlFrame)
		if !strings.HasPrefix(got.body, reAnthHead+controlFrame) {
			t.Errorf("stream not relayed as sent:\n got %q\nwant prefix %q", got.body, reAnthHead+controlFrame)
		}
	})

	base := reAnthRelay(t, frame(reFramePrefix+reFrameCleanURL+reFrameSuffix))
	for _, tc := range reAnthCredentialCases {
		t.Run(tc.name, func(t *testing.T) {
			got := reAnthRelay(t, frame(reFramePrefix+tc.url+reFrameSuffix))
			if strings.Contains(got.body, "SYNTH") {
				t.Errorf("the credential reached the client:\n%s", got.body)
			}
			if got.status != base.status || got.contentType != base.contentType {
				t.Errorf("status/content type = %d/%q, want %d/%q as without a credential",
					got.status, got.contentType, base.status, base.contentType)
			}
			if a, b := reAnthFrameNames(got.frames), reAnthFrameNames(base.frames); a != b {
				t.Errorf("events = %s, want %s as without a credential", a, b)
			}
			if !strings.HasPrefix(got.body, reAnthHead+"data: {\"type\":\"error\",\"error\":{\"type\":\"api_error\",\"message\":\"upstream rejected the call to https://") {
				t.Errorf("the error frame's framing or fields changed:\n%s", got.body)
			}
			reFrameKeepsDiagnosis(t, got.body)
		})
	}
}

func TestRedactEdgesAssistantsRunFailureRelay(t *testing.T) {
	shapes := []struct {
		name  string
		event func(message string) string
	}{
		{"thread_run_failed", func(message string) string {
			return "event: thread.run.failed\ndata: {\"id\":\"run_b3\",\"object\":\"thread.run\",\"status\":\"failed\",\"model\":\"gpt-4o\",\"last_error\":{\"code\":\"server_error\",\"message\":" +
				reFrameQuote(t, message) + "},\"usage\":null}\n\n"
		}},
		{"thread_run_step_failed", func(message string) string {
			return "event: thread.run.step.failed\ndata: {\"id\":\"step_b3\",\"object\":\"thread.run.step\",\"run_id\":\"run_b3\",\"status\":\"failed\",\"last_error\":{\"code\":\"server_error\",\"message\":" +
				reFrameQuote(t, message) + "}}\n\n"
		}},
		{"data_only_error", func(message string) string {
			return "data: {\"error\":{\"message\":" + reFrameQuote(t, message) + ",\"type\":\"server_error\",\"code\":\"server_error\"}}\n\n"
		}},
	}
	for _, shape := range shapes {
		t.Run(shape.name, func(t *testing.T) {
			t.Run("control_relayed_byte_for_byte", func(t *testing.T) {
				for _, message := range []string{"upstream overloaded, retry later", reFramePrefix + reFrameCleanURL + reFrameSuffix} {
					upstream := b3AsstRunCreated + shape.event(message)
					status, body := reAsstRelay(t, upstream)
					if status != 200 || body != upstream {
						t.Errorf("not relayed byte for byte (status %d)\n got: %q\nwant: %q", status, body, upstream)
					}
				}
			})
			baseUpstream := b3AsstRunCreated + shape.event(reFramePrefix+reFrameCleanURL+reFrameSuffix)
			baseStatus, baseBody := reAsstRelay(t, baseUpstream)
			for _, tc := range reAsstCases {
				t.Run(tc.name, func(t *testing.T) {
					status, body := reAsstRelay(t, b3AsstRunCreated+shape.event(reFramePrefix+tc.url+reFrameSuffix))
					if strings.Contains(body, "SYNTH") {
						t.Errorf("the credential reached the client:\n%s", body)
					}
					if status != baseStatus {
						t.Errorf("status = %d, want %d as without a credential", status, baseStatus)
					}
					if a, b := strings.Join(reAsstEventNames(body), ","), strings.Join(reAsstEventNames(baseBody), ","); a != b {
						t.Errorf("events = %s, want %s as without a credential", a, b)
					}
					// Everything before the credential's URL is as the upstream sent it.
					head := baseBody[:strings.Index(baseBody, reFrameCleanURL)+len("https://")]
					if !strings.HasPrefix(body, head) {
						t.Errorf("the event's framing or fields changed:\n got %q\nwant prefix %q", body, head)
					}
					reFrameKeepsDiagnosis(t, body)
				})
			}
		})
	}
}
