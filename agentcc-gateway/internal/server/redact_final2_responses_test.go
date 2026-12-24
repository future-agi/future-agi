package server

// The native /v1/responses passthrough relays more of the upstream's failure
// text than its error events and error objects:
//
//   - a stream body that is not SSE at all (a JSON error object, a proxy's
//     plain-text or HTML error page);
//   - a data-only frame whose error text is under another key (plain text,
//     {"message","code"}, {"detail"}, {"error":null,"message"});
//   - a typed error frame under an event: name the relay does not expect
//     (event: message carrying "type":"error");
//   - a successful stream's per-item error string (a failed remote MCP call's
//     mcp_call or mcp_list_tools item), on response.output_item.done and on
//     the terminal response.completed the metadata header holds, and what
//     follows that terminal;
//   - a non-stream 200 body that is an error object rather than a response
//     ({"object":"error","message"}, {"detail"}).
//
// A URL credential in that text must not reach the client. Every other byte
// (status, framing, event names, types, codes, ids, the diagnostic text) is
// as the upstream sent it, a frame or body with no credential is relayed byte
// for byte, and the model's own output in a Responses event is never touched.

import (
	"bytes"
	"encoding/json"
	"fmt"
	"net/http"
	"strings"
	"sync/atomic"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/models"
)

// rf2RespShape is one way the upstream sends its error text after reRespHead.
type rf2RespShape struct {
	name   string
	frames func(message string) string
}

// rf2RespMCPCallItem is a failed remote MCP call as a Responses output item.
func rf2RespMCPCallItem(message string) string {
	return `{"id":"mcp_re1","type":"mcp_call","server_label":"docs","name":"search","arguments":"{}","output":null,"error":` + reRespJSONString(message) + `}`
}

// rf2RespMCPListItem is a failed remote MCP tool listing as an output item.
func rf2RespMCPListItem(message string) string {
	return `{"id":"mcpl_re1","type":"mcp_list_tools","server_label":"docs","tools":[],"error":` + reRespJSONString(message) + `}`
}

// rf2RespDone is a minimal terminal response.completed event for streams that
// test redaction on mid-stream events before the stream finishes normally.
const rf2RespDone = "event: response.completed\ndata: {\"type\":\"response.completed\",\"sequence_number\":3,\"response\":{\"id\":\"resp_re1\",\"object\":\"response\",\"status\":\"completed\",\"model\":\"gpt-4o\",\"output\":[],\"usage\":{\"input_tokens\":1,\"output_tokens\":1,\"total_tokens\":2}}}\n\n"

// rf2RespCompleted is a response.completed event whose output carries item.
func rf2RespCompleted(item string) string {
	return "event: response.completed\ndata: {\"type\":\"response.completed\",\"sequence_number\":3,\"response\":{\"id\":\"resp_re1\",\"object\":\"response\",\"status\":\"completed\",\"model\":\"gpt-4o\",\"output\":[" +
		item + "],\"usage\":{\"input_tokens\":1,\"output_tokens\":1,\"total_tokens\":2}}}\n\n"
}

