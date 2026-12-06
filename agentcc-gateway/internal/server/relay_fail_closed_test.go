package server

import (
	"bytes"
	"context"
	"encoding/json"
	"fmt"
	"io"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync/atomic"
	"testing"
	"time"
	"unicode/utf16"

	"github.com/futureagi/agentcc-gateway/internal/modeldb"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
	"github.com/futureagi/agentcc-gateway/internal/plugins/cost"
	"github.com/futureagi/agentcc-gateway/internal/translation"
)

// utf16LE is s encoded as UTF-16, little-endian; utf16BE big-endian. A
// leading U+FEFF in s becomes the encoding's byte order mark.
func utf16LE(s string) []byte {
	var out []byte
	for _, u := range utf16.Encode([]rune(s)) {
		out = append(out, byte(u), byte(u>>8))
	}
	return out
}

func utf16BE(s string) []byte {
	var out []byte
	for _, u := range utf16.Encode([]rune(s)) {
		out = append(out, byte(u>>8), byte(u))
	}
	return out
}

// wholeBodyUpstream answers each whole-body call with status 200 and the body
// encode makes of a JSON reply that names agentcc_metadata: a Responses
// response, an Assistants run, an Anthropic message or count, a GenAI reply
// or count.
func wholeBodyUpstream(t *testing.T, encode func(string) []byte) *httptest.Server {
	t.Helper()
	ts := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		_, _ = io.ReadAll(r.Body)
		var body string
		switch {
		case strings.HasSuffix(r.URL.Path, "/responses"):
			body = `{"id":"resp_1","object":"response","status":"completed","model":"gpt-4o","output":[],"usage":{"input_tokens":5,"output_tokens":1,"total_tokens":6},"agentcc_metadata":` + upstreamMetadataPayload + `}`
		case strings.HasSuffix(r.URL.Path, "/runs"):
			body = `{"id":"run_1","object":"thread.run","status":"queued","model":"gpt-4o","usage":null,"agentcc_metadata":` + upstreamMetadataPayload + `}`
		case strings.HasSuffix(r.URL.Path, "/count_tokens"):
			body = `{"input_tokens":5,"agentcc_metadata":` + upstreamMetadataPayload + `}`
		case strings.HasSuffix(r.URL.Path, "/messages"):
			body = `{"id":"msg_1","type":"message","role":"assistant","model":"claude-sonnet-5-5","content":[{"type":"text","text":"hi"}],"stop_reason":"end_turn","usage":{"input_tokens":5,"output_tokens":1},"agentcc_metadata":` + upstreamMetadataPayload + `}`
		case strings.HasSuffix(r.URL.Path, ":generateContent"), strings.HasSuffix(r.URL.Path, ":countTokens"):
			body = `{"candidates":[{"content":{"role":"model","parts":[{"text":"hi"}]},"finishReason":"STOP"}],"usageMetadata":{"promptTokenCount":5,"candidatesTokenCount":1,"totalTokenCount":6},"totalTokens":5,"agentcc_metadata":` + upstreamMetadataPayload + `}`
		default:
			io.WriteString(w, `{"data":[]}`) // the startup connectivity check
			return
		}
		w.Header().Set("Content-Type", "application/json")
		w.Write(encode(body))
	}))
	t.Cleanup(ts.Close)
	return ts
}

// withByteOrderMark is a body a lenient client reads as JSON and the gateway
// does not: a UTF-8 byte order mark ahead of it.
func withByteOrderMark(body string) []byte { return []byte("\xEF\xBB\xBF" + body) }

// The whole-body routes that run the pipeline and price the reply.
var pricedBodyRoutes = []streamRoute{
	{"responses create", "/v1/responses", `{"model":"gpt-4o","input":"hi"}`},
	{"assistants run", "/v1/threads/thread_1/runs", `{"assistant_id":"asst_1"}`},
	{"messages", "/v1/messages", `{"model":"claude-sonnet-5-5","max_tokens":32,"messages":[{"role":"user","content":"hi"}]}`},
	{"genai generateContent", "/v1beta/models/gemini-3.7-flash:generateContent", `{"contents":[{"role":"user","parts":[{"text":"hi"}]}]}`},
	{"genai countTokens", "/v1beta/models/gemini-3.7-flash:countTokens", `{"contents":[{"role":"user","parts":[{"text":"hi"}]}]}`},
}

// A reply the gateway does not relay (it names agentcc_metadata but cannot
// be read as JSON) is decided before the post-plugins run: the request is
// logged, traced and priced as the 502 the client gets, with no usage
// charged, never as a 200 the client did not get.
func TestUnrelayedBodyIsRecordedAsTheGateways502(t *testing.T) {
	upstream := wholeBodyUpstream(t, withByteOrderMark)
	for _, route := range pricedBodyRoutes {
		t.Run(route.name, func(t *testing.T) {
			capture := &capturePlugin{}
			gateway := streamingGateway(t, upstream.URL, capture)
			resp, body := postStream(t, gateway, route, map[string]string{"Authorization": "Bearer synthetic-key"})
			if resp.StatusCode != http.StatusBadGateway || strings.Contains(body, "\xEF\xBB\xBF") {
				t.Fatalf("status %d, want the gateway's 502 instead of the body: %s", resp.StatusCode, body)
			}
			assertNoUpstreamMetadata(t, body)
			if got := capture.status.Load(); got != http.StatusBadGateway {
				t.Fatalf("request recorded as %d, want the 502 the client got", got)
			}
			if usage := capture.usage.Load(); usage != nil {
				t.Fatalf("usage %+v charged for a reply the client never got", *usage)
			}
		})
	}
}

