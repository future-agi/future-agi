package server

import (
	"fmt"
	"io"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
)

// A stream that the provider broke off is an error for the caller. On credits it costs
// what it cost when the gateway took it for an answer that had ended.
func TestABrokenStreamCostsWhatItDid(t *testing.T) {
	const (
		gemini    = "data: {\"candidates\":[{\"content\":{\"role\":\"model\",\"parts\":[{\"text\":\"hello\"}]}}]%s}\n\n"
		cohere    = "data: {\"type\":\"message-start\",\"id\":\"c1\"}\n\ndata: {\"type\":\"content-delta\",\"delta\":{\"message\":{\"content\":{\"text\":\"hello\"}}}}\n\n"
		withUsage = "data: {\"type\":\"message-end\",\"delta\":{\"finish_reason\":\"ERROR\",\"usage\":{\"tokens\":{\"input_tokens\":10,\"output_tokens\":500}}}}\n\n"
	)
	for name, tc := range map[string]struct {
		adapter      int
		stream       string
		small, large int64 // with an output limit of 64 and of 4096 tokens
	}{
		"Gemini, nothing told":    {3, fmt.Sprintf(gemini, ""), 656, 40976},
		"Gemini, thoughts told":   {3, fmt.Sprintf(gemini, `,"usageMetadata":{"promptTokenCount":10,"thoughtsTokenCount":500,"totalTokenCount":510}`) + fmt.Sprintf(gemini, ""), 5303, 40976},
		"Cohere, nothing told":    {4, cohere, 656, 40976},
		"Cohere, ERROR and usage": {4, cohere + withUsage, 5271, 5271},
	} {
		for limit, want := range map[int]int64{64: tc.small, 4096: tc.large} {
			for _, path := range managedSurfaces {
				t.Run(fmt.Sprintf("%s/%d/%s", name, limit, path), func(t *testing.T) {
					up := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
						if r.Method != http.MethodPost {
							w.WriteHeader(http.StatusNotFound)
							return
						}
						_, _ = io.Copy(io.Discard, r.Body)
						w.Header().Set("Content-Type", "text/event-stream")
						_, _ = io.WriteString(w, tc.stream)
					}))
					defer up.Close()
					a := upInt2Adapters[tc.adapter]
					g := upInt2Gateway(t, a, up.URL)
					w := postAs(g.srv, managedOrgKey, path, fmt.Sprintf(`{"model":%q,"stream":true,"max_tokens":%d,"messages":[{"role":"user","content":"hi"}]}`, a.model, limit))
					spent, held := settledAccount(t, g)
					if spent != want || held != 0 || !strings.Contains(w.Body.String(), `"error"`) {
						t.Errorf("charged %d, held %d, want %d and an error: %s", spent, held, want, w.Body.String())
					}
				})
			}
		}
	}
}
