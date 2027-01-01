package server

import (
	"fmt"
	"io"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync/atomic"
	"testing"
)

// A Bedrock stream that is cut within its first event costs its hold on credits, wherever
// in the event the cut is.
func TestABedrockStreamCutBeforeAnyEventCostsItsHold(t *testing.T) {
	w := httptest.NewRecorder()
	presenceAWSFrame(w, "chunk", `{"type":"message_start"}`)
	event := w.Body.String()
	for name, adapter := range map[string]int{"invoke": 5, "converse": 6} {
		a := upInt2Adapters[adapter]
		for _, tc := range []struct {
			name      string
			sent      int
			retry     bool
			balance   int64
			wantCalls int32
		}{
			{"4 bytes", 4, false, 1_000_000, 1},
			{"40 bytes", 40, false, 1_000_000, 1},
			{"retry funded", 4, true, 1_000_000, 2},
			{"retry unfunded", 4, true, 656, 1},
		} {
			t.Run(name+"/"+tc.name, func(t *testing.T) {
				var calls atomic.Int32
				up := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
					if r.Method != http.MethodPost || !containsPath(r.URL.Path, a.path) {
						w.WriteHeader(http.StatusNotFound)
						return
					}
					_, _ = io.Copy(io.Discard, r.Body)
					calls.Add(1)
					_, _ = io.WriteString(w, event[:tc.sent])
				}))
				defer up.Close()
				g := upInt2Gateway(t, a, up.URL)
				g.grant(t, "org-m", tc.balance)
				var headers map[string]string
				if tc.retry {
					headers = map[string]string{"x-agentcc-config": `{"retry":{"max_retries":1,"initial_delay":"1ms","on_status_codes":[502]}}`}
				}
				body := fmt.Sprintf(`{"model":%q,"stream":true,"max_tokens":64,"messages":[{"role":"user","content":"hi"}]}`, a.model)
				w := g.chat(t, body, headers)
				wantErrorCode(t, w, http.StatusBadGateway, "provider_0")
				if !strings.Contains(w.Body.String(), "upstream connection closed") {
					t.Errorf("missing connection error: %s", w.Body)
				}
				if got := calls.Load(); got != tc.wantCalls {
					t.Errorf("upstream calls = %d, want %d", got, tc.wantCalls)
				}
				// Each accepted attempt costs its estimate. The request settles once.
				want := 656 * int64(tc.wantCalls)
				h := w.Result().Header
				if h.Get("x-agentcc-charge-known") != "true" || h.Get("x-agentcc-charge-billable") != "true" ||
					h.Get("x-agentcc-charge") != fmt.Sprintf("%.6f", float64(want)/1e6) {
					t.Errorf("charge headers = %v, want a known billable charge of %d micros", h, want)
				}
				spent, held := settledAccount(t, g)
				if spent != want || held != 0 {
					t.Errorf("charged %d, held %d, want %d and 0", spent, held, want)
				}
				if recs := g.outbox("org-m"); len(recs) != 1 || recs[0]["kind"] != "spend" || recs[0]["billed_micros"] != fmt.Sprint(want) {
					t.Errorf("settlements = %v, want one spend of %d", recs, want)
				}
			})
		}
	}
}
