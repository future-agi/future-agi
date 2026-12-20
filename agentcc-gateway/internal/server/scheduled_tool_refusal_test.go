package server

import (
	"encoding/json"
	"fmt"
	"net/http"
	"net/http/httptest"
	"sync/atomic"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/scheduled"
)

// submitScheduledChat submits, as key, a job for the chat request body due a
// second from now, as submitScheduledModel does for a model, and returns its id.
func submitScheduledChat(t *testing.T, f *scheduledExecutionFixture, key, request string) string {
	t.Helper()
	body := fmt.Sprintf(`{"scheduled_at":%q,"webhook_url":"https://example.invalid/done","request":%s}`, time.Now().Add(time.Second).Format(time.RFC3339Nano), request)
	w := f.request(http.MethodPost, "/v1/scheduled", key, body)
	if w.Code != http.StatusCreated {
		t.Fatalf("submit returned %d", w.Code)
	}
	var j scheduled.ScheduledJob
	if err := json.Unmarshal(w.Body.Bytes(), &j); err != nil || j.ID == "" {
		t.Fatal("missing scheduled job id")
	}
	return j.ID
}

// End to end through the scheduler. A job whose tool settings the adapter
// refuses before any upstream call fails on its first attempt, though attempts
// remain, with no upstream call: every attempt would be refused the same way.
// The refusal reaches the executor in process, not as the answer's error code,
// so a job whose upstream answers 400 with that same code, invalid_tool_choice,
// is re-queued and uses every attempt, with one upstream call each. Both jobs
// store the fixed status line only, never the upstream's text.
func TestScheduledToolRefusalIsNotRetriedByTheScheduler(t *testing.T) {
	for _, tc := range []struct {
		name       string
		format     string
		toolChoice string
		refused    bool // the adapter refuses the request before any upstream call
	}{
		{"adapter refusal", "anthropic", `{"type":"bogus"}`, true},
		{"same code from upstream", "openai", `"auto"`, false},
	} {
		t.Run(tc.name, func(t *testing.T) {
			var calls atomic.Int32
			up := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				if r.Method != http.MethodPost {
					fmt.Fprint(w, `{"data":[]}`)
					return
				}
				calls.Add(1)
				w.Header().Set("Content-Type", "application/json")
				w.WriteHeader(http.StatusBadRequest)
				fmt.Fprint(w, `{"error":{"type":"invalid_request_error","code":"invalid_tool_choice","message":"synthetic upstream tool detail"}}`)
			}))
			t.Cleanup(up.Close)
			f := newScheduledExecutionFixture(t, func(cfg *config.Config) {
				cfg.Providers["sched-tools"] = config.ProviderConfig{APIFormat: tc.format, APIKey: "fixture-operator-sched-tools", BaseURL: up.URL, Models: []string{"tools-model"}}
			})
			scheduledInternalKey(t, f, nil)
			id := submitScheduledChat(t, f, scheduledPeer, `{"model":"tools-model","messages":[{"role":"user","content":"test"}],"tools":[{"type":"function","function":{"name":"lookup"}}],"tool_choice":`+tc.toolChoice+`}`)
			f.wait(t)
			job, err := f.srv.handlers.scheduledStore.Get(id)
			if err != nil {
				t.Fatal(err)
			}
			if job.MaxAttempts < 2 {
				t.Fatalf("max attempts %d leaves no room for a retry; the test would prove nothing", job.MaxAttempts)
			}
			wantAttempts, wantCalls := job.MaxAttempts, int32(job.MaxAttempts)
			if tc.refused {
				wantAttempts, wantCalls = 1, 0
			}
			if job.Status != scheduled.StatusFailed || job.Attempts != wantAttempts || job.Response != nil {
				t.Fatalf("status %q, error %q, attempts %d of %d; want failed after %d", job.Status, job.Error, job.Attempts, job.MaxAttempts, wantAttempts)
			}
			if want := "scheduled completion failed with status 400"; job.Error != want {
				t.Fatalf("stored error %q, want %q", job.Error, want)
			}
			if n := calls.Load(); n != wantCalls {
				t.Fatalf("upstream calls %d, want %d", n, wantCalls)
			}
			if n := f.calls.Load(); n != 0 {
				t.Fatalf("other upstream calls %d, want none", n)
			}
		})
	}
}