// A UTF-16 JSON reply is not relayed on the routes that relay a body whole
// (native Responses, Anthropic count_tokens): a scan for the key's letters
// cannot see them in it, while a client that decodes UTF-16 reads them. The
// client gets the gateway's 502, with or without a byte order mark.
func TestUTF16BodyIsNotRelayed(t *testing.T) {
	for _, encoding := range []struct {
		name   string
		encode func(string) []byte
	}{
		{"utf-16le with a mark", func(s string) []byte { return utf16LE("\uFEFF" + s) }},
		{"utf-16le without a mark", utf16LE},
		{"utf-16be with a mark", func(s string) []byte { return utf16BE("\uFEFF" + s) }},
	} {
		gateway := streamingGateway(t, wholeBodyUpstream(t, encoding.encode).URL)
		for _, route := range []streamRoute{
			{"responses create", "/v1/responses", `{"model":"gpt-4o","input":"hi"}`},
			{"messages count_tokens", "/v1/messages/count_tokens", `{"model":"claude-sonnet-5-5","messages":[{"role":"user","content":"hi"}]}`},
		} {
			t.Run(encoding.name+"/"+route.name, func(t *testing.T) {
				resp, body := postStream(t, gateway, route, map[string]string{"Authorization": "Bearer synthetic-key"})
				if resp.StatusCode != http.StatusBadGateway || strings.ContainsRune(body, 0) {
					t.Fatalf("status %d, want the gateway's 502 instead of the UTF-16 body: %q", resp.StatusCode, body)
				}
			})
		}
	}
}

// transcriptUpstream answers a transcription with body, labelled contentType
// (no Content-Type at all when it is empty).
func transcriptUpstream(t *testing.T, contentType, body string) *httptest.Server {
	t.Helper()
	ts := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if !strings.HasSuffix(r.URL.Path, "/audio/transcriptions") {
			io.WriteString(w, `{"data":[]}`)
			return
		}
		_, _ = io.ReadAll(r.Body)
		if contentType == "" {
			w.Header()["Content-Type"] = nil // no Content-Type, not a sniffed one
		} else {
			w.Header().Set("Content-Type", contentType)
		}
		io.WriteString(w, body)
	}))
	t.Cleanup(ts.Close)
	return ts
}

// A JSON transcript is cleaned, or not relayed, by the format the caller
// asked for, never by the label the upstream put on it: a parameter with no
// value, text/json, no Content-Type, a vendor +json type, text/plain or
// octet-stream. A readable one loses the upstream's agentcc_metadata and
// keeps its text and segments; one that names the key but cannot be read is
// the gateway's 502, and is recorded as one.
func TestJSONTranscriptIsCleanedWhateverItsLabel(t *testing.T) {
	const transcript = `{"text":"synthetic words","segments":[{"id":0,"text":"synthetic words","AGENTCC_METADATA":` + upstreamMetadataPayload + `}],"agentcc_metadata":` + upstreamMetadataPayload + `}`
	for _, contentType := range []string{
		"application/json; charset",
		"text/json",
		"",
		"application/vnd.openai+json",
		"text/plain",
		"application/octet-stream",
	} {
		for _, unreadable := range []bool{false, true} {
			t.Run(fmt.Sprintf("%q/unreadable=%v", contentType, unreadable), func(t *testing.T) {
				body := transcript
				if unreadable {
					body = "\xEF\xBB\xBF" + body
				}
				capture := &capturePlugin{}
				resp, got := transcribe(t, streamingGateway(t, transcriptUpstream(t, contentType, body).URL, capture), "verbose_json")
				assertNoUpstreamMetadata(t, got)
				if unreadable {
					if resp.StatusCode != http.StatusBadGateway || strings.Contains(got, "synthetic words") {
						t.Fatalf("status %d, want the gateway's 502 instead of the transcript: %s", resp.StatusCode, got)
					}
					if status := capture.status.Load(); status != http.StatusBadGateway {
						t.Fatalf("request recorded as %d, want the 502 the client got", status)
					}
					return
				}
				if resp.StatusCode != http.StatusOK || !strings.Contains(got, `"segments":[{"id":0,"text":"synthetic words"}]`) {
					t.Fatalf("status %d, want the transcript with its segments: %s", resp.StatusCode, got)
				}
			})
		}
	}
}

