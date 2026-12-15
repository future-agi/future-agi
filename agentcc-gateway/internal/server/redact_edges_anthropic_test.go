package server

// The native Anthropic passthrough stream (/v1/messages, stream=true) relays
// an "event: error" the upstream sends in its own stream. A credential the
// upstream put in that error's text (a URL with key=, sig=, api_key=,
// access_token= or userinfo) must not reach the client; the event's framing,
// its name, its JSON type and error type, and the diagnostic text around the
// credential must reach it unchanged. An error with no credential in it is
// relayed byte for byte.

import (
	"bytes"
	"encoding/json"
	"io"
	"net/http"
	"net/http/httptest"
	"sort"
	"strings"
	"testing"
)

// reAnthHead is what the upstream streams before its error event.
const reAnthHead = "event: message_start\ndata: {\"type\":\"message_start\",\"message\":{\"id\":\"msg_1\",\"type\":\"message\",\"role\":\"assistant\",\"model\":\"claude-sonnet-5-5\",\"content\":[],\"usage\":{\"input_tokens\":5,\"output_tokens\":1}}}\n\n" +
	"event: content_block_start\ndata: {\"type\":\"content_block_start\",\"index\":0,\"content_block\":{\"type\":\"text\",\"text\":\"\"}}\n\n" +
	"event: content_block_delta\ndata: {\"type\":\"content_block_delta\",\"index\":0,\"delta\":{\"type\":\"text_delta\",\"text\":\"hi\"}}\n\n"

// reAnthErrorEvent is the upstream's error event carrying message, laid out
// as Anthropic sends it ("type" first, "&" not HTML-escaped).
func reAnthErrorEvent(t *testing.T, message string) string {
	t.Helper()
	var quoted bytes.Buffer
	enc := json.NewEncoder(&quoted)
	enc.SetEscapeHTML(false)
	if err := enc.Encode(message); err != nil {
		t.Fatal(err)
	}
	return "event: error\ndata: {\"type\":\"error\",\"error\":{\"type\":\"api_error\",\"message\":" +
		strings.TrimSuffix(quoted.String(), "\n") + "}}\n\n"
}

// reAnthUpstream answers the native messages stream with reAnthHead, then
// errorEvent, then closes the body.
func reAnthUpstream(t *testing.T, errorEvent string) *httptest.Server {
	t.Helper()
	ts := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if !strings.HasSuffix(r.URL.Path, "/messages") {
			io.WriteString(w, `{"data":[]}`) // the startup connectivity check
			return
		}
		io.Copy(io.Discard, r.Body)
		w.Header().Set("Content-Type", "text/event-stream")
		w.WriteHeader(http.StatusOK)
		io.WriteString(w, reAnthHead)
		w.(http.Flusher).Flush()
		io.WriteString(w, errorEvent)
		w.(http.Flusher).Flush()
	}))
	t.Cleanup(ts.Close)
	return ts
}

// reAnthRelayed is what the client saw for one upstream error event.
type reAnthRelayed struct {
	status      int
	contentType string
	body        string
	frames      []b3AnthFrame
}

func reAnthRelay(t *testing.T, errorEvent string) reAnthRelayed {
	t.Helper()
	upstream := reAnthUpstream(t, errorEvent)
	gateway := b3AnthStreamingGateway(t, upstream.URL)
	resp, body := b3AnthPostStream(t, gateway, b3AnthNativeRoute, nil)
	return reAnthRelayed{
		status:      resp.StatusCode,
		contentType: resp.Header.Get("Content-Type"),
		body:        body,
		frames:      b3AnthFrames(body),
	}
}

// reAnthErrorShape is the parsed last event of a relayed stream.
type reAnthErrorShape struct {
	event, jsonType, errorType, message string
	keys, errorKeys                     string
}

func reAnthLastError(t *testing.T, got reAnthRelayed) reAnthErrorShape {
	t.Helper()
	if len(got.frames) == 0 {
		t.Fatalf("no events relayed:\n%s", got.body)
	}
	last := got.frames[len(got.frames)-1]
	var raw map[string]json.RawMessage
	if err := json.Unmarshal([]byte(last.data), &raw); err != nil {
		t.Fatalf("last relayed event is not JSON: %v\n%s", err, got.body)
	}
	var payload struct {
		Type  string `json:"type"`
		Error struct {
			Type    string `json:"type"`
			Message string `json:"message"`
		} `json:"error"`
	}
	if err := json.Unmarshal([]byte(last.data), &payload); err != nil {
		t.Fatalf("last relayed event is not an error payload: %v\n%s", err, got.body)
	}
	var errRaw map[string]json.RawMessage
	_ = json.Unmarshal(raw["error"], &errRaw)
	return reAnthErrorShape{
		event:     last.event,
		jsonType:  payload.Type,
		errorType: payload.Error.Type,
		message:   payload.Error.Message,
		keys:      reAnthKeys(raw),
		errorKeys: reAnthKeys(errRaw),
	}
}

