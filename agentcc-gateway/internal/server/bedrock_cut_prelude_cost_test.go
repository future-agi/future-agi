package server

import (
	"fmt"
	"io"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
)

// A Bedrock stream that is cut within its first event costs its hold on credits, wherever
// in the event the cut is.
func TestABedrockStreamCutBeforeAnyEventCostsItsHold(t *testing.T) {
	w := httptest.NewRecorder()
	presenceAWSFrame(w, "chunk", `{"type":"message_start"}`)
	event := w.Body.String()
	for name, adapter := range map[string]int{"invoke": 5, "converse": 6} {
		for _, sent := range []int{4, 40} {
			t.Run(fmt.Sprintf("%s/%d bytes", name, sent), func(t *testing.T) {
				up := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
					if r.Method != http.MethodPost {
						w.WriteHeader(http.StatusNotFound)
						return
					}
					_, _ = io.Copy(io.Discard, r.Body)
					_, _ = io.WriteString(w, event[:sent])
				}))
				defer up.Close()
				a := upInt2Adapters[adapter]
				g := upInt2Gateway(t, a, up.URL)
				w := postAs(g.srv, managedOrgKey, "/v1/chat/completions", fmt.Sprintf(`{"model":%q,"stream":true,"max_tokens":64,"messages":[{"role":"user","content":"hi"}]}`, a.model))
				spent, held := settledAccount(t, g)
				if w.Code != http.StatusBadGateway || !strings.Contains(w.Body.String(), "upstream connection closed") {
					t.Errorf("got %d: %s, want a 502 that says the connection closed", w.Code, w.Body.String())
				}
				if spent != 656 || held != 0 {
					t.Errorf("charged %d, held %d, want 656 and 0", spent, held)
				}
			})
		}
	}
}