// A transcript asked for as text, srt or vtt is not JSON: it is relayed byte
// for byte, whatever its words spell.
func TestTextFormatTranscriptsAreRelayedAsTheyAre(t *testing.T) {
	const words = "1\n00:00:00,000 --> 00:00:01,000\nsynthetic words about agentcc_metadata\n"
	for _, format := range []string{"srt", "vtt", "TEXT"} {
		t.Run(format, func(t *testing.T) {
			resp, body := transcribe(t, streamingGateway(t, transcriptUpstream(t, "text/plain; charset=utf-8", words).URL), format)
			if resp.StatusCode != http.StatusOK || body != words {
				t.Fatalf("status %d body %q, want the text as sent", resp.StatusCode, body)
			}
		})
	}
}

// caseSensitiveTranscriptUpstream answers a transcription as a provider that
// reads response_format exactly does: words for exactly text, srt or vtt, and
// for any other value JSON that names agentcc_metadata. sent records the
// response_format it was sent.
func caseSensitiveTranscriptUpstream(t *testing.T, words string, sent *atomic.Value) *httptest.Server {
	t.Helper()
	ts := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if !strings.HasSuffix(r.URL.Path, "/audio/transcriptions") {
			io.WriteString(w, `{"data":[]}`)
			return
		}
		if err := r.ParseMultipartForm(1 << 20); err != nil {
			http.Error(w, "bad form", http.StatusBadRequest)
			return
		}
		format := r.FormValue("response_format")
		sent.Store(format)
		switch format {
		case "text", "srt", "vtt":
			w.Header().Set("Content-Type", "text/plain; charset=utf-8")
			io.WriteString(w, words)
		default:
			w.Header().Set("Content-Type", "application/json")
			io.WriteString(w, `{"text":"synthetic words","agentcc_metadata":`+upstreamMetadataPayload+`}`)
		}
	}))
	t.Cleanup(ts.Close)
	return ts
}

// The response_format a caller writes is normalised once (spaces trimmed,
// lower case) and that one value is both sent upstream and judged by the
// text exemption: a format the exemption reads as text is one the provider
// is sent as text. Sent " TEXT" as written, a provider that reads it exactly
// answered JSON, which the gateway relayed as text, the upstream's key in it.
func TestTranscriptFormatIsTheOneSentUpstream(t *testing.T) {
	const words = "synthetic words about agentcc_metadata"
	for _, tc := range []struct{ asked, sent string }{
		{" TEXT", "text"},
		{"Text", "text"},
		{"SRT ", "srt"},
		{" JSON", "json"},
		{"Verbose_JSON", "verbose_json"},
	} {
		t.Run(tc.asked, func(t *testing.T) {
			var sent atomic.Value
			resp, body := transcribe(t, streamingGateway(t, caseSensitiveTranscriptUpstream(t, words, &sent).URL), tc.asked)
			if got, _ := sent.Load().(string); got != tc.sent {
				t.Fatalf("upstream was sent response_format %q, want %q", got, tc.sent)
			}
			if resp.StatusCode != http.StatusOK {
				t.Fatalf("status %d: %s", resp.StatusCode, body)
			}
			if textTranscriptFormat(tc.sent) {
				if body != words {
					t.Fatalf("body %q, want the text as sent", body)
				}
				return
			}
			assertNoUpstreamMetadata(t, body)
			if !strings.Contains(body, `"text":"synthetic words"`) {
				t.Fatalf("body %q, want the JSON transcript without the key", body)
			}
		})
	}
}

// droppedErrorUpstream serves native streams whose error event names
// agentcc_metadata in data the gateway cannot read (a NaN in it), after one
// event relayed as it is.
func droppedErrorUpstream(t *testing.T) *httptest.Server {
	t.Helper()
	const bad = `,"x":NaN,"agentcc_metadata":` + upstreamMetadataPayload + `}`
	ts := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		_, _ = io.ReadAll(r.Body)
		var stream string
		switch {
		case strings.HasSuffix(r.URL.Path, "/messages"):
			stream = unchangedDelta + "event: error\ndata: {\"type\":\"error\",\"error\":{\"type\":\"overloaded_error\",\"message\":\"synthetic upstream text\"}" + bad + "\n\n"
		case strings.HasSuffix(r.URL.Path, "/responses"):
			stream = unchangedResponsesDelta + "event: error\ndata: {\"type\":\"error\",\"code\":\"server_error\",\"message\":\"synthetic upstream text\"" + bad + "\n\n"
		case strings.HasSuffix(r.URL.Path, "/runs"):
			stream = unchangedAssistantDelta + "event: error\ndata: {\"error\":{\"message\":\"synthetic upstream text\"}" + bad + "\n\n"
		default:
			io.WriteString(w, `{"data":[]}`)
			return
		}
		w.Header().Set("Content-Type", "text/event-stream")
		w.WriteHeader(http.StatusOK)
		io.WriteString(w, stream)
		w.(http.Flusher).Flush()
		time.Sleep(20 * time.Millisecond)
	}))
	t.Cleanup(ts.Close)
	return ts
}

