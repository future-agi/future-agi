package server

// The native passthrough routes answer 200 and relay the upstream's bytes:
// the GenAI stream (streamGenerateContent), the Anthropic stream and the
// Anthropic non-stream and count_tokens answers. An upstream (or a proxy in
// front of it) can put error text in those bytes in shapes the relay does not
// recognise as an error: a non-SSE line, a pretty-printed or array-wrapped
// error, a frame whose error is not its first key, an event with a name the
// protocol does not have, a 200 body that is an error and not a message. A
// URL credential in that text must not reach the client. Every other byte,
// the status and the content type stay as the upstream and the gateway send
// them; bytes without a credential are relayed exactly as before, and the
// model's own output (a known event, a message body) is not touched. The
// credentials are synthetic.

import (
	"io"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/streaming"
)

// rf2nShape is one way an upstream puts error text in its 200 answer: what it
// sends before (head) and the bytes themselves, built around message.
type rf2nShape struct {
	name  string
	head  string
	bytes func(t *testing.T, message string) string
}

type rf2nRelayed struct {
	status      int
	contentType string
	body        string
}

// rf2nCheckShapes runs every shape through relay: a control without a URL and
// one with a clean URL are relayed as sent, and each credential form is
// removed with every other byte as without one.
func rf2nCheckShapes(t *testing.T, shapes []rf2nShape, relay func(t *testing.T, body string) rf2nRelayed) {
	t.Helper()
	for _, shape := range shapes {
		t.Run(shape.name, func(t *testing.T) {
			controlBytes := shape.bytes(t, reFramePrefix+reFrameCleanURL+reFrameSuffix)
			control := relay(t, shape.head+controlBytes)
			if !strings.HasPrefix(control.body, shape.head+controlBytes) {
				t.Fatalf("control not relayed as sent:\n got %q\nwant prefix %q", control.body, shape.head+controlBytes)
			}
			// What the gateway itself adds after the upstream's bytes.
			trailer := control.body[len(shape.head+controlBytes):]

			t.Run("control without a URL relayed as sent", func(t *testing.T) {
				plain := shape.bytes(t, "upstream overloaded, retry later")
				got := relay(t, shape.head+plain)
				if want := shape.head + plain + trailer; got.body != want {
					t.Errorf("not relayed as sent:\n got %q\nwant %q", got.body, want)
				}
				if got.status != control.status || got.contentType != control.contentType {
					t.Errorf("status/content type = %d/%q, want %d/%q", got.status, got.contentType, control.status, control.contentType)
				}
			})
			t.Run("control with a clean URL relayed as sent", func(t *testing.T) {
				if control.status != http.StatusOK {
					t.Errorf("status %d, want 200", control.status)
				}
				if strings.Contains(trailer, "provider.invalid") {
					t.Errorf("the gateway's own trailer echoes the upstream bytes: %q", trailer)
				}
			})

			for _, tc := range reAnthCredentialCases {
				t.Run(tc.name, func(t *testing.T) {
					upstreamBytes := shape.bytes(t, reFramePrefix+tc.url+reFrameSuffix)
					got := relay(t, shape.head+upstreamBytes)
					if strings.Contains(got.body, "SYNTH") {
						t.Errorf("the credential reached the client:\n%s", got.body)
					}
					redacted := string(streaming.RedactEvent(streaming.Event{Raw: []byte(upstreamBytes)}).Raw)
					if strings.Contains(redacted, "SYNTH") {
						t.Fatalf("the shared redactor left the credential in %q", redacted)
					}
					if want := shape.head + redacted + trailer; got.body != want {
						t.Errorf("relayed bytes differ:\n got %q\nwant %q", got.body, want)
					}
					if got.status != control.status || got.contentType != control.contentType {
						t.Errorf("status/content type = %d/%q, want %d/%q as without a credential",
							got.status, got.contentType, control.status, control.contentType)
					}
					reFrameKeepsDiagnosis(t, got.body)
				})
			}
		})
	}
}

// rf2nGenAIRelay sends one native streamGenerateContent request through the
// gateway's router to an upstream that answers 200 with body.
func rf2nGenAIRelay(t *testing.T, body string) rf2nRelayed {
	t.Helper()
	upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if !strings.HasSuffix(r.URL.Path, ":streamGenerateContent") {
			io.WriteString(w, `{"data":[]}`) // the startup connectivity check
			return
		}
		io.Copy(io.Discard, r.Body)
		w.Header().Set("Content-Type", "text/event-stream")
		w.WriteHeader(http.StatusOK)
		io.WriteString(w, body)
		w.(http.Flusher).Flush()
	}))
	t.Cleanup(upstream.Close)
	gateway := b3GenAIGateway(t, upstream.URL)
	resp, got := b3GenAIPost(t, gateway, b3GenAINativeRoute, nil)
	return rf2nRelayed{status: resp.StatusCode, contentType: resp.Header.Get("Content-Type"), body: got}
}

