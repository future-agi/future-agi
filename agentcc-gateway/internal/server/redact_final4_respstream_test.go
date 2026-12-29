package server

// Close variants of the /v1/responses stream relay's upstream error text:
//
//   - text outside a complete JSON string literal (a body that is not SSE, a
//     data line that is not JSON, a JSON body cut off mid-string, a message
//     split over two data: lines) whose URL is written with JSON-escaped
//     slashes (https:\/\/, https://) rather than a literal "://";
//   - a frame that claims a response.* name or type but is not a Responses
//     event carrying model output: a typeless frame under event:
//     response.completed, a made-up "type":"response.error", and a known
//     event with upstream text ("detail") beside its output.
//
// A URL credential in that text must not reach the client; every other byte
// stays as the upstream sent it, a frame with no credential is relayed byte
// for byte, and the model's own output in a Responses event is untouched.

import (
	"net/http"
	"strings"
	"sync/atomic"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/streaming"
)

// rf4RespEscapedCases are upstream error texts whose URL is JSON-escaped, as
// written into the stream's bytes (a PHP-style json_encode body).
var rf4RespEscapedCases = []reRespCase{
	{"escaped slash key", `upstream rejected the call to https:\/\/provider.invalid\/v1\/x?alt=sse&key=SYNTHESCKEYvalue0001: permission denied`, true},
	{"unicode slash key", `upstream rejected the call to https:\u002f\u002fprovider.invalid\u002fv1?key=SYNTHUESCvalue0002: permission denied`, true},
	{"escaped slash password", `upstream rejected the call to https:\/\/svc:SYNTHESCPASSvalue0003@provider.invalid\/v1\/x: permission denied`, true},
	{"escaped slash control", `upstream overloaded, retry later (https:\/\/provider.invalid\/v1\/x) permission denied`, false},
}

// rf4RespEscapedShapes put the escaped text, as is, outside any complete
// JSON string literal.
var rf4RespEscapedShapes = []rf2RespShape{
	{"non-SSE plain text", func(m string) string { return "upstream error: " + m + " failed\n" }},
	{"non-SSE truncated JSON error", func(m string) string { return `{"error":{"message":"GET ` + m + " fail\n" }},
	{"non-SSE escaped JSON without outer quotes", func(m string) string {
		return `Error: {\"message\":\"GET ` + m + `\"}` + "\n"
	}},
	{"data-only plain text", func(m string) string { return "data: failed " + m + "\n\n" }},
	{"data-only truncated JSON", func(m string) string { return `data: {"message":"failed ` + m + "\n\n" }},
	{"data-only HTML", func(m string) string { return "data: <html>failed " + m + "</html>\n\n" }},
	{"data-only message split over two lines", func(m string) string {
		return `data: {"message":"failed` + "\ndata: " + m + `"}` + "\n\n"
	}},
}

// rf4RespClaimedShapes are frames that name a response.* event or type but
// are not a Responses event carrying model output.
var rf4RespClaimedShapes = []rf2RespShape{
	{"typeless message under event response.error", func(m string) string {
		return "event: response.error\ndata: {\"message\":" + reRespJSONString(m) + "}\n\n"
	}},
	{"data-only made-up type response.error", func(m string) string {
		return "data: {\"type\":\"response.error\",\"message\":" + reRespJSONString(m) + "}\n\n"
	}},
	{"typeless detail under event response.completed", func(m string) string {
		return "event: response.completed\ndata: {\"detail\":" + reRespJSONString(m) + "}\n\n"
	}},
	{"typeless message under event response.incomplete", func(m string) string {
		return "event: response.incomplete\ndata: {\"message\":" + reRespJSONString(m) + ",\"code\":\"bad_gateway\"}\n\n"
	}},
	{"typeless detail under event response.output_text.delta", func(m string) string {
		return "event: response.output_text.delta\ndata: {\"detail\":" + reRespJSONString(m) + "}\n\n"
	}},
	{"typed completed with a top-level detail", func(m string) string {
		return "event: response.completed\ndata: {\"type\":\"response.completed\",\"sequence_number\":3,\"response\":{\"id\":\"resp_re1\",\"object\":\"response\",\"status\":\"completed\",\"model\":\"gpt-4o\",\"output\":[],\"usage\":{\"input_tokens\":1,\"output_tokens\":1,\"total_tokens\":2}},\"detail\":" +
			reRespJSONString(m) + "}\n\n"
	}},
	{"typed delta with a top-level message", func(m string) string {
		return "event: response.output_text.delta\ndata: {\"type\":\"response.output_text.delta\",\"sequence_number\":2,\"delta\":\"hi\",\"message\":" + reRespJSONString(m) + "}\n\n" + rf2RespDone
	}},
}