// An upstream error event the gateway does not relay (its data names
// agentcc_metadata but cannot be read) would reach the client as a frame with
// no data, which a client never dispatches: the stream would end with no
// error. The client gets the route's own error event instead, quoting
// nothing of the upstream's, and the request is recorded as failed.
func TestDroppedErrorEventEndsTheStreamWithTheRoutesError(t *testing.T) {
	upstream := droppedErrorUpstream(t)
	for _, tc := range []struct {
		route   streamRoute
		relayed string
	}{
		{nativeRoute, unchangedDelta},
		{responsesRoute, unchangedResponsesDelta},
		{assistantsRunRoute, unchangedAssistantDelta},
	} {
		t.Run(tc.route.name, func(t *testing.T) {
			capture := &capturePlugin{}
			gateway := streamingGateway(t, upstream.URL, capture)
			resp, body := postStream(t, gateway, tc.route, map[string]string{"Authorization": "Bearer synthetic-key"})
			if resp.StatusCode != http.StatusOK || !strings.Contains(body, tc.relayed) {
				t.Fatalf("status %d, want the events ahead of the error relayed:\n%s", resp.StatusCode, body)
			}
			assertNoUpstreamMetadata(t, body)
			if strings.Contains(body, "synthetic upstream text") {
				t.Fatalf("the unreadable error's text was relayed:\n%s", body)
			}
			if _, message := streamError(t, body); !strings.Contains(message, "could not be read") {
				t.Fatalf("stream ended with %q, want the unreadable error reported:\n%s", message, body)
			}
			if got := capture.status.Load(); got != http.StatusBadGateway {
				t.Fatalf("request recorded as %d, want 502", got)
			}
		})
	}
}

// afterNameOnlyTerminal is an event an upstream sends after a terminal event
// name with no data; nothing after that name is relayed.
const afterNameOnlyTerminal = "event: content_block_delta\ndata: {\"type\":\"content_block_delta\",\"index\":0,\"delta\":{\"type\":\"text_delta\",\"text\":\"synthetic after the end\"}}\n\n"

// nameOnlyTerminalUpstream serves native streams that send their terminal
// event's name with no data (a frame no client dispatches), then more events
// and no other terminal event. With pad, the upstream then writes padding
// until it has written padTotal bytes or the relay hangs up; written counts
// what it wrote.
func nameOnlyTerminalUpstream(t *testing.T, pad bool, written *atomic.Int64) *httptest.Server {
	t.Helper()
	ts := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		_, _ = io.ReadAll(r.Body)
		var stream string
		switch {
		case strings.HasSuffix(r.URL.Path, "/messages"):
			stream = "event: message_start\ndata: {\"type\":\"message_start\",\"message\":{\"id\":\"msg_1\",\"type\":\"message\",\"role\":\"assistant\",\"model\":\"claude-sonnet-5-5\",\"content\":[],\"usage\":{\"input_tokens\":5,\"output_tokens\":1}}}\n\n" +
				unchangedDelta +
				"event: message_stop\n\n" +
				afterNameOnlyTerminal
		case strings.HasSuffix(r.URL.Path, "/responses"):
			stream = "event: response.created\ndata: {\"type\":\"response.created\",\"sequence_number\":0,\"response\":{\"id\":\"resp_1\",\"status\":\"in_progress\",\"model\":\"gpt-4o\"}}\n\n" +
				unchangedResponsesDelta +
				"event: response.completed\n\n" +
				afterNameOnlyTerminal
		default:
			io.WriteString(w, `{"data":[]}`)
			return
		}
		w.Header().Set("Content-Type", "text/event-stream")
		w.WriteHeader(http.StatusOK)
		io.WriteString(w, stream)
		w.(http.Flusher).Flush()
		if !pad {
			time.Sleep(20 * time.Millisecond)
			return
		}
		padding := bytes.Repeat([]byte(": synthetic padding after the end\n"), 2048)
		for written.Load() < padTotal {
			n, err := w.Write(padding)
			written.Add(int64(n))
			if err != nil {
				return
			}
		}
	}))
	t.Cleanup(ts.Close)
	return ts
}

// padTotal is more than the relay reads after a stream's end (maxDrainBytes).
const padTotal = 2*maxDrainBytes + 1<<20

