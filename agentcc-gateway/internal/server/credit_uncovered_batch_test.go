package server

import (
	"encoding/json"
	"fmt"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/batch"
)

// The items of a batch run at the same time and count like any other call. So one
// of them runs on a balance that covers none, and the batch does not send the
// others again.
func TestOneItemOfABatchRunsOnABalanceThatCoversNone(t *testing.T) {
	g := newUncoveredGateway(t, nil)
	g.ledger.SetMicros("org-m", 200_000) // more than the estimates of all items
	othersEnded := make(chan struct{})
	answer := upstreamStream(func(w http.ResponseWriter, _ *http.Request, model string) {
		<-othersEnded
		w.Header().Set("Content-Type", "application/json")
		_, _ = fmt.Fprintf(w, `{"id":"c1","object":"chat.completion","model":%q,"choices":[{"index":0,"message":{"role":"assistant","content":"done"},"finish_reason":"stop"}],"usage":{"prompt_tokens":10,"completion_tokens":1,"total_tokens":11,"cost":0.001}}`, model)
	})
	g.managed.responseWith.Store(&answer)

	const items = 4
	r := httptest.NewRequest(http.MethodPost, "/v1/batches", strings.NewReader(`{"requests":[`+strings.Repeat(fileBody(false)+",", items-1)+fileBody(false)+`]}`))
	r.Header.Set("Authorization", "Bearer "+managedOrgKey)
	r.Header.Set("Content-Type", "application/json")
	w := httptest.NewRecorder()
	g.srv.httpServer.Handler.ServeHTTP(w, r)
	var submitted struct{ ID string }
	_ = json.Unmarshal(w.Body.Bytes(), &submitted)
	b, ok := g.srv.batchProcessor.Get(submitted.ID)
	if w.Code != http.StatusAccepted || !ok {
		t.Fatalf("submit: HTTP %d %s", w.Code, w.Body)
	}
	// waitFor waits until n items have ended, and returns those with status.
	waitFor := func(n int, status string) (with []*batch.Result) {
		t.Helper()
		for end := time.Now().Add(10 * time.Second); ; time.Sleep(5 * time.Millisecond) {
			ended := 0
			with = nil
			for _, res := range b.GetResults() {
				if res.Status != "pending" {
					ended++
				}
				if res.Status == status {
					with = append(with, res)
				}
			}
			if ended >= n {
				return with
			}
			if time.Now().After(end) {
				close(othersEnded)
				t.Fatalf("%d of %d items ended, want %d", ended, items, n)
			}
		}
	}
	refused := waitFor(items-1, "error")
	close(othersEnded)
	if ran := waitFor(items, "success"); len(ran) != 1 || len(refused) != items-1 {
		t.Errorf("%d items ran and %d were refused, want 1 and %d", len(ran), len(refused), items-1)
	}
	for _, res := range refused {
		if !strings.Contains(res.Error, "held by requests in flight") {
			t.Errorf("item %d: %s", res.Index, res.Error)
		}
	}
	if n := g.managed.calls(); n != 1 {
		t.Errorf("the provider got %d calls, want 1", n)
	}
}
