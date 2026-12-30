package server

import (
	"fmt"
	"io"
	"net/http"
	"strings"
	"testing"
)

// The document behind an input_file's file_url reaches Gemini, and a link that no
// provider can fetch is refused before the call.
func TestResponsesCanonical_InputFileURL(t *testing.T) {
	const reply = `{"candidates":[{"content":{"role":"model","parts":[{"text":"42 EUR"}]},"finishReason":"STOP"}],"usageMetadata":{"promptTokenCount":12,"candidatesTokenCount":8,"totalTokenCount":20}}`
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
			ask := func(link string) string {
				return fmt.Sprintf(`{"model":"vertex_ai_global/gemini-3.8-flash","stream":%t,"input":[{"role":"user","content":[{"type":"input_text","text":"What is the total?"},{"type":"input_file","file_url":%q}]}]}`, stream, link)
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

			w := h.post(t, "sk-org-a", ask("file:///etc/passwd"), nil)
			if w.Code != http.StatusBadRequest || !strings.Contains(w.Body.String(), "file_url") || sent() != "" {
				t.Errorf("a local file: status %d, body %s, sent %q", w.Code, w.Body, sent())
			}
			w = h.post(t, "sk-org-a", ask("https://files.test/invoice.pdf"), nil)
			const want = `{"text":"What is the total?"},{"fileData":{"mimeType":"application/pdf","fileUri":"https://files.test/invoice.pdf"}}`
			if w.Code != http.StatusOK || !strings.Contains(w.Body.String(), "42 EUR") || !strings.Contains(sent(), want) {
				t.Errorf("status %d, body %s, sent %s", w.Code, w.Body, sent())
			}
			if drops := w.Header().Get("x-agentcc-translation-drops"); drops != "" {
				t.Errorf("the answer names %q", drops)
			}
		})
	}
}