func rf2nGenAIError(t *testing.T, message string) string {
	return `{"error":{"code":403,"message":` + reFrameQuote(t, message) + `,"status":"PERMISSION_DENIED"}}`
}

var rf2nGenAIHead = b3GenAIUpstreamFor(b3GenAINativeRoute).head

var rf2nGenAIShapes = []rf2nShape{
	{"raw JSON error body after a chunk", rf2nGenAIHead, func(t *testing.T, message string) string {
		return rf2nGenAIError(t, message) + "\n"
	}},
	{"raw JSON error body as the whole stream", "", func(t *testing.T, message string) string {
		return rf2nGenAIError(t, message) + "\n"
	}},
	{"plain text after a chunk", rf2nGenAIHead, func(t *testing.T, message string) string {
		return message + "\n\n"
	}},
	{"pretty-printed error over data lines", rf2nGenAIHead, func(t *testing.T, message string) string {
		return "data: {\ndata:   \"error\": {\ndata:     \"code\": 403,\ndata:     \"message\": " + reFrameQuote(t, message) +
			",\ndata:     \"status\": \"PERMISSION_DENIED\"\ndata:   }\ndata: }\n\n"
	}},
	{"array-wrapped error frame", rf2nGenAIHead, func(t *testing.T, message string) string {
		return "data: [" + rf2nGenAIError(t, message) + "]\n\n"
	}},
	{"error that is not the first key", rf2nGenAIHead, func(t *testing.T, message string) string {
		return `data: {"status":"PERMISSION_DENIED","error":{"code":403,"message":` + reFrameQuote(t, message) + "}}\n\n"
	}},
	{"data line that is not JSON", rf2nGenAIHead, func(t *testing.T, message string) string {
		return "data: " + message + "\n\n"
	}},
}

func TestRedactFinal2NativeGenAIStreamErrorShapes(t *testing.T) {
	rf2nCheckShapes(t, rf2nGenAIShapes, rf2nGenAIRelay)
}

// A chunk of the model's own answer is relayed as sent, a URL in it included.
func TestRedactFinal2NativeGenAIStreamAnswerUntouched(t *testing.T) {
	answer := `data: {"candidates":[{"content":{"role":"model","parts":[{"text":"see https://user:SYNTHANSWER@provider.invalid/x?key=SYNTHANSWERKEY"}]}}],"modelVersion":"gemini-3.7-flash"}` + "\n\n"
	got := rf2nGenAIRelay(t, rf2nGenAIHead+answer)
	if !strings.HasPrefix(got.body, rf2nGenAIHead+answer) {
		t.Errorf("the model's answer was altered:\n got %q\nwant prefix %q", got.body, rf2nGenAIHead+answer)
	}
}

// rf2nAnthRelay sends one native /v1/messages stream through the gateway's
// router to an upstream that answers 200 with body.
func rf2nAnthRelay(t *testing.T, body string) rf2nRelayed {
	t.Helper()
	got := rfasRelay(t, body)
	return rf2nRelayed{status: got.status, contentType: got.contentType, body: got.body}
}

var rf2nAnthShapes = []rf2nShape{
	{"event with a name Anthropic does not send", reAnthHead, func(t *testing.T, message string) string {
		return "event: exception\ndata: {\"message\":" + reFrameQuote(t, message) + "}\n\n"
	}},
	{"data-only frame of an unknown type", reAnthHead, func(t *testing.T, message string) string {
		return "data: {\"type\":\"overloaded\",\"message\":" + reFrameQuote(t, message) + "}\n\n"
	}},
	{"data-only frame that is not JSON", reAnthHead, func(t *testing.T, message string) string {
		return "data: upstream failed " + message + "\n\n"
	}},
	{"known event whose data is not JSON", reAnthHead, func(t *testing.T, message string) string {
		return "event: ping\ndata: " + message + "\n\n"
	}},
	{"comment-only frame", reAnthHead, func(t *testing.T, message string) string {
		return ": proxy notice " + message + "\n\n"
	}},
}

