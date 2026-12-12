package server

// The Assistants run stream relays the upstream's own "event: error" to the
// client. An upstream error message that carries a URL with a credential in it
// (a query key, a SAS signature, an access token, userinfo) must reach the
// client with the credential redacted, the diagnostic text kept, and the
// event's name, error type and code exactly as for the same error without a
// credential. An error without a credential is relayed byte for byte.

import (
	"bytes"
	"encoding/json"
	"io"
	"net/http"
	"strings"
	"testing"
)

// reAsstCleanURL is a credential-free URL on the same host, used for the
// baseline every credential case is compared against.
const reAsstCleanURL = "https://provider.invalid/v1/messages"

// reAsstCases are the URL forms that carry a synthetic credential.
var reAsstCases = []struct {
	name string
	url  string
}{
	{"key", "https://provider.invalid/v1beta/models/m:streamGenerateContent?alt=sse&key=SYNTHKEYvalue0001"},
	{"sig", "https://provider.invalid/blob/c?sv=2024-11-04&sig=SYNTHSIGvalue0002"},
	{"api_key", "https://provider.invalid/v1/chat?api_key=SYNTHAPIKEYvalue0003"},
	{"access_token", "https://provider.invalid/v1/files?access_token=SYNTHACCESSvalue0004"},
	{"user_pass", "https://svc-account:SYNTHPASSvalue0005@provider.invalid/v1/messages"},
	{"user_only", "https://SYNTHUSERTOKENvalue0006@provider.invalid/v1/messages"},
	{"bad_percent_escape", "https://provider.invalid/v1/x?key=SYNTHBADESCvalue0007&q=%zz"},
}

// reAsstErrorEvent is the upstream's error event for message, encoded the way
// OpenAI writes it (no HTML escaping, so '&' stays '&').
func reAsstErrorEvent(t *testing.T, message string) string {
	t.Helper()
	var buf bytes.Buffer
	enc := json.NewEncoder(&buf)
	enc.SetEscapeHTML(false)
	payload := map[string]any{"error": map[string]any{
		"message": message,
		"type":    "server_error",
		"code":    "server_error",
	}}
	if err := enc.Encode(payload); err != nil {
		t.Fatalf("encode: %v", err)
	}
	return "event: error\ndata: " + strings.TrimSuffix(buf.String(), "\n") + "\n\n"
}

// reAsstUpstreamStream is the whole stream the upstream writes: the run is
// created, then the upstream reports an error.
func reAsstUpstreamStream(t *testing.T, message string) string {
	return b3AsstRunCreated + reAsstErrorEvent(t, message)
}

// reAsstRelay drives a streamed run through the real router against an
// upstream that writes upstream, and returns the status and body the client
// received.
func reAsstRelay(t *testing.T, upstream string) (int, string) {
	t.Helper()
	srv, _ := b3AsstStreamGateway(t, func(w http.ResponseWriter, _ *http.Request) {
		io.WriteString(w, upstream)
		w.(http.Flusher).Flush()
	})
	w := b3AsstRunStream(t, srv, nil)
	return w.Code, w.Body.String()
}

// reAsstErrorFields parses the last event of body, which must be an error
// event, into its error object's fields.
func reAsstErrorFields(t *testing.T, body string) (event, typ, code, message string) {
	t.Helper()
	frames := b3AsstSSEFrames(body)
	if len(frames) == 0 {
		t.Fatalf("no events in the stream:\n%s", body)
	}
	last := frames[len(frames)-1]
	var payload struct {
		Error struct {
			Type    string `json:"type"`
			Code    string `json:"code"`
			Message string `json:"message"`
		} `json:"error"`
	}
	if err := json.Unmarshal([]byte(last.data), &payload); err != nil {
		t.Fatalf("error event's data is not an error object: %q (%v)", last.data, err)
	}
	return last.event, payload.Error.Type, payload.Error.Code, payload.Error.Message
}

// reAsstEventNames is the sequence of event names in body.
func reAsstEventNames(body string) []string {
	var names []string
	for _, f := range b3AsstSSEFrames(body) {
		names = append(names, f.event)
	}
	return names
}

func TestRedactEdgesAssistantsStreamErrorRelay(t *testing.T) {
	const prefix = "upstream rejected the call to "
	const suffix = ": permission denied"

	t.Run("control_no_credential", func(t *testing.T) {
		for _, message := range []string{
			"upstream overloaded, retry later",
			prefix + reAsstCleanURL + suffix,
		} {
			upstream := reAsstUpstreamStream(t, message)
			status, body := reAsstRelay(t, upstream)
			if status != http.StatusOK {
				t.Fatalf("status = %d, want 200:\n%s", status, body)
			}
			if body != upstream {
				t.Errorf("stream not relayed byte for byte\n got: %q\nwant: %q", body, upstream)
			}
			if _, _, _, got := reAsstErrorFields(t, body); got != message {
				t.Errorf("error message = %q, want %q unchanged", got, message)
			}
		}
	})

	// The baseline: the same error, its URL without a credential.
	baseStatus, baseBody := reAsstRelay(t, reAsstUpstreamStream(t, prefix+reAsstCleanURL+suffix))
	baseEvent, baseType, baseCode, _ := reAsstErrorFields(t, baseBody)
	baseNames := reAsstEventNames(baseBody)

	for _, tc := range reAsstCases {
		t.Run(tc.name, func(t *testing.T) {
			status, body := reAsstRelay(t, reAsstUpstreamStream(t, prefix+tc.url+suffix))

			if strings.Contains(body, "SYNTH") {
				t.Errorf("the credential reached the client:\n%s", body)
			}
			if status != baseStatus {
				t.Errorf("status = %d, want %d as without a credential", status, baseStatus)
			}
			if !strings.HasSuffix(body, "\n\n") {
				t.Errorf("stream did not end on a whole event:\n%s", body)
			}
			if got := reAsstEventNames(body); strings.Join(got, ",") != strings.Join(baseNames, ",") {
				t.Errorf("events = %q, want %q as without a credential", got, baseNames)
			}
			event, typ, code, message := reAsstErrorFields(t, body)
			if event != baseEvent || typ != baseType || code != baseCode {
				t.Errorf("error event/type/code = %q/%q/%q, want %q/%q/%q as without a credential",
					event, typ, code, baseEvent, baseType, baseCode)
			}
			for _, keep := range []string{"upstream rejected the call to", "permission denied", "provider.invalid"} {
				if !strings.Contains(message, keep) {
					t.Errorf("redaction removed %q, which is diagnostic, not secret: %q", keep, message)
				}
			}
		})
	}
}