// A terminal event's name with no data is the upstream's own end of the
// stream, so the relay ends there, as at any terminal event: nothing after it
// is relayed, and the upstream is read for at most maxDrainBytes more. No
// client dispatches the frame, so the client gets the route's error event in
// place of a completion it never got, the request is recorded as failed, and
// the post-plugins run once, with or without x-agentcc-include-metadata.
func TestNameOnlyTerminalEndsTheStreamBounded(t *testing.T) {
	for _, tc := range []struct {
		route   streamRoute
		relayed string
		pad     bool
	}{
		{nativeRoute, unchangedDelta, false},
		{responsesRoute, unchangedResponsesDelta, false},
		{nativeRoute, unchangedDelta, true},
		{responsesRoute, unchangedResponsesDelta, true},
	} {
		for _, include := range []bool{false, true} {
			t.Run(fmt.Sprintf("%s/pad=%v/include_metadata=%v", tc.route.name, tc.pad, include), func(t *testing.T) {
				var written atomic.Int64
				capture := &capturePlugin{}
				gateway := streamingGateway(t, nameOnlyTerminalUpstream(t, tc.pad, &written).URL, capture)
				headers := map[string]string{"Authorization": "Bearer synthetic-key"}
				if include {
					headers["x-agentcc-include-metadata"] = "true"
				}
				resp, body := postStream(t, gateway, tc.route, headers)
				if resp.StatusCode != http.StatusOK || !strings.Contains(body, tc.relayed) {
					t.Fatalf("status %d, want the events ahead of the terminal name relayed:\n%s", resp.StatusCode, body)
				}
				if strings.Contains(body, "synthetic after the end") || strings.Contains(body, "synthetic padding") {
					t.Fatalf("bytes after the terminal name were relayed:\n%s", body)
				}
				assertNotFinished(t, body)
				if _, message := streamError(t, body); !strings.Contains(message, "carried no data") {
					t.Fatalf("stream ended with %q, want the terminal event with no data reported:\n%s", message, body)
				}
				if got := capture.status.Load(); got != http.StatusBadGateway {
					t.Fatalf("request recorded as %d, want 502", got)
				}
				if runs := capture.runs.Load(); runs != 1 {
					t.Fatalf("post-plugins ran %d times, want once", runs)
				}
				// The relay stopped reading at the bound; what the upstream
				// wrote past it sat in socket buffers until the connection
				// closed.
				if tc.pad && written.Load() >= padTotal {
					t.Fatalf("the upstream wrote all %d bytes after the terminal name: the relay read them all", written.Load())
				}
			})
		}
	}
}

// bareEventFieldUpstream serves native streams with a block that names the
// terminal event and then has an event field with no value (field written
// as given), and no data, ahead of more events and the real terminal event.
func bareEventFieldUpstream(t *testing.T, field string) *httptest.Server {
	t.Helper()
	ts := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		_, _ = io.ReadAll(r.Body)
		var stream string
		switch {
		case strings.HasSuffix(r.URL.Path, "/messages"):
			stream = "event: message_start\ndata: {\"type\":\"message_start\",\"message\":{\"id\":\"msg_1\",\"type\":\"message\",\"role\":\"assistant\",\"model\":\"claude-sonnet-5-5\",\"content\":[],\"usage\":{\"input_tokens\":5,\"output_tokens\":1}}}\n\n" +
				unchangedDelta +
				"event: message_stop\n" + field + "\n\n" +
				"event: content_block_delta\ndata: {\"type\":\"content_block_delta\",\"index\":0,\"delta\":{\"type\":\"text_delta\",\"text\":\"synthetic after the field\"}}\n\n" +
				"event: message_stop\ndata: {\"type\":\"message_stop\"}\n\n"
		case strings.HasSuffix(r.URL.Path, "/responses"):
			stream = "event: response.created\ndata: {\"type\":\"response.created\",\"sequence_number\":0,\"response\":{\"id\":\"resp_1\",\"status\":\"in_progress\",\"model\":\"gpt-4o\"}}\n\n" +
				unchangedResponsesDelta +
				"event: response.completed\n" + field + "\n\n" +
				"event: response.output_text.delta\ndata: {\"type\":\"response.output_text.delta\",\"sequence_number\":2,\"delta\":\"synthetic after the field\"}\n\n" +
				"event: response.completed\ndata: {\"type\":\"response.completed\",\"sequence_number\":3,\"response\":{\"id\":\"resp_1\",\"status\":\"completed\",\"model\":\"gpt-4o\",\"usage\":{\"input_tokens\":5,\"output_tokens\":2,\"total_tokens\":7}}}\n\n"
		default:
			io.WriteString(w, `{"data":[]}`)
			return
		}
		w.Header().Set("Content-Type", "text/event-stream")
		w.WriteHeader(http.StatusOK)
		io.WriteString(w, stream)
		w.(http.Flusher).Flush()
		time.Sleep(20 * time.Millisecond)
	}))
	t.Cleanup(ts.Close)
	return ts
}

// An event field with no value ("event" alone, or "event:") sets the event's
// name to empty, as a client reads it. A block that names the terminal event
// and then has such a field is not the terminal event: it has no name and no
// data, so no client dispatches it. The relay reads it the same way, so the
// stream goes on to its real terminal event and ends as a healthy one.
func TestEventFieldWithNoValueIsNotTheTerminalName(t *testing.T) {
	for _, field := range []string{"event", "event:"} {
		for _, route := range []streamRoute{nativeRoute, responsesRoute} {
			t.Run(fmt.Sprintf("%s/%q", route.name, field), func(t *testing.T) {
				capture := &capturePlugin{}
				gateway := streamingGateway(t, bareEventFieldUpstream(t, field).URL, capture)
				resp, body := postStream(t, gateway, route, map[string]string{"Authorization": "Bearer synthetic-key"})
				if resp.StatusCode != http.StatusOK || !strings.Contains(body, "synthetic after the field") {
					t.Fatalf("status %d, want the events after the field relayed:\n%s", resp.StatusCode, body)
				}
				for _, frame := range sseFrames(body) {
					if frame.event == "error" || strings.Contains(frame.data, `"error"`) {
						t.Fatalf("a healthy stream ended with an error event:\n%s", body)
					}
				}
				frames := sseFrames(body)
				if last := frames[len(frames)-1]; (last.event != "message_stop" && last.event != "response.completed") || last.data == "" {
					t.Fatalf("the stream did not end with its terminal event, last %q %q:\n%s", last.event, last.data, body)
				}
				if got := capture.status.Load(); got != http.StatusOK {
					t.Fatalf("request recorded as %d, want 200", got)
				}
				if runs := capture.runs.Load(); runs != 1 {
					t.Fatalf("post-plugins ran %d times, want once", runs)
				}
			})
		}
	}
}