func TestRedactFinal2NativeAnthropicStreamUnknownFrames(t *testing.T) {
	rf2nCheckShapes(t, rf2nAnthShapes, rf2nAnthRelay)
}

// The model's own output in the protocol's events is relayed as sent, a URL
// in it included, with or without an event: line.
func TestRedactFinal2NativeAnthropicStreamAnswerUntouched(t *testing.T) {
	const text = "see https://user:SYNTHANSWER@provider.invalid/x?key=SYNTHANSWERKEY"
	for _, frame := range []string{
		"event: content_block_delta\ndata: {\"type\":\"content_block_delta\",\"index\":0,\"delta\":{\"type\":\"text_delta\",\"text\":\"" + text + "\"}}\n\n",
		"data: {\"type\":\"content_block_delta\",\"index\":0,\"delta\":{\"type\":\"text_delta\",\"text\":\"" + text + "\"}}\n\n",
	} {
		got := rf2nAnthRelay(t, reAnthHead+frame)
		if !strings.HasPrefix(got.body, reAnthHead+frame) {
			t.Errorf("the model's answer was altered:\n got %q\nwant prefix %q", got.body, reAnthHead+frame)
		}
	}
}

// rf2nAnthNonStream sends one native non-stream request to path through the
// gateway's router, to an upstream that answers it 200 with body.
func rf2nAnthNonStream(t *testing.T, path, body string) rf2nRelayed {
	t.Helper()
	upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if !strings.HasSuffix(r.URL.Path, "/messages") && !strings.HasSuffix(r.URL.Path, "/count_tokens") {
			io.WriteString(w, `{"data":[]}`) // the startup connectivity check
			return
		}
		io.Copy(io.Discard, r.Body)
		w.Header().Set("Content-Type", "application/json")
		w.WriteHeader(http.StatusOK)
		io.WriteString(w, body)
	}))
	t.Cleanup(upstream.Close)
	gateway := b3AnthStreamingGateway(t, upstream.URL)
	route := b3AnthRoute{"native " + path, path, `{"model":"claude-sonnet-5-5","max_tokens":32,"messages":[{"role":"user","content":"hi"}]}`}
	resp, got := b3AnthPostStream(t, gateway, route, nil)
	return rf2nRelayed{status: resp.StatusCode, contentType: resp.Header.Get("Content-Type"), body: got}
}

func rf2nAnth200Shapes() []rf2nShape {
	return []rf2nShape{
		{"error-typed body", "", func(t *testing.T, message string) string {
			return "{\"type\":\"error\",\"error\":{\"type\":\"api_error\",\"message\":" + reFrameQuote(t, message) + "}}"
		}},
		{"error body with no type", "", func(t *testing.T, message string) string {
			return "{\"error\":{\"message\":" + reFrameQuote(t, message) + "}}"
		}},
		{"plain text body", "", func(t *testing.T, message string) string {
			return "proxy failed: " + message
		}},
	}
}

func TestRedactFinal2NativeAnthropicNonStream200ErrorBody(t *testing.T) {
	rf2nCheckShapes(t, rf2nAnth200Shapes(), func(t *testing.T, body string) rf2nRelayed {
		return rf2nAnthNonStream(t, "/v1/messages", body)
	})
}

func TestRedactFinal2NativeAnthropicCountTokens200ErrorBody(t *testing.T) {
	rf2nCheckShapes(t, rf2nAnth200Shapes(), func(t *testing.T, body string) rf2nRelayed {
		return rf2nAnthNonStream(t, "/v1/messages/count_tokens", body)
	})
}

// A real message and a real count are relayed byte for byte, a URL in the
// model's answer included.
func TestRedactFinal2NativeAnthropic200AnswerUntouched(t *testing.T) {
	message := `{"id":"msg_1","type":"message","role":"assistant","model":"claude-sonnet-5-5","content":[{"type":"text","text":"see https://user:SYNTHANSWER@provider.invalid/x?key=SYNTHANSWERKEY"}],"stop_reason":"end_turn","stop_sequence":null,"usage":{"input_tokens":5,"output_tokens":7}}`
	if got := rf2nAnthNonStream(t, "/v1/messages", message); got.status != http.StatusOK || got.body != message {
		t.Errorf("message not relayed as sent: %d\n got %q\nwant %q", got.status, got.body, message)
	}
	count := `{"input_tokens":12}`
	if got := rf2nAnthNonStream(t, "/v1/messages/count_tokens", count); got.status != http.StatusOK || got.body != count {
		t.Errorf("count not relayed as sent: %d\n got %q\nwant %q", got.status, got.body, count)
	}
}
