package server

import (
	"bytes"
	"fmt"
	"io"
	"mime/multipart"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
	"time"
)

// droppedTerminalUpstream serves native streams whose terminal event names
// agentcc_metadata in data that is not readable JSON (a NaN in it), so the
// gateway does not relay that event's data. untagged sends the Responses
// terminal event without an event: line, its type in its data alone.
func droppedTerminalUpstream(t *testing.T, untagged bool) *httptest.Server {
	t.Helper()
	ts := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		var stream string
		switch {
		case strings.HasSuffix(r.URL.Path, "/messages"):
			stream = "event: message_start\ndata: {\"type\":\"message_start\",\"message\":{\"id\":\"msg_1\",\"type\":\"message\",\"role\":\"assistant\",\"model\":\"claude-sonnet-5-5\",\"content\":[],\"usage\":{\"input_tokens\":5,\"output_tokens\":1}}}\n\n" +
				unchangedDelta +
				"event: message_stop\ndata: {\"type\":\"message_stop\",\"x\":NaN,\"agentcc_metadata\":" + upstreamMetadataPayload + "}\n\n"
		case strings.HasSuffix(r.URL.Path, "/responses"):
			terminal := "data: {\"type\":\"response.completed\",\"sequence_number\":2,\"response\":{\"id\":\"resp_1\",\"status\":\"completed\",\"model\":\"gpt-4o\"},\"x\":NaN,\"agentcc_metadata\":" + upstreamMetadataPayload + "}\n\n"
			if !untagged {
				terminal = "event: response.completed\n" + terminal
			}
			stream = unchangedResponsesDelta + terminal
		default:
			io.WriteString(w, `{"data":[]}`) // the startup connectivity check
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

// A terminal event the gateway does not relay (it names agentcc_metadata in
// data that is not readable JSON) does not end the stream as a finished one:
// the client gets the route's error event in its place, with or without
// x-agentcc-include-metadata, and no empty terminal event. A Responses
// terminal event with no event: line is recognised from its data.
func TestDroppedTerminalEventEndsTheStreamWithAnError(t *testing.T) {
	for _, tc := range []struct {
		name     string
		route    streamRoute
		untagged bool
		relayed  string
	}{
		{"messages", nativeRoute, false, unchangedDelta},
		{"responses", responsesRoute, false, unchangedResponsesDelta},
		{"responses, type in data only", responsesRoute, true, unchangedResponsesDelta},
	} {
		for _, include := range []bool{false, true} {
			t.Run(fmt.Sprintf("%s/include_metadata=%v", tc.name, include), func(t *testing.T) {
				capture := &capturePlugin{}
				gateway := streamingGateway(t, droppedTerminalUpstream(t, tc.untagged).URL, capture)
				headers := map[string]string{"Authorization": "Bearer synthetic-key"}
				if include {
					headers["x-agentcc-include-metadata"] = "true"
				}
				resp, body := postStream(t, gateway, tc.route, headers)
				if resp.StatusCode != http.StatusOK {
					t.Fatalf("status %d: %s", resp.StatusCode, body)
				}
				if !strings.Contains(body, tc.relayed) {
					t.Fatalf("the events ahead of the terminal one were not relayed:\n%s", body)
				}
				assertNoUpstreamMetadata(t, body)
				assertNotFinished(t, body)
				if _, message := streamError(t, body); !strings.Contains(message, "could not be read") {
					t.Fatalf("stream ended with %q, want the unreadable terminal event reported:\n%s", message, body)
				}
				// The request is recorded as the failure the client saw.
				if got := capture.status.Load(); got != http.StatusBadGateway {
					t.Fatalf("request recorded as %d, want 502", got)
				}
				if runs := capture.runs.Load(); runs != 1 {
					t.Fatalf("post-plugins ran %d times, want once", runs)
				}
			})
		}
	}
}

// metadataBodyUpstream answers the native calls that return a whole body
// with one carrying the upstream's agentcc_metadata at its top level and
// nested: count_tokens with 200, messages and generateContent / countTokens
// with 400, a transcription with 200 in verbose_json. unreadable puts a byte
// order mark ahead of each JSON body, which a lenient client skips.
func metadataBodyUpstream(t *testing.T, unreadable bool) *httptest.Server {
	t.Helper()
	ts := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		_, _ = io.ReadAll(r.Body)
		var status int
		var body string
		switch {
		case strings.HasSuffix(r.URL.Path, "/count_tokens"):
			status, body = http.StatusOK, `{"input_tokens":5,"context":{"Agentcc_Metadata":`+upstreamMetadataPayload+`},"agentcc_metadata":`+upstreamMetadataPayload+`}`
		case strings.HasSuffix(r.URL.Path, "/messages"):
			status, body = http.StatusBadRequest, `{"type":"error","error":{"type":"invalid_request_error","message":"synthetic refusal","AGENTCC_METADATA":`+upstreamMetadataPayload+`},"agentcc_metadata":`+upstreamMetadataPayload+`}`
		case strings.HasSuffix(r.URL.Path, ":generateContent"), strings.HasSuffix(r.URL.Path, ":countTokens"):
			status, body = http.StatusBadRequest, `{"error":{"code":400,"message":"synthetic refusal","status":"INVALID_ARGUMENT","details":[{"AgentCC_metadata":`+upstreamMetadataPayload+`}]},"Agentcc_Metadata":`+upstreamMetadataPayload+`}`
		case strings.HasSuffix(r.URL.Path, "/audio/transcriptions"):
			status, body = http.StatusOK, `{"text":"synthetic words","segments":[{"id":0,"text":"synthetic words","AGENTCC_METADATA":`+upstreamMetadataPayload+`}],"agentcc_metadata":`+upstreamMetadataPayload+`}`
		default:
			io.WriteString(w, `{"data":[]}`) // the startup connectivity check
			return
		}
		if unreadable {
			body = "\xEF\xBB\xBF" + body
		}
		w.Header().Set("Content-Type", "application/json")
		w.WriteHeader(status)
		io.WriteString(w, body)
	}))
	t.Cleanup(ts.Close)
	return ts
}