var rf2RespShapes = []rf2RespShape{
	// Not SSE at all.
	{"non-SSE JSON error object", func(m string) string {
		return `{"error":{"message":` + reRespJSONString(m) + `,"type":"server_error","code":"server_error"}}` + "\n"
	}},
	{"non-SSE plain-text proxy error", func(m string) string {
		return "Bad Gateway: " + m + "\n"
	}},
	{"non-SSE HTML proxy error", func(m string) string {
		return "<html><body><h1>502 Bad Gateway</h1><p>" + m + "</p></body></html>\n"
	}},
	// Data-only frames with no non-null "error".
	{"data-only plain text", func(m string) string {
		return "data: upstream error: " + m + "\n\n"
	}},
	{"data-only message and code", func(m string) string {
		return `data: {"message":` + reRespJSONString(m) + `,"code":500}` + "\n\n"
	}},
	{"data-only detail", func(m string) string {
		return `data: {"detail":` + reRespJSONString(m) + `}` + "\n\n"
	}},
	{"data-only null error with message", func(m string) string {
		return `data: {"error":null,"message":` + reRespJSONString(m) + `}` + "\n\n"
	}},
	// A typed error frame under an unexpected event: name.
	{"typed error under event message", func(m string) string {
		return "event: message\ndata: {\"type\":\"error\",\"code\":\"server_error\",\"message\":" + reRespJSONString(m) + ",\"param\":null}\n\n"
	}},
	// Per-item error strings inside a successful stream.
	{"mcp_call item error on output_item.done", func(m string) string {
		return "event: response.output_item.done\ndata: {\"type\":\"response.output_item.done\",\"sequence_number\":2,\"output_index\":0,\"item\":" + rf2RespMCPCallItem(m) + "}\n\n" + rf2RespDone
	}},
	{"data-only mcp_call item error on output_item.done", func(m string) string {
		return "data: {\"type\":\"response.output_item.done\",\"sequence_number\":2,\"output_index\":0,\"item\":" + rf2RespMCPCallItem(m) + "}\n\n" + rf2RespDone
	}},
	{"mcp_list_tools item error on output_item.done", func(m string) string {
		return "event: response.output_item.done\ndata: {\"type\":\"response.output_item.done\",\"sequence_number\":2,\"output_index\":0,\"item\":" + rf2RespMCPListItem(m) + "}\n\n" + rf2RespDone
	}},
	// The terminal event the metadata header holds, and what follows it.
	{"completed with failed mcp_list_tools", func(m string) string {
		return rf2RespCompleted(rf2RespMCPListItem(m))
	}},
	{"detail frame after completed", func(m string) string {
		return rf2RespCompleted(rf2RespMCPCallItem("tool timed out")) + `data: {"detail":` + reRespJSONString(m) + `}` + "\n\n"
	}},
}

// rf2RespStripMetadata is body without the agentcc_metadata field the gateway
// splices into the terminal event's payload.
func rf2RespStripMetadata(t *testing.T, body string) string {
	t.Helper()
	const field = `,"agentcc_metadata":`
	for {
		i := strings.Index(body, field)
		if i < 0 {
			return body
		}
		dec := json.NewDecoder(strings.NewReader(body[i+len(field):]))
		var v json.RawMessage
		if err := dec.Decode(&v); err != nil {
			t.Fatalf("agentcc_metadata is not JSON (%v): %q", err, body[i:])
		}
		body = body[:i] + body[i+len(field)+int(dec.InputOffset()):]
	}
}

func rf2RespModes() []struct {
	name    string
	headers map[string]string
} {
	return []struct {
		name    string
		headers map[string]string
	}{
		{"relayed as read", nil},
		{"with metadata", map[string]string{"x-agentcc-include-metadata": "true"}},
	}
}