// postRefusal refuses on the response side, as an output guardrail that finds
// no output to inspect does. It runs ahead of capturePlugin, which reads the
// outcome the request log records.
type postRefusal struct{}

func (postRefusal) Name() string  { return "post-refusal" }
func (postRefusal) Priority() int { return 50 }
func (postRefusal) ProcessRequest(context.Context, *models.RequestContext) pipeline.PluginResult {
	return pipeline.ResultContinue()
}
func (postRefusal) ProcessResponse(context.Context, *models.RequestContext) pipeline.PluginResult {
	return pipeline.ResultError(&models.APIError{Status: http.StatusForbidden, Type: "permission_error", Code: "output_guardrail_unsupported", Message: "synthetic refusal"})
}

// A stream the relay ends with the provider's failure (a terminal name with no
// data, an error event whose data could not be read) gives the client that
// 502 and nothing else. The post-plugins then run as after a failed provider
// call: a post-plugin's refusal, which the client never sees, does not
// replace the 502 as the request's recorded outcome.
func TestStreamEndedWithTheProvidersFailureKeepsIt(t *testing.T) {
	nameOnly := func(t *testing.T) *httptest.Server {
		return nameOnlyTerminalUpstream(t, false, new(atomic.Int64))
	}
	for _, tc := range []struct {
		name     string
		upstream func(*testing.T) *httptest.Server
		route    streamRoute
	}{
		{"name-only terminal", nameOnly, nativeRoute},
		{"name-only terminal", nameOnly, responsesRoute},
		{"unreadable error event", droppedErrorUpstream, nativeRoute},
		{"unreadable error event", droppedErrorUpstream, responsesRoute},
		{"unreadable error event", droppedErrorUpstream, assistantsRunRoute},
	} {
		t.Run(tc.name+"/"+tc.route.name, func(t *testing.T) {
			capture := &capturePlugin{}
			gateway := streamingGateway(t, tc.upstream(t).URL, postRefusal{}, capture)
			resp, body := postStream(t, gateway, tc.route, map[string]string{"Authorization": "Bearer synthetic-key"})
			if resp.StatusCode != http.StatusOK {
				t.Fatalf("status %d, want the stream answered 200:\n%s", resp.StatusCode, body)
			}
			if _, message := streamError(t, body); strings.Contains(message, "synthetic refusal") {
				t.Fatalf("the client got the post-plugin's refusal:\n%s", body)
			}
			if got := capture.status.Load(); got != http.StatusBadGateway {
				t.Fatalf("request recorded as %d, want the provider's 502", got)
			}
			if runs := capture.runs.Load(); runs != 1 {
				t.Fatalf("post-plugins ran %d times, want once", runs)
			}
		})
	}
}

// After its terminal event, an upstream that goes on sending is read for at
// most maxDrainBytes: the relay ends (and its post-plugins run) without
// reading the rest, so the upstream cannot write all it means to.
func TestDrainAfterTheTerminalEventIsBounded(t *testing.T) {
	const total = 2*maxDrainBytes + 1<<20
	var written atomic.Int64
	upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if !strings.HasSuffix(r.URL.Path, "/messages") {
			io.WriteString(w, `{"data":[]}`)
			return
		}
		_, _ = io.ReadAll(r.Body)
		w.Header().Set("Content-Type", "text/event-stream")
		w.WriteHeader(http.StatusOK)
		io.WriteString(w, upstreamStreams["/messages"].head+upstreamStreams["/messages"].tail)
		w.(http.Flusher).Flush()
		pad := bytes.Repeat([]byte(": synthetic padding after the end\n"), 2048)
		for written.Load() < total {
			n, err := w.Write(pad)
			written.Add(int64(n))
			if err != nil {
				return
			}
		}
	}))
	t.Cleanup(upstream.Close)

	capture := &capturePlugin{}
	gateway := streamingGateway(t, upstream.URL, capture)
	resp, body := postStream(t, gateway, nativeRoute, map[string]string{"Authorization": "Bearer synthetic-key"})
	if resp.StatusCode != http.StatusOK || !strings.Contains(body, "event: message_stop\n") {
		t.Fatalf("status %d, want the stream relayed to its terminal event:\n%s", resp.StatusCode, body)
	}
	if strings.Contains(body, "synthetic padding") {
		t.Fatal("bytes after the terminal event were relayed")
	}
	if runs := capture.runs.Load(); runs != 1 {
		t.Fatalf("post-plugins ran %d times, want once", runs)
	}
	// The relay stopped reading at the bound; what the upstream wrote past it
	// sat in socket buffers until the connection closed.
	if got := written.Load(); got >= total {
		t.Fatalf("the upstream wrote all %d bytes after the terminal event: the relay read them all", got)
	}
}