// The native routes that relay a whole upstream body as JSON: Anthropic
// count_tokens, an Anthropic or GenAI refusal (>= 400), GenAI countTokens.
// keep is a field each readable reply must keep.
var metadataBodyRoutes = []struct {
	route  streamRoute
	status int
	keep   string
}{
	{streamRoute{"messages count_tokens", "/v1/messages/count_tokens", `{"model":"claude-sonnet-5-5","messages":[{"role":"user","content":"hi"}]}`}, http.StatusOK, `"input_tokens":5`},
	{streamRoute{"messages refusal", "/v1/messages", `{"model":"claude-sonnet-5-5","max_tokens":32,"messages":[{"role":"user","content":"hi"}]}`}, http.StatusBadRequest, "synthetic refusal"},
	{streamRoute{"genai refusal", "/v1beta/models/gemini-3.7-flash:generateContent", `{"contents":[{"role":"user","parts":[{"text":"hi"}]}]}`}, http.StatusBadRequest, "synthetic refusal"},
	{streamRoute{"genai countTokens refusal", "/v1beta/models/gemini-3.7-flash:countTokens", `{"contents":[{"role":"user","parts":[{"text":"hi"}]}]}`}, http.StatusBadRequest, "synthetic refusal"},
}

// A body relayed whole (count_tokens, a refusal) never carries an
// agentcc_metadata the upstream wrote, at any depth; the rest of it and its
// status are kept. One that names the key but is not readable JSON is not
// relayed: the client gets the gateway's 502 instead.
func TestRelayedBodiesDropUpstreamMetadata(t *testing.T) {
	for _, unreadable := range []bool{false, true} {
		gateway := streamingGateway(t, metadataBodyUpstream(t, unreadable).URL)
		for _, tc := range metadataBodyRoutes {
			t.Run(fmt.Sprintf("%s/unreadable=%v", tc.route.name, unreadable), func(t *testing.T) {
				resp, body := postStream(t, gateway, tc.route, map[string]string{"Authorization": "Bearer synthetic-key"})
				assertNoUpstreamMetadata(t, body)
				if unreadable {
					if resp.StatusCode != http.StatusBadGateway || strings.Contains(body, "synthetic refusal") || strings.Contains(body, "\xEF\xBB\xBF") {
						t.Fatalf("status %d, want the gateway's 502 instead of the body: %s", resp.StatusCode, body)
					}
					return
				}
				if resp.StatusCode != tc.status || !strings.Contains(body, tc.keep) {
					t.Fatalf("status %d, want %d with %s: %s", resp.StatusCode, tc.status, tc.keep, body)
				}
				if top, _ := metadataKeys(t, body); top == nil || len(top) != 0 {
					t.Fatalf("reply is not an object without agentcc_metadata:\n%s", body)
				}
			})
		}
	}
}

