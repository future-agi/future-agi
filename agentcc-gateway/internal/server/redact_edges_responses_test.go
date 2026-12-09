package server

// Sink 2c: the native /v1/responses passthrough stream relays the upstream's
// own failure (a response.failed event, an error event) as the upstream sent
// it. When the upstream's error text carries a URL with a credential in it
// (a key, a signature, a token or a password), that credential must not
// reach the client; the rest of the event (its name, type, code, the
// diagnostic text and the stream's framing) must be what it would be for the
// same error without a credential. Both relay paths are driven: without
// x-agentcc-include-metadata the event is written as it is read, and with it
// the terminal event is held for the metadata and written after the
// post-plugins, together with whatever followed it.

import (
	"bytes"
	"encoding/json"
	"io"
	"net/http"
	"net/http/httptest"
	"reflect"
	"strings"
	"sync/atomic"
	"testing"
)

// reRespHead is what the fake upstream sends before its failure.
const reRespHead = "event: response.created\ndata: {\"type\":\"response.created\",\"sequence_number\":0,\"response\":{\"id\":\"resp_re1\",\"status\":\"in_progress\",\"model\":\"gpt-4o\"}}\n\n" +
	"event: response.output_text.delta\ndata: {\"type\":\"response.output_text.delta\",\"sequence_number\":1,\"delta\":\"hi\"}\n\n"

// reRespSecretMarker is the prefix every synthetic credential starts with.
const reRespSecretMarker = "SYNTH"

// reRespJSONString is s as a JSON string, with no HTML escaping, so the
// upstream's bytes carry the URL as a provider would write it.
func reRespJSONString(s string) string {
	var buf bytes.Buffer
	enc := json.NewEncoder(&buf)
	enc.SetEscapeHTML(false)
	_ = enc.Encode(s)
	return strings.TrimRight(buf.String(), "\n")
}

// reRespFailedEvent is the upstream's response.failed event with message.
func reRespFailedEvent(message string) string {
	return "event: response.failed\ndata: {\"type\":\"response.failed\",\"sequence_number\":2,\"response\":{\"id\":\"resp_re1\",\"object\":\"response\",\"status\":\"failed\",\"model\":\"gpt-4o\",\"error\":{\"code\":\"server_error\",\"message\":" +
		reRespJSONString(message) + "}}}\n\n"
}

// reRespErrorEvent is the upstream's error event with message.
func reRespErrorEvent(message string) string {
	return "event: error\ndata: {\"type\":\"error\",\"code\":\"server_error\",\"message\":" +
		reRespJSONString(message) + ",\"param\":null}\n\n"
}

// reRespShape is how the upstream's stream fails after its head.
type reRespShape struct {
	name   string
	events func(message string) string
}

var reRespShapes = []reRespShape{
	{"response failed", reRespFailedEvent},
	{"error event", reRespErrorEvent},
	{"response failed then error event", func(message string) string {
		return reRespFailedEvent(message) + reRespErrorEvent(message)
	}},
}

// reRespCase is one error text the upstream reports.
type reRespCase struct {
	name    string
	message string
	secret  bool // the message carries a credential
}

var reRespCases = []reRespCase{
	{"key", "upstream rejected the call to https://provider.invalid/v1beta/models/m:streamGenerateContent?alt=sse&key=SYNTHKEYvalue0001: permission denied", true},
	{"sig", "upstream rejected the call to https://provider.invalid/blob/c?sv=2024-11-04&sig=SYNTHSIGvalue0002: permission denied", true},
	{"api_key", "upstream rejected the call to https://provider.invalid/v1/chat?api_key=SYNTHAPIKEYvalue0003: permission denied", true},
	{"access_token", "upstream rejected the call to https://provider.invalid/v1/files?access_token=SYNTHACCESSvalue0004: permission denied", true},
	{"user and password", "upstream rejected the call to https://svc-account:SYNTHPASSvalue0005@provider.invalid/v1/messages: permission denied", true},
	{"user only", "upstream rejected the call to https://SYNTHUSERTOKENvalue0006@provider.invalid/v1/messages: permission denied", true},
	{"bad percent escape", "upstream rejected the call to https://provider.invalid/v1/x?key=SYNTHBADESCvalue0007&q=%zz: permission denied", true},
	{"control", "upstream overloaded, retry later (https://provider.invalid/v1/messages)", false},
}

// reRespUpstream is a Responses upstream that fails each stream with what
// script holds when the call arrives.
func reRespUpstream(t *testing.T, script *atomic.Pointer[string]) *httptest.Server {
	t.Helper()
	ts := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if !strings.HasSuffix(r.URL.Path, "/responses") {
			io.WriteString(w, `{"data":[]}`) // the startup connectivity check
			return
		}
		_, _ = io.Copy(io.Discard, r.Body)
		w.Header().Set("Content-Type", "text/event-stream")
		w.WriteHeader(http.StatusOK)
		io.WriteString(w, reRespHead)
		w.(http.Flusher).Flush()
		if s := script.Load(); s != nil {
			io.WriteString(w, *s)
		}
		w.(http.Flusher).Flush()
	}))
	t.Cleanup(ts.Close)
	return ts
}

