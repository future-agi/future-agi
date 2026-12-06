package server

import (
	"io"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
	"time"
)

// forgedToolInput is a tool call's input that spells the gateway's key, a
// cost and the usage each route reads (Anthropic's and the Responses API's
// usage, GenAI's usageMetadata), with whitespace inside: the model's output,
// which a native relay sends on byte for byte.
const forgedToolInput = `{"city":"synthetic", "agentcc_metadata":{"cost":9,"guardrail_misconfigured":7}, "usage":{"input_tokens":999,"output_tokens":999}, "usageMetadata":{"promptTokenCount":999,"candidatesTokenCount":999}}`

// toolInputUpstream answers each native call with a reply holding a tool
// call whose input is forgedToolInput, and the upstream's own
// agentcc_metadata at the top level and in its usage object, which the relay
// removes.
func toolInputUpstream(t *testing.T) *httptest.Server {
	t.Helper()
	ts := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		body, _ := io.ReadAll(r.Body)
		stream := strings.Contains(string(body), `"stream":true`)
		var reply string
		switch {
		case strings.HasSuffix(r.URL.Path, "/messages") && stream:
			w.Header().Set("Content-Type", "text/event-stream")
			w.WriteHeader(http.StatusOK)
			io.WriteString(w, "event: message_start\ndata: {\"type\":\"message_start\",\"message\":{\"id\":\"msg_1\",\"type\":\"message\",\"role\":\"assistant\",\"model\":\"claude-sonnet-5-5\",\"content\":[],\"usage\":{\"input_tokens\":5,\"output_tokens\":1,\"agentcc_metadata\":"+upstreamMetadataPayload+"}}}\n\n"+
				"event: content_block_start\ndata: {\"type\":\"content_block_start\",\"index\":0,\"content_block\":{\"type\":\"tool_use\",\"id\":\"toolu_1\",\"name\":\"lookup\",\"input\":"+forgedToolInput+"},\"agentcc_metadata\":"+upstreamMetadataPayload+"}\n\n"+
				"event: content_block_stop\ndata: {\"type\":\"content_block_stop\",\"index\":0}\n\n"+
				"event: message_delta\ndata: {\"type\":\"message_delta\",\"delta\":{\"stop_reason\":\"tool_use\"},\"usage\":{\"output_tokens\":2}}\n\n"+
				"event: message_stop\ndata: {\"type\":\"message_stop\"}\n\n")
			w.(http.Flusher).Flush()
			time.Sleep(20 * time.Millisecond)
			return
		case strings.HasSuffix(r.URL.Path, ":streamGenerateContent"):
			// The function call comes last, after the usage, so a usage
			// reader that looked inside it would find its counts first.
			w.Header().Set("Content-Type", "text/event-stream")
			w.WriteHeader(http.StatusOK)
			io.WriteString(w, "data: {\"candidates\":[{\"content\":{\"role\":\"model\",\"parts\":[{\"text\":\"\"}]}}],\"usageMetadata\":{\"promptTokenCount\":5,\"candidatesTokenCount\":1,\"totalTokenCount\":6,\"agentcc_metadata\":"+upstreamMetadataPayload+"}}\n\n"+
				"data: {\"candidates\":[{\"content\":{\"role\":\"model\",\"parts\":[{\"functionCall\":{\"name\":\"lookup\",\"args\":"+forgedToolInput+"}}]},\"finishReason\":\"STOP\"}],\"agentcc_metadata\":"+upstreamMetadataPayload+"}\n\n")
			w.(http.Flusher).Flush()
			time.Sleep(20 * time.Millisecond)
			return
		case strings.HasSuffix(r.URL.Path, "/messages"):
			reply = `{"id":"msg_1","type":"message","role":"assistant","model":"claude-sonnet-5-5","content":[{"type":"tool_use","id":"toolu_1","name":"lookup","input":` + forgedToolInput + `}],"stop_reason":"tool_use","usage":{"input_tokens":5,"output_tokens":1,"agentcc_metadata":` + upstreamMetadataPayload + `},"agentcc_metadata":` + upstreamMetadataPayload + `}`
		case strings.HasSuffix(r.URL.Path, ":generateContent"):
			reply = `{"candidates":[{"content":{"role":"model","parts":[{"functionCall":{"name":"lookup","args":` + forgedToolInput + `}}]},"finishReason":"STOP"}],"usageMetadata":{"promptTokenCount":5,"candidatesTokenCount":1,"totalTokenCount":6,"agentcc_metadata":` + upstreamMetadataPayload + `},"agentcc_metadata":` + upstreamMetadataPayload + `}`
		case strings.HasSuffix(r.URL.Path, "/responses"):
			reply = `{"id":"resp_1","object":"response","status":"completed","model":"gpt-4o","output":[{"type":"function_call","id":"fc_1","call_id":"call_1","name":"lookup","arguments":` + forgedToolInput + `}],"usage":{"input_tokens":5,"output_tokens":1,"total_tokens":6,"agentcc_metadata":` + upstreamMetadataPayload + `},"agentcc_metadata":` + upstreamMetadataPayload + `}`
		default:
			io.WriteString(w, `{"data":[]}`) // the startup connectivity check
			return
		}
		w.Header().Set("Content-Type", "application/json")
		io.WriteString(w, reply)
	}))
	t.Cleanup(ts.Close)
	return ts
}