// transcribe posts a synthetic audio file to the gateway's transcription
// route, asking for responseFormat.
func transcribe(t *testing.T, gatewayURL, responseFormat string) (*http.Response, string) {
	t.Helper()
	var form bytes.Buffer
	mw := multipart.NewWriter(&form)
	part, err := mw.CreateFormFile("file", "synthetic.wav")
	if err != nil {
		t.Fatal(err)
	}
	if _, err := part.Write([]byte("synthetic audio bytes")); err != nil {
		t.Fatal(err)
	}
	for name, value := range map[string]string{"model": "gpt-4o", "response_format": responseFormat} {
		if err := mw.WriteField(name, value); err != nil {
			t.Fatal(err)
		}
	}
	if err := mw.Close(); err != nil {
		t.Fatal(err)
	}
	req, err := http.NewRequest(http.MethodPost, gatewayURL+"/v1/audio/transcriptions", &form)
	if err != nil {
		t.Fatal(err)
	}
	req.Header.Set("Content-Type", mw.FormDataContentType())
	req.Header.Set("Authorization", "Bearer synthetic-key")
	resp, err := http.DefaultClient.Do(req)
	if err != nil {
		t.Fatal(err)
	}
	defer resp.Body.Close()
	raw, err := io.ReadAll(resp.Body)
	if err != nil {
		t.Fatal(err)
	}
	return resp, string(raw)
}

// A JSON transcript (verbose_json here) is relayed without the upstream's
// agentcc_metadata, at any depth, and keeps its text and segments; one that
// names the key but is not readable JSON is not relayed.
func TestTranscriptDropsUpstreamMetadata(t *testing.T) {
	for _, unreadable := range []bool{false, true} {
		t.Run(fmt.Sprintf("unreadable=%v", unreadable), func(t *testing.T) {
			resp, body := transcribe(t, streamingGateway(t, metadataBodyUpstream(t, unreadable).URL), "verbose_json")
			assertNoUpstreamMetadata(t, body)
			if unreadable {
				if resp.StatusCode != http.StatusBadGateway || strings.Contains(body, "synthetic words") {
					t.Fatalf("status %d, want the gateway's 502 instead of the transcript: %s", resp.StatusCode, body)
				}
				return
			}
			if resp.StatusCode != http.StatusOK || !strings.Contains(body, `"segments":[{"id":0,"text":"synthetic words"}]`) {
				t.Fatalf("status %d, want the transcript with its segments: %s", resp.StatusCode, body)
			}
		})
	}
}

// A text transcript is not JSON: it is relayed byte for byte, even when the
// words in it spell the key.
func TestTextTranscriptIsRelayedAsItIs(t *testing.T) {
	const words = "synthetic words about agentcc_metadata"
	upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if !strings.HasSuffix(r.URL.Path, "/audio/transcriptions") {
			io.WriteString(w, `{"data":[]}`)
			return
		}
		_, _ = io.ReadAll(r.Body)
		w.Header().Set("Content-Type", "text/plain; charset=utf-8")
		io.WriteString(w, words)
	}))
	t.Cleanup(upstream.Close)
	resp, body := transcribe(t, streamingGateway(t, upstream.URL), "text")
	if resp.StatusCode != http.StatusOK || body != words {
		t.Fatalf("status %d body %q, want the text as sent", resp.StatusCode, body)
	}
}

// /v1/systemone and /v1/decisions relay the vendor's answer byte for byte,
// except for an agentcc_metadata the vendor wrote, at any depth, which is
// not relayed.
func TestDecisionAnswerDropsUpstreamMetadata(t *testing.T) {
	g := newDecisionGateway(t, decisionGatewayOptions{})
	g.upstream.setReply(func(w http.ResponseWriter, r *http.Request) {
		io.WriteString(w, `{"model":"jev-1.13.0","answers":{"resolved":{"type":"noul","noul":0.9,"agentcc_metadata":`+upstreamMetadataPayload+`}},"usage":{"input_tokens":1000,"output_tokens":0},"AGENTCC_METADATA":`+upstreamMetadataPayload+`}`)
	})
	for _, path := range []string{"/v1/systemone", "/v1/decisions"} {
		t.Run(path, func(t *testing.T) {
			rr := g.do(t, http.MethodPost, path, keyByok, decisionSysBody)
			if rr.Code != http.StatusOK {
				t.Fatalf("status %d: %s", rr.Code, rr.Body.String())
			}
			assertNoUpstreamMetadata(t, rr.Body.String())
			if rr.Body.String() != decisionAnswer {
				t.Fatalf("answer = %s, want the vendor's answer without the key: %s", rr.Body.String(), decisionAnswer)
			}
		})
	}
}