// Rewriting an event, to drop its data or replace it, walks its lines in
// place: an event of many short lines costs a bounded number of allocations,
// not one or more per line.
func TestRewritingAnEventOfManyShortLinesIsBounded(t *testing.T) {
	var raw bytes.Buffer
	raw.WriteString("event: message_delta\nid: synthetic-1\n")
	for i := 0; i < 100000; i++ {
		raw.WriteString(":\n")
	}
	raw.WriteString("data: {\"delta\":NaN,\"agentcc_metadata\":" + upstreamMetadataPayload + "}\n\n")
	event := raw.Bytes()
	for _, tc := range []struct {
		name    string
		rewrite func() []byte
	}{
		{"controlLines", func() []byte { return controlLines(event) }},
		{"replaceData", func() []byte { return replaceData(event, []byte(`{"a":1}`)) }},
	} {
		t.Run(tc.name, func(t *testing.T) {
			if out := tc.rewrite(); !bytes.HasPrefix(out, []byte("event: message_delta\nid: synthetic-1\n:\n")) {
				t.Fatalf("rewritten event starts %q", out[:min(len(out), 64)])
			}
			if allocs := testing.AllocsPerRun(5, func() { tc.rewrite() }); allocs > 4 {
				t.Fatalf("%s allocated %v times for an event of 100000 lines, want a bound that does not grow with the lines", tc.name, allocs)
			}
		})
	}
}

// chatMetadataUpstream serves a chat stream whose every chunk carries an
// agentcc_metadata of the upstream's, with a cost, a latency and a
// guardrail_misconfigured count, in more than one case.
func chatMetadataUpstream(t *testing.T) *httptest.Server {
	t.Helper()
	const forged = `{"cost":9,"latency_ms":1,"guardrail_misconfigured":7}`
	ts := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if !strings.HasSuffix(r.URL.Path, "/chat/completions") {
			io.WriteString(w, `{"data":[]}`)
			return
		}
		_, _ = io.ReadAll(r.Body)
		w.Header().Set("Content-Type", "text/event-stream")
		w.WriteHeader(http.StatusOK)
		io.WriteString(w,
			"data: {\"id\":\"c1\",\"object\":\"chat.completion.chunk\",\"created\":1,\"model\":\"gpt-4o\",\"choices\":[{\"index\":0,\"delta\":{\"role\":\"assistant\",\"content\":\"hi\"}}],\"agentcc_metadata\":"+forged+"}\n\n"+
				"data: {\"id\":\"c1\",\"object\":\"chat.completion.chunk\",\"created\":1,\"model\":\"gpt-4o\",\"choices\":[{\"index\":0,\"delta\":{},\"finish_reason\":\"stop\"}],\"Agentcc_Metadata\":"+forged+"}\n\n"+
				"data: {\"id\":\"c1\",\"object\":\"chat.completion.chunk\",\"created\":1,\"model\":\"gpt-4o\",\"choices\":[],\"usage\":{\"prompt_tokens\":5,\"completion_tokens\":2,\"total_tokens\":7},\"AGENTCC_METADATA\":"+forged+"}\n\n"+
				"data: [DONE]\n\n")
		w.(http.Flusher).Flush()
	}))
	t.Cleanup(ts.Close)
	return ts
}

// On the chat route, which decodes each upstream chunk and writes its own, a
// cost (or any accounting key) an upstream puts in agentcc_metadata reaches
// neither the client, which adds up the chunks' costs, nor the usage the
// gateway prices: only the gateway's own metadata chunk, when asked for,
// carries the key.
func TestChatStreamDropsUpstreamCost(t *testing.T) {
	upstream := chatMetadataUpstream(t)
	for _, include := range []bool{false, true} {
		t.Run(fmt.Sprintf("include_metadata=%v", include), func(t *testing.T) {
			capture := &capturePlugin{}
			gateway := streamingGateway(t, upstream.URL, capture)
			headers := map[string]string{"Authorization": "Bearer synthetic-key"}
			want := 0
			if include {
				headers["x-agentcc-include-metadata"] = "true"
				want = 1
			}
			resp, body := postStream(t, gateway, chatRoute, headers)
			if resp.StatusCode != http.StatusOK {
				t.Fatalf("status %d: %s", resp.StatusCode, body)
			}
			assertNoUpstreamMetadata(t, body)
			if own := ownMetadataEvents(t, body); own != want {
				t.Fatalf("the gateway's metadata is on %d chunks, want %d:\n%s", own, want, body)
			}
			if strings.Contains(body, `"cost":9`) {
				t.Fatalf("the upstream's cost reached the client:\n%s", body)
			}
			if usage := capture.usage.Load(); usage == nil || usage.PromptTokens != 5 || usage.CompletionTokens != 2 || len(usage.Extra) != 0 {
				t.Fatalf("usage priced %+v, want the upstream's token counts and nothing else", usage)
			}
		})
	}
}

