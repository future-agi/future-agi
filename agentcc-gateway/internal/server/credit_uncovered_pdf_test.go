package server

import (
	"fmt"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/models"
)

// Two estimates of a call with a small PDF fit in $0.10, but what one can cost does
// not. So one such call runs at a time, and the next is served when it is settled.
func TestPDFCallsThatTheBalanceDoesNotCoverRunOneAtATime(t *testing.T) {
	const balance = 100_000
	body := feeBody(readsFiles, pdfFile(40))
	g := newFeeGateway(t, 0)
	var held int64
	g.srv.handlers.hookObserver = func(hook, _ string, _ *models.RequestContext) {
		if hook == hookRewriteUpstream {
			held = g.account(t, "org-m").HeldMicros
		}
	}
	if w := g.chat(t, body, nil); w.Code != http.StatusOK || held <= balance {
		t.Fatalf("HTTP %d: it can cost %d, want more than the balance: %s", w.Code, held, w.Body)
	}

	g = newFeeGateway(t, 0)
	g.ledger.SetMicros("org-m", balance)
	dispatched, release := make(chan struct{}, 3), make(chan struct{})
	answer := upstreamStream(func(w http.ResponseWriter, _ *http.Request, model string) {
		dispatched <- struct{}{}
		<-release
		w.Header().Set("Content-Type", "application/json")
		fmt.Fprintf(w, `{"id":"c","object":"chat.completion","model":%q,"choices":[{"index":0,"message":{"role":"assistant","content":"hi"},"finish_reason":"stop"}],"usage":{"prompt_tokens":2000,"completion_tokens":100,"total_tokens":2100,"cost":0.01}}`, model)
	})
	g.managed.responseWith.Store(&answer)
	answers := make(chan *httptest.ResponseRecorder, 2)
	for range 2 {
		go func() { answers <- g.chat(t, body, nil) }()
	}
	<-dispatched
	select {
	case <-dispatched:
		t.Error("both calls were sent")
	case w := <-answers:
		if w.Code != http.StatusPaymentRequired || !strings.Contains(w.Body.String(), "agentcc_in_flight") {
			t.Errorf("the second call: HTTP %d, want the in-flight 402: %s", w.Code, w.Body)
		}
		if estimate := g.account(t, "org-m").HeldMicros; estimate == 0 || 2*estimate > balance {
			t.Errorf("one call holds %d, want so little that two fit in %d", estimate, balance)
		}
	case <-time.After(10 * time.Second):
		t.Error("the second call was not answered")
	}
	close(release)
	if w := <-answers; w.Code != http.StatusOK {
		t.Errorf("the call that ran: HTTP %d: %s", w.Code, w.Body)
	}
	if w := g.chat(t, body, nil); w.Code != http.StatusOK {
		t.Errorf("the call after it: HTTP %d: %s", w.Code, w.Body)
	}
}