func reAnthKeys(m map[string]json.RawMessage) string {
	keys := make([]string, 0, len(m))
	for k := range m {
		keys = append(keys, k)
	}
	sort.Strings(keys)
	return strings.Join(keys, ",")
}

func reAnthFrameNames(frames []b3AnthFrame) string {
	names := make([]string, len(frames))
	for i, f := range frames {
		names[i] = f.event
	}
	return strings.Join(names, ",")
}

// reAnthCase is one upstream error text, with a URL in one credential form.
type reAnthCase struct {
	name string
	url  string
}

var reAnthCredentialCases = []reAnthCase{
	{"key query value", "https://provider.invalid/v1beta/models/m:streamGenerateContent?alt=sse&key=SYNTHKEYvalue0001"},
	{"sig query value", "https://provider.invalid/blob/c?sv=2024-11-04&sig=SYNTHSIGvalue0002"},
	{"api_key query value", "https://provider.invalid/v1/chat?api_key=SYNTHAPIKEYvalue0003"},
	{"access_token query value", "https://provider.invalid/v1/files?access_token=SYNTHACCESSvalue0004"},
	{"user and password userinfo", "https://svc-account:SYNTHPASSvalue0005@provider.invalid/v1/messages"},
	{"token as the userinfo", "https://SYNTHUSERTOKENvalue0006@provider.invalid/v1/messages"},
	{"query with a bad escape", "https://provider.invalid/v1/x?key=SYNTHBADESCvalue0007&q=%zz"},
}

func TestRedactEdgesAnthropicStreamErrorRelay(t *testing.T) {
	// The control: an error with no credential in it, relayed as sent.
	const controlMessage = "upstream overloaded, retry later: https://provider.invalid/v1/messages"
	controlEvent := reAnthErrorEvent(t, controlMessage)
	control := reAnthRelay(t, controlEvent)
	controlShape := reAnthLastError(t, control)

	t.Run("control without a credential is relayed byte for byte", func(t *testing.T) {
		if control.status != http.StatusOK {
			t.Errorf("status %d, want 200", control.status)
		}
		if !strings.HasPrefix(control.contentType, "text/event-stream") {
			t.Errorf("content type %q, want text/event-stream", control.contentType)
		}
		if control.body != reAnthHead+controlEvent {
			t.Errorf("stream not relayed as sent:\n got %q\nwant %q", control.body, reAnthHead+controlEvent)
		}
		if !strings.HasSuffix(control.body, controlEvent) {
			t.Errorf("error event not relayed byte for byte:\n got %q\nwant suffix %q", control.body, controlEvent)
		}
		if controlShape.event != "error" || controlShape.jsonType != "error" || controlShape.errorType != "api_error" {
			t.Errorf("control error event = %+v", controlShape)
		}
		if controlShape.message != controlMessage {
			t.Errorf("control message %q, want %q", controlShape.message, controlMessage)
		}
	})

	for _, tc := range reAnthCredentialCases {
		t.Run(tc.name, func(t *testing.T) {
			message := "upstream rejected the call to " + tc.url + ": permission denied"
			got := reAnthRelay(t, reAnthErrorEvent(t, message))

			if strings.Contains(got.body, "SYNTH") {
				t.Errorf("credential relayed to the client:\n%s", got.body)
			}

			if got.status != control.status {
				t.Errorf("status %d, want %d as without a credential", got.status, control.status)
			}
			if got.contentType != control.contentType {
				t.Errorf("content type %q, want %q as without a credential", got.contentType, control.contentType)
			}
			if !strings.HasPrefix(got.body, reAnthHead) {
				t.Errorf("the events before the error were not relayed as sent:\n%s", got.body)
			}
			if names, want := reAnthFrameNames(got.frames), reAnthFrameNames(control.frames); names != want {
				t.Errorf("event sequence %q, want %q as without a credential", names, want)
			}
			if !strings.HasSuffix(got.body, "\n\n") || !strings.Contains(got.body, "\nevent: error\ndata: ") {
				t.Errorf("error event framing changed:\n%q", got.body)
			}

			shape := reAnthLastError(t, got)
			if shape.event != controlShape.event {
				t.Errorf("event name %q, want %q", shape.event, controlShape.event)
			}
			if shape.jsonType != controlShape.jsonType {
				t.Errorf("JSON type %q, want %q", shape.jsonType, controlShape.jsonType)
			}
			if shape.errorType != controlShape.errorType {
				t.Errorf("error type %q, want %q", shape.errorType, controlShape.errorType)
			}
			if shape.keys != controlShape.keys || shape.errorKeys != controlShape.errorKeys {
				t.Errorf("payload keys %q / %q, want %q / %q", shape.keys, shape.errorKeys, controlShape.keys, controlShape.errorKeys)
			}
			for _, keep := range []string{"upstream rejected the call to", "permission denied", "provider.invalid"} {
				if !strings.Contains(shape.message, keep) {
					t.Errorf("diagnostic text %q lost from message %q", keep, shape.message)
				}
			}
		})
	}
}