// Accounting reads a reply's usage, never its content: a tool call's
// arguments that spell agentcc_metadata, a usage or a cost change neither the
// usage nor the cost the gateway records, even with a vendor whose own
// statement of the cost is trusted. The arguments are the model's output and
// are not stripped, on the canonical reply or translated for an Anthropic or
// Gemini client, where they become an object.
func TestToolArgumentsNeverReachAccounting(t *testing.T) {
	db := modeldb.New(modeldb.BundledModels, nil)
	plugin := cost.New(true, func() *modeldb.ModelDB { return db }, nil, nil)
	plugin.SetReportedCostVendors(func(*models.RequestContext) string { return "openrouter" })
	price := func(t *testing.T, arguments string) (*models.ChatCompletionResponse, string) {
		t.Helper()
		encoded, err := json.Marshal(arguments)
		if err != nil {
			t.Fatal(err)
		}
		body := `{"id":"c1","object":"chat.completion","created":1,"model":"gpt-4o","choices":[{"index":0,"message":{"role":"assistant","content":null,` +
			`"tool_calls":[{"id":"call_1","type":"function","function":{"name":"lookup","arguments":` + string(encoded) + `}}]},"finish_reason":"tool_calls"}],` +
			`"usage":{"prompt_tokens":11,"completion_tokens":7,"total_tokens":18}}`
		var resp models.ChatCompletionResponse
		if err := json.Unmarshal([]byte(body), &resp); err != nil {
			t.Fatal(err)
		}
		rc := models.AcquireRequestContext()
		defer rc.Release()
		rc.Model, rc.ResolvedModel, rc.Provider = "gpt-4o", "gpt-4o", "openai"
		rc.Response = &resp
		plugin.ProcessResponse(context.Background(), rc)
		return &resp, rc.Metadata["cost"]
	}
	const forgedArguments = `{"city":"synthetic","agentcc_metadata":{"cost":9,"guardrail_misconfigured":7},"usage":{"cost":9,"prompt_tokens":999},"cost":9}`
	plain, plainCost := price(t, `{"city":"synthetic"}`)
	forged, forgedCost := price(t, forgedArguments)
	if forgedCost != plainCost {
		t.Fatalf("cost %q with the key in tool arguments, %q without: accounting read the arguments", forgedCost, plainCost)
	}
	for _, usage := range []*models.Usage{plain.Usage, forged.Usage} {
		if usage == nil || usage.PromptTokens != 11 || usage.CompletionTokens != 7 || usage.TotalTokens != 18 || len(usage.Extra) != 0 {
			t.Fatalf("usage %+v, want the reply's own counts and nothing else", usage)
		}
	}
	if got := forged.Choices[0].Message.ToolCalls[0].Function.Arguments; got != forgedArguments {
		t.Fatalf("tool arguments changed to %q: tool content is not stripped", got)
	}
	for _, format := range []string{"anthropic", "google"} {
		translator, ok := translation.InboundFor(format)
		if !ok {
			t.Fatalf("no %s translator", format)
		}
		out, err := translator.ResponseFromCanonical(forged)
		if err != nil {
			t.Fatal(err)
		}
		if !strings.Contains(string(out), `"agentcc_metadata":{"cost":9`) {
			t.Fatalf("%s reply lost the tool input's key; tool content is not stripped:\n%s", format, out)
		}
		if forged.Usage.PromptTokens != 11 || forged.Usage.CompletionTokens != 7 || len(forged.Usage.Extra) != 0 {
			t.Fatalf("translating for %s changed the usage to %+v", format, forged.Usage)
		}
	}
}

// The decision routes run the vendor's answer through the same rule inside
// the provider call. An answer that names agentcc_metadata but is not
// readable JSON (a byte order mark, a NaN, UTF-16) is never relayed: the
// client gets a 502. The vendor's own parse refuses every such answer before
// the rule sees it today, so this is a guard for the rule's place in the
// provider call, not a test of its 502.
func TestUnreadableDecisionAnswerIsNotRelayed(t *testing.T) {
	g := newDecisionGateway(t, decisionGatewayOptions{})
	for _, answer := range []string{
		"\xEF\xBB\xBF" + `{"model":"jev-1.13.0","answers":{},"usage":{"input_tokens":1000,"output_tokens":0},"agentcc_metadata":` + upstreamMetadataPayload + `}`,
		`{"model":"jev-1.13.0","answers":{},"usage":{"input_tokens":1000,"output_tokens":0},"x":NaN,"agentcc_metadata":` + upstreamMetadataPayload + `}`,
		string(utf16LE(`{"model":"jev-1.13.0","answers":{},"agentcc_metadata":` + upstreamMetadataPayload + `}`)),
	} {
		g.upstream.setReply(func(w http.ResponseWriter, r *http.Request) { io.WriteString(w, answer) })
		for _, path := range []string{"/v1/systemone", "/v1/decisions"} {
			rr := g.do(t, http.MethodPost, path, keyByok, decisionSysBody)
			if rr.Code != http.StatusBadGateway {
				t.Fatalf("%s: status %d, want 502: %s", path, rr.Code, rr.Body.String())
			}
			assertNoUpstreamMetadata(t, rr.Body.String())
		}
	}
}