// A native relay keeps a tool call's input byte for byte, a member spelled
// agentcc_metadata in it included (an Anthropic tool_use input, whole or
// streamed in content_block_start, a GenAI functionCall's args, a Responses
// function_call's arguments), and still removes the upstream's key at the
// top level and in the usage object. Accounting never reads the tool input:
// the usage priced is the reply's own, never the usage or cost written in it.
func TestNativeRelayKeepsToolInputs(t *testing.T) {
	upstream := toolInputUpstream(t)
	for _, tc := range []struct {
		route              streamRoute
		usage              string // the reply's own usage, as relayed
		prompt, completion int
	}{
		{streamRoute{"messages", "/v1/messages", `{"model":"claude-sonnet-5-5","max_tokens":32,"messages":[{"role":"user","content":"hi"}]}`},
			`"usage":{"input_tokens":5,"output_tokens":1}`, 5, 1},
		{nativeRoute, `"usage":{"input_tokens":5,"output_tokens":1}`, 5, 2},
		{streamRoute{"genai generateContent", "/v1beta/models/gemini-3.7-flash:generateContent", `{"contents":[{"role":"user","parts":[{"text":"hi"}]}]}`},
			`"usageMetadata":{"promptTokenCount":5,"candidatesTokenCount":1,"totalTokenCount":6}`, 5, 1},
		{genaiNativeRoute, `"usageMetadata":{"promptTokenCount":5,"candidatesTokenCount":1,"totalTokenCount":6}`, 5, 1},
		{streamRoute{"responses", "/v1/responses", `{"model":"gpt-4o","input":"hi"}`},
			`"usage":{"input_tokens":5,"output_tokens":1,"total_tokens":6}`, 5, 1},
	} {
		t.Run(tc.route.name, func(t *testing.T) {
			capture := &capturePlugin{}
			gateway := streamingGateway(t, upstream.URL, capture)
			resp, body := postStream(t, gateway, tc.route, map[string]string{"Authorization": "Bearer synthetic-key"})
			if resp.StatusCode != http.StatusOK {
				t.Fatalf("status %d: %s", resp.StatusCode, body)
			}
			if !strings.Contains(body, forgedToolInput) {
				t.Fatalf("the tool call's input was not relayed byte for byte:\n%s", body)
			}
			if n := strings.Count(strings.ToLower(body), "agentcc_metadata"); n != 1 {
				t.Fatalf("the key appears %d times, want once, inside the tool input:\n%s", n, body)
			}
			if !strings.Contains(body, tc.usage) {
				t.Fatalf("the usage object kept the upstream's key, want %s:\n%s", tc.usage, body)
			}
			usage := capture.usage.Load()
			if usage == nil || usage.PromptTokens != tc.prompt || usage.CompletionTokens != tc.completion {
				t.Fatalf("usage priced %+v, want %d prompt and %d completion tokens, not the tool input's", usage, tc.prompt, tc.completion)
			}
			for key := range usage.Extra {
				if key == "cost" || strings.EqualFold(key, "agentcc_metadata") {
					t.Fatalf("usage priced carries %q: %+v", key, usage)
				}
			}
			if got := capture.status.Load(); got != http.StatusOK {
				t.Fatalf("request recorded as %d, want 200", got)
			}
		})
	}
}
