package server

// The native /v1/responses passthrough stream also relays an upstream failure
// that comes as a frame with no event: line and no "type":"error": a
// data-only {"error":{...}} frame (the shape OpenAI and compatible upstreams
// use for a failure mid-stream), an OpenAI-compatible {"object":"error",...}
// frame, and an untyped frame whose response carries the error. A URL
// credential in that error's text must not reach the client. Everything else
// (status, framing, field order, types, codes, ids and the diagnostic text
// around the credential) is as the upstream sent it, and a frame with no
// credential in it is relayed byte for byte.

import (
	"encoding/json"
	"net/http"
	"strings"
	"sync/atomic"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/streaming"
)

// rfRespUntypedShapes are the untyped error frames the upstream may send
// after reRespHead, each with message as its error text.
var rfRespUntypedShapes = []struct {
	name  string
	frame func(message string) string
}{
	{"data-only error object", func(message string) string {
		return "data: {\"error\":{\"message\":" + reRespJSONString(message) + ",\"type\":\"server_error\",\"param\":null,\"code\":\"server_error\"}}\n\n"
	}},
	{"data-only error object with a sequence number", func(message string) string {
		return "data: {\"sequence_number\":2,\"error\":{\"type\":\"invalid_request_error\",\"code\":\"invalid_api_key\",\"message\":" + reRespJSONString(message) + ",\"param\":null}}\n\n"
	}},
	{"data-only compatible error object", func(message string) string {
		return "data: {\"object\":\"error\",\"message\":" + reRespJSONString(message) + ",\"type\":\"BadRequestError\",\"param\":null,\"code\":400}\n\n"
	}},
	{"data-only failed response", func(message string) string {
		return "data: {\"sequence_number\":2,\"response\":{\"id\":\"resp_re1\",\"object\":\"response\",\"status\":\"failed\",\"model\":\"gpt-4o\",\"error\":{\"code\":\"server_error\",\"message\":" + reRespJSONString(message) + "}}}\n\n"
	}},
}

// rfRespRedactedFrame is frame as it should reach the client: the upstream's
// bytes with only the credential-bearing text redacted.
func rfRespRedactedFrame(frame string) string {
	return string(streaming.RedactEvent(streaming.Event{Raw: []byte(frame)}).Raw)
}

// rfRespFrameMessage is the error text an untyped frame carries.
func rfRespFrameMessage(t *testing.T, frame string) string {
	t.Helper()
	data, ok := strings.CutPrefix(strings.TrimSuffix(frame, "\n\n"), "data: ")
	if !ok {
		t.Fatalf("not a data-only frame: %q", frame)
	}
	messages := reRespMessages(t, data)
	if len(messages) != 1 {
		t.Fatalf("frame carries %d error texts, want 1: %q", len(messages), frame)
	}
	return messages[0]
}

func TestRedactFinalResponsesStreamUntypedErrorFrame(t *testing.T) {
	var script atomic.Pointer[string]
	upstream := reRespUpstream(t, &script)
	gateway := streamingGateway(t, upstream.URL, &metadataPostPlugin{})

	modes := []struct {
		name    string
		headers map[string]string
	}{
		{"relayed as read", nil},
		{"with metadata", map[string]string{"x-agentcc-include-metadata": "true"}},
	}
	controls := []string{
		"upstream overloaded, retry later",
		"upstream overloaded, retry later (https://provider.invalid/v1/messages)",
	}

	for _, mode := range modes {
		t.Run(mode.name, func(t *testing.T) {
			for _, shape := range rfRespUntypedShapes {
				t.Run(shape.name, func(t *testing.T) {
					for _, message := range controls {
						t.Run("control "+message, func(t *testing.T) {
							frame := shape.frame(message)
							script.Store(&frame)
							resp, body := postStream(t, gateway, b3ResponsesRoute, mode.headers)
							if resp.StatusCode != http.StatusOK {
								t.Fatalf("status = %d, want 200:\n%s", resp.StatusCode, body)
							}
							if want := reRespHead + frame; body != want {
								t.Errorf("control stream changed:\n got:  %q\n want: %q", body, want)
							}
						})
					}

					for _, tc := range reRespCases {
						if !tc.secret {
							continue
						}
						t.Run(tc.name, func(t *testing.T) {
							frame := shape.frame(tc.message)
							script.Store(&frame)

							wantFrame := rfRespRedactedFrame(frame)
							if wantFrame == frame || strings.Contains(wantFrame, reRespSecretMarker) {
								t.Fatalf("test setup: the redactor leaves the credential in %q", frame)
							}
							if got, want := rfRespFrameMessage(t, wantFrame), models.RedactCredentials(tc.message); got != want {
								t.Fatalf("test setup: redacted text %q, want %q", got, want)
							}

							resp, body := postStream(t, gateway, b3ResponsesRoute, mode.headers)

							if resp.StatusCode != http.StatusOK {
								t.Fatalf("status = %d, want the 200 the stream started with:\n%s", resp.StatusCode, body)
							}
							if ct := resp.Header.Get("Content-Type"); !strings.HasPrefix(ct, "text/event-stream") {
								t.Errorf("Content-Type = %q, want text/event-stream", ct)
							}
							if strings.Contains(body, reRespSecretMarker) {
								t.Errorf("the upstream's credential reached the client:\n%s", body)
							}
							if want := reRespHead + wantFrame; body != want {
								t.Errorf("stream is not the upstream's with only its credential removed:\n got:  %q\n want: %q", body, want)
							}
							frames := b3SSEFrames(body)
							if len(frames) != len(b3SSEFrames(reRespHead))+1 {
								t.Fatalf("client got %d events:\n%s", len(frames), body)
							}
							last := frames[len(frames)-1]
							if last.event != "" {
								t.Errorf("the error frame gained an event: line %q", last.event)
							}
							var payload map[string]any
							if err := json.Unmarshal([]byte(last.data), &payload); err != nil {
								t.Errorf("the error frame is not JSON (%v): %q", err, last.data)
							}
							for _, keep := range []string{"permission denied", "provider.invalid", "upstream rejected the call to"} {
								if !strings.Contains(last.data, keep) {
									t.Errorf("error text lost %q, which is diagnostic, not secret: %q", keep, last.data)
								}
							}
						})
					}
				})
			}
		})
	}
}
