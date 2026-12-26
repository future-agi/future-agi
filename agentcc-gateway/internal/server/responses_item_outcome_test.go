package server

// How a failed output item ends, or does not end, a native /v1/responses
// stream (issue #7904).

import (
	"io"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
)

const (
	itemStreamCreated   = "event: response.created\ndata: {\"type\":\"response.created\",\"response\":{\"id\":\"resp_1\",\"object\":\"response\",\"status\":\"in_progress\",\"output\":[]}}\n\n"
	itemStreamCompleted = "event: response.completed\ndata: {\"type\":\"response.completed\",\"response\":{\"id\":\"resp_1\",\"object\":\"response\",\"status\":\"completed\",\"output\":[],\"usage\":{\"input_tokens\":5,\"output_tokens\":2,\"total_tokens\":7}}}\n\n"
)

func itemStreamDone(item string) string {
	return "event: response.output_item.done\ndata: {\"type\":\"response.output_item.done\",\"output_index\":0,\"item\":" + item + "}\n\n"
}

// postItemStream relays upstreamBody through the gateway and returns what the
// client got, with the status the request was recorded as.
func postItemStream(t *testing.T, upstreamBody string) (status int, body string, recorded int64) {
	t.Helper()
	upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if !strings.HasSuffix(r.URL.Path, "/responses") {
			io.WriteString(w, `{"data":[]}`) // the startup connectivity check
			return
		}
		w.Header().Set("Content-Type", "text/event-stream")
		io.WriteString(w, upstreamBody)
	}))
	t.Cleanup(upstream.Close)
	capture := &capturePlugin{}
	gateway := streamingGateway(t, upstream.URL, capture)

	resp, body := postStream(t, gateway, b3ResponsesRoute, nil)
	return resp.StatusCode, body, int64(capture.status.Load())
}

// An MCP item reports its own outcome, and another item's error field is not a
// failure by itself: the stream reaches the client unchanged.
func TestResponsesStreamNonfatalItemIsRelayed(t *testing.T) {
	items := map[string]string{
		"failed mcp_call":                  `{"id":"m1","type":"mcp_call","status":"failed","error":"tool refused"}`,
		"failed mcp_list_tools":            `{"id":"m2","type":"mcp_list_tools","status":"failed","error":"unreachable"}`,
		"completed item with an error":     `{"id":"w1","type":"web_search_call","status":"completed","error":"one source failed"}`,
		"item with an error and no status": `{"id":"w2","type":"web_search_call","error":"one source failed"}`,
	}
	for name, item := range items {
		t.Run(name, func(t *testing.T) {
			upstream := itemStreamCreated + itemStreamDone(item) + itemStreamCompleted
			_, body, recorded := postItemStream(t, upstream)

			if body != upstream {
				t.Errorf("stream changed:\n%s", body)
			}
			if recorded != http.StatusOK {
				t.Errorf("request recorded as %d, want 200", recorded)
			}
		})
	}
}

// A failed item of another type, data that is no JSON, or an error event with
// nothing in it ends the stream with one error event instead of a completion.
func TestResponsesStreamFatalEventEndsWithOneError(t *testing.T) {
	cases := map[string]string{
		"failed item":               itemStreamDone(`{"id":"f1","type":"file_search_call","status":"failed"}`),
		"failed item with an error": itemStreamDone(`{"id":"f2","type":"web_search_call","status":"failed","error":"boom"}`),
		"malformed data":            "event: response.output_item.done\ndata: {\"type\":\"response.output_item.done\",\n\n",
		"error event without data":  "event: error\n\n",
	}
	for name, fatal := range cases {
		t.Run(name, func(t *testing.T) {
			status, body, recorded := postItemStream(t, itemStreamCreated+fatal+itemStreamCompleted)

			if status != http.StatusOK {
				t.Errorf("status = %d, want the 200 the stream started with", status)
			}
			b3ResponsesStreamError(t, body)
			errorEvents := 0
			for _, frame := range b3SSEFrames(body) {
				switch frame.event {
				case "error":
					errorEvents++
				case "response.completed":
					t.Errorf("a failed stream says it completed:\n%s", body)
				}
			}
			if errorEvents != 1 {
				t.Errorf("%d error events, want 1:\n%s", errorEvents, body)
			}
			if recorded != http.StatusBadGateway {
				t.Errorf("request recorded as %d, want 502", recorded)
			}
		})
	}
}
