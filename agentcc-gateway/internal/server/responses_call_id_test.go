package server

import (
	"fmt"
	"io"
	"net/http"
	"strings"
	"testing"
)

// A tool output reaches Gemini with the name of its own call, and a request in which
// two calls wait under one call_id is refused ahead of the provider.
func TestResponsesCanonical_CallIDs(t *testing.T) {
	const reply = `{"candidates":[{"content":{"role":"model","parts":[{"text":"All done"}]},"finishReason":"STOP"}]}`
	const (
		search = `{"type":"function_call","call_id":"dup","name":"search","arguments":"{}"}`
		remove = `{"type":"function_call","call_id":"dup","name":"delete","arguments":"{}"}`
		found  = `{"type":"function_call_output","call_id":"dup","output":"found"}`
		gone   = `{"type":"function_call_output","call_id":"dup","output":"gone"}`
	)
	for _, stream := range []bool{false, true} {
		t.Run(fmt.Sprintf("stream=%t", stream), func(t *testing.T) {
			h, cleanup := newResponsesVertexHarness(t, func(w http.ResponseWriter, _ *http.Request, _ []byte) {
				if stream {
					w.Header().Set("Content-Type", "text/event-stream")
					fmt.Fprintf(w, "data: %s\n\n", reply)
					return
				}
				w.Header().Set("Content-Type", "application/json")
				io.WriteString(w, reply)
			}, nil)
			defer cleanup()
			ask := func(items ...string) string {
				return fmt.Sprintf(`{"model":"vertex_ai_global/gemini-3.8-flash","stream":%t,"input":[{"role":"user","content":"Clean up."},%s]}`, stream, strings.Join(items, ","))
			}
			sent := func() string {
				h.mu.Lock()
				defer h.mu.Unlock()
				var all []string
				for _, body := range h.captured {
					all = append(all, string(body))
				}
				return strings.Join(all, "\n")
			}

			w := h.post(t, "sk-org-a", ask(search, remove, found), nil)
			if w.Code != http.StatusBadRequest || !strings.Contains(w.Body.String(), "input[2]: function_call repeats the call_id") || sent() != "" {
				t.Errorf("two calls with one call_id: status %d, body %s, sent %q", w.Code, w.Body, sent())
			}
			w = h.post(t, "sk-org-a", ask(found), nil)
			if w.Code != http.StatusBadRequest || !strings.Contains(w.Body.String(), "input[1]: function_call_output must have the call_id") || sent() != "" {
				t.Errorf("an output without a call: status %d, body %s, sent %q", w.Code, w.Body, sent())
			}

			w = h.post(t, "sk-org-a", ask(search, found, remove, gone), nil)
			if w.Code != http.StatusOK || !strings.Contains(w.Body.String(), "All done") {
				t.Fatalf("a call_id again in a later turn: status %d, body %s", w.Code, w.Body)
			}
			for _, want := range []string{
				`"functionResponse":{"name":"search","response":{"result":"found"}}`,
				`"functionResponse":{"name":"delete","response":{"result":"gone"}}`,
			} {
				if !strings.Contains(sent(), want) {
					t.Errorf("sent %s, want %s in it", sent(), want)
				}
			}
		})
	}
}