func rf4RespRun(t *testing.T, shapes []rf2RespShape, cases []reRespCase) {
	t.Helper()
	var script atomic.Pointer[string]
	upstream := reRespUpstream(t, &script)
	gateway := streamingGateway(t, upstream.URL, &metadataPostPlugin{})

	for _, mode := range rf2RespModes() {
		t.Run(mode.name, func(t *testing.T) {
			for _, shape := range shapes {
				t.Run(shape.name, func(t *testing.T) {
					for _, tc := range cases {
						t.Run(tc.name, func(t *testing.T) {
							frames := shape.frames(tc.message)
							script.Store(&frames)
							redacted := models.RedactCredentials(tc.message)
							want := reRespHead + shape.frames(redacted)
							if tc.secret == (redacted == tc.message) || strings.Contains(redacted, reRespSecretMarker) {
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
						})
					}
				})
			}
		})
	}
}

func TestRedactFinal4RespStreamEscapedURLOutsideLiterals(t *testing.T) {
	rf4RespRun(t, rf4RespEscapedShapes, rf4RespEscapedCases)
}

func TestRedactFinal4RespStreamClaimedResponsesFrames(t *testing.T) {
	rf4RespRun(t, rf4RespClaimedShapes, reRespCases)
}

// The model's own output in a known Responses event, an escaped URL with a
// query key in it included, is relayed as generated.
func TestRedactFinal4RespStreamModelOutputKept(t *testing.T) {
	var script atomic.Pointer[string]
	upstream := reRespUpstream(t, &script)
	gateway := streamingGateway(t, upstream.URL, &metadataPostPlugin{})

	escaped := `see https:\/\/docs.provider.invalid\/guide?key=MODELTEXTvalue and https:\u002f\u002fprovider.invalid\u002fv1`
	outputs := []struct{ name, frames string }{
		{"output_text delta", "event: response.output_text.delta\ndata: {\"type\":\"response.output_text.delta\",\"sequence_number\":2,\"item_id\":\"msg_re1\",\"output_index\":0,\"content_index\":0,\"delta\":\"" + escaped + "\"}\n\n" + rf2RespDone},
		{"data-only output_text done", "data: {\"type\":\"response.output_text.done\",\"sequence_number\":2,\"item_id\":\"msg_re1\",\"output_index\":0,\"content_index\":0,\"text\":\"" + escaped + "\"}\n\n" + rf2RespDone},
		{"function_call_arguments done", "event: response.function_call_arguments.done\ndata: {\"type\":\"response.function_call_arguments.done\",\"sequence_number\":2,\"item_id\":\"fc_re1\",\"output_index\":0,\"arguments\":\"{\\\"url\\\":\\\"" + escaped + "\\\"}\"}\n\n" + rf2RespDone},
		{"completed message", rf2RespCompleted(`{"id":"msg_re1","type":"message","role":"assistant","content":[{"type":"output_text","text":"` + escaped + `","annotations":[]}]}`)},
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

// streaming.RedactEvent, the redactor the relay applies to a frame whole,
// redacts an escaped-slash URL outside a complete JSON string literal, and
// leaves an event with no credential byte for byte.
func TestRedactFinal4RespStreamRedactEventEscapedText(t *testing.T) {
	for _, tc := range rf4RespEscapedCases {
		for _, shape := range rf4RespEscapedShapes {
			t.Run(shape.name+"/"+tc.name, func(t *testing.T) {
				raw := shape.frames(tc.message)
				got := string(streaming.RedactEvent(streaming.Event{Raw: []byte(raw)}).Raw)
				want := shape.frames(models.RedactCredentials(tc.message))
				if got != want {
					t.Errorf("RedactEvent:\n got:  %q\n want: %q", got, want)
				}
				if strings.Contains(got, reRespSecretMarker) {
					t.Errorf("credential kept: %q", got)
				}
			})
		}
	}
}