func TestRedactFinal2ResponsesStreamOtherErrorText(t *testing.T) {
	var script atomic.Pointer[string]
	upstream := reRespUpstream(t, &script)
	gateway := streamingGateway(t, upstream.URL, &metadataPostPlugin{})

	for _, mode := range rf2RespModes() {
		t.Run(mode.name, func(t *testing.T) {
			for _, shape := range rf2RespShapes {
				t.Run(shape.name, func(t *testing.T) {
					for _, tc := range reRespCases {
						t.Run(tc.name, func(t *testing.T) {
							frames := shape.frames(tc.message)
							script.Store(&frames)
							want := reRespHead + shape.frames(models.RedactCredentials(tc.message))
							if tc.secret == (want == reRespHead+frames) || strings.Contains(want, reRespSecretMarker) {
								t.Fatalf("test setup: the redactor does not treat %q as expected", tc.message)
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
							if got := rf2RespStripMetadata(t, body); got != want {
								t.Errorf("stream is not the upstream's with only its credential removed:\n got:  %q\n want: %q", got, want)
							}
							if tc.secret {
								for _, keep := range []string{"permission denied", "provider.invalid", "upstream rejected the call to"} {
									if !strings.Contains(body, keep) {
										t.Errorf("error text lost %q, which is diagnostic, not secret:\n%s", keep, body)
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

// The model's own output in a Responses event is relayed as generated, a URL
// in it included: only error text is the upstream's to redact.
func TestRedactFinal2ResponsesStreamModelTextKept(t *testing.T) {
	var script atomic.Pointer[string]
	upstream := reRespUpstream(t, &script)
	gateway := streamingGateway(t, upstream.URL, &metadataPostPlugin{})

	text := "see https://docs.provider.invalid/guide?key=MODELTEXTvalue and https://provider.invalid/v1/x"
	outputs := []struct{ name, frames string }{
		{"output_text delta", "event: response.output_text.delta\ndata: {\"type\":\"response.output_text.delta\",\"sequence_number\":2,\"delta\":" + reRespJSONString(text) + "}\n\n" + rf2RespDone},
		{"data-only output_text delta", "data: {\"type\":\"response.output_text.delta\",\"sequence_number\":2,\"delta\":" + reRespJSONString(text) + "}\n\n" + rf2RespDone},
		{"completed message", rf2RespCompleted(`{"id":"msg_re1","type":"message","role":"assistant","content":[{"type":"output_text","text":` + reRespJSONString(text) + `,"annotations":[]}]}`)},
		{"completed mcp_call output", rf2RespCompleted(`{"id":"mcp_re1","type":"mcp_call","server_label":"docs","name":"search","arguments":"{}","output":` + reRespJSONString(text) + `,"error":null}`)},
	}
	for _, mode := range rf2RespModes() {
		t.Run(mode.name, func(t *testing.T) {
			for _, out := range outputs {
				t.Run(out.name, func(t *testing.T) {
					frames := out.frames
					script.Store(&frames)
					resp, body := postStream(t, gateway, b3ResponsesRoute, mode.headers)
					if resp.StatusCode != http.StatusOK {
						t.Fatalf("status = %d, want 200:\n%s", resp.StatusCode, body)
					}
					if got, want := rf2RespStripMetadata(t, body), reRespHead+frames; got != want {
						t.Errorf("model output changed:\n got:  %q\n want: %q", got, want)
					}
				})
			}
		})
	}
}

// rf2RespNonstreamBodies are non-stream 200 bodies that are an upstream error,
// not a response, each carrying message.
var rf2RespNonstreamBodies = []struct {
	name string
	body func(message string) string
}{
	{"compatible error object", func(m string) string {
		return `{"object":"error","message":` + reRespJSONString(m) + `,"type":"BadRequestError","param":null,"code":400}`
	}},
	{"detail", func(m string) string {
		return `{"detail":` + reRespJSONString(m) + `}`
	}},
}

func TestRedactFinal2ResponsesNonstreamErrorBody(t *testing.T) {
	var script atomic.Pointer[string]
	srv := rnsResponsesGateway(t, &script)

	for _, shape := range rf2RespNonstreamBodies {
		for _, tc := range rnsCases() {
			t.Run(shape.name+"/"+tc.name, func(t *testing.T) {
				upstream := shape.body(tc.message)
				script.Store(&upstream)
				created := objCall(t, srv, http.MethodPost, "/v1/responses", objKeyA, `{"model":"gpt-4o","input":"hi"}`, nil)
				rnsCheck(t, "POST /v1/responses", created, upstream, tc)
			})
		}
	}
}

// A response's own output (the model's text, a successful tool's output) is
// served as generated, a URL in it included.
func TestRedactFinal2ResponsesNonstreamModelTextKept(t *testing.T) {
	var script atomic.Pointer[string]
	srv := rnsResponsesGateway(t, &script)

	text := "see https://docs.provider.invalid/guide?key=MODELTEXTvalue and https://provider.invalid/v1/x"
	for i, item := range []string{
		`{"id":"msg_re1","type":"message","role":"assistant","content":[{"type":"output_text","text":` + reRespJSONString(text) + `,"annotations":[]}]}`,
		`{"id":"mcp_re1","type":"mcp_call","server_label":"docs","name":"search","arguments":"{}","output":` + reRespJSONString(text) + `,"error":null}`,
	} {
		t.Run(fmt.Sprintf("item %d", i), func(t *testing.T) {
			upstream := `{"id":"resp_rf2_` + fmt.Sprint(i) + `","object":"response","created_at":1700000000,"status":"completed","model":"gpt-4o","error":null,"output":[` +
				item + `],"usage":{"input_tokens":1,"output_tokens":1,"total_tokens":2}}`
			script.Store(&upstream)
			created := objCall(t, srv, http.MethodPost, "/v1/responses", objKeyA, `{"model":"gpt-4o","input":"hi"}`, nil)
			if created.Code != http.StatusOK {
				t.Fatalf("status %d, want 200: %s", created.Code, created.Body.String())
			}
			if got := created.Body.Bytes(); !bytes.Equal(got, []byte(upstream)) {
				t.Errorf("response changed:\n got: %s\nwant: %s", got, upstream)
			}
		})
	}
}