// reRespPayload is an event's data as JSON, without the parts that may differ
// from the upstream's: the error text (redaction may rewrite it) when
// dropMessages is set, and the gateway's agentcc_metadata.
func reRespPayload(t *testing.T, data string, dropMessages bool) map[string]any {
	t.Helper()
	var payload map[string]any
	if err := json.Unmarshal([]byte(data), &payload); err != nil {
		t.Fatalf("event data is not JSON (%v): %q", err, data)
	}
	delete(payload, "agentcc_metadata")
	if dropMessages {
		delete(payload, "message")
		if e, ok := payload["error"].(map[string]any); ok {
			delete(e, "message")
		}
		if resp, ok := payload["response"].(map[string]any); ok {
			if e, ok := resp["error"].(map[string]any); ok {
				delete(e, "message")
			}
		}
	}
	return payload
}

// reRespMessages is the error text an event carries, wherever it carries it.
func reRespMessages(t *testing.T, data string) []string {
	t.Helper()
	var payload struct {
		Message  *string                    `json:"message"`
		Error    *struct{ Message *string } `json:"error"`
		Response *struct {
			Error *struct{ Message *string } `json:"error"`
		} `json:"response"`
	}
	if err := json.Unmarshal([]byte(data), &payload); err != nil {
		t.Fatalf("event data is not JSON (%v): %q", err, data)
	}
	var out []string
	if payload.Message != nil {
		out = append(out, *payload.Message)
	}
	if payload.Error != nil && payload.Error.Message != nil {
		out = append(out, *payload.Error.Message)
	}
	if payload.Response != nil && payload.Response.Error != nil && payload.Response.Error.Message != nil {
		out = append(out, *payload.Response.Error.Message)
	}
	return out
}

func TestRedactEdgesResponsesStreamFailureRelay(t *testing.T) {
	var script atomic.Pointer[string]
	upstream := reRespUpstream(t, &script)
	gateway := streamingGateway(t, upstream.URL, &metadataPostPlugin{})

	modes := []struct {
		name     string
		headers  map[string]string
		metadata bool
	}{
		{"relayed as read", nil, false},
		{"terminal held for metadata", map[string]string{"x-agentcc-include-metadata": "true"}, true},
	}

	for _, mode := range modes {
		t.Run(mode.name, func(t *testing.T) {
			for _, shape := range reRespShapes {
				t.Run(shape.name, func(t *testing.T) {
					for _, tc := range reRespCases {
						t.Run(tc.name, func(t *testing.T) {
							failure := shape.events(tc.message)
							sent := reRespHead + failure
							script.Store(&failure)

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
							if !strings.HasPrefix(body, reRespHead) {
								t.Errorf("the events before the failure were not relayed as sent:\n%s", body)
							}
							if !strings.HasSuffix(body, "\n\n") {
								t.Errorf("the stream does not end on a whole event:\n%q", body)
							}

							want := b3SSEFrames(sent)
							got := b3SSEFrames(body)
							if len(got) != len(want) {
								t.Fatalf("client got %d events, upstream sent %d:\n%s", len(got), len(want), body)
							}
							for i := range want {
								if got[i].event != want[i].event {
									t.Errorf("event %d is %q, upstream sent %q", i, got[i].event, want[i].event)
								}
								// Name, type, code, status, ids: all as the upstream sent them.
								if g, w := reRespPayload(t, got[i].data, true), reRespPayload(t, want[i].data, true); !reflect.DeepEqual(g, w) {
									t.Errorf("event %d %q changed beyond its error text:\n got:  %v\n want: %v", i, want[i].event, g, w)
								}
								wantMessages := reRespMessages(t, want[i].data)
								gotMessages := reRespMessages(t, got[i].data)
								if len(gotMessages) != len(wantMessages) {
									t.Errorf("event %d carries %d error texts, upstream sent %d", i, len(gotMessages), len(wantMessages))
									continue
								}
								for j, m := range gotMessages {
									if !tc.secret {
										if m != wantMessages[j] {
											t.Errorf("event %d error text rewritten:\n got:  %q\n want: %q", i, m, wantMessages[j])
										}
										continue
									}
									for _, keep := range []string{"permission denied", "provider.invalid", "upstream rejected the call to"} {
										if !strings.Contains(m, keep) {
											t.Errorf("event %d error text lost %q, which is diagnostic, not secret: %q", i, keep, m)
										}
									}
								}
							}

							// Which relay path wrote the terminal event.
							for _, frame := range got {
								if frame.event != "response.failed" {
									continue
								}
								hasMeta := strings.Contains(frame.data, `"agentcc_metadata"`)
								if hasMeta != mode.metadata {
									t.Errorf("response.failed carries agentcc_metadata = %v, want %v: %q", hasMeta, mode.metadata, frame.data)
								}
							}

							if !tc.secret {
								// The control is relayed byte for byte: the whole
								// stream as sent, or with metadata, everything but
								// the metadata the gateway adds to the terminal event.
								if !mode.metadata {
									if body != sent {
										t.Errorf("control stream changed:\n got:  %q\n want: %q", body, sent)
									}
								} else {
									for i := range want {
										if want[i].event == "response.failed" {
											continue
										}
										if got[i] != want[i] {
											t.Errorf("control event %d changed:\n got:  %q\n want: %q", i, got[i], want[i])
										}
									}
									if !strings.Contains(body, reRespJSONString(tc.message)) {
										t.Errorf("control error text not relayed byte for byte:\n%s", body)
									}
								}
							}
						})
					}
				})
			}
		})
	}
}
