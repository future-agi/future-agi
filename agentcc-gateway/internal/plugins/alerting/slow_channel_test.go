package alerting

import (
	"context"
	"net/http"
	"net/http/httptest"
	"sync"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

// An org's slow webhook must not hold up the request that fires its rule. The
// engine waits for this plugin, so a request that waits here keeps its place in
// the gateway's in-flight limit, and with cooldown 0s a single org could fill
// that limit for every other org.
func TestSlowWebhookDoesNotHoldUpTheRequest(t *testing.T) {
	held := make(chan struct{})
	release := sync.OnceFunc(func() { close(held) })
	slow := httptest.NewServer(http.HandlerFunc(func(http.ResponseWriter, *http.Request) { <-held }))
	defer slow.Close()
	defer release() // before slow.Close, which waits for its requests
	healthy := newBodyRecorder(t)

	store := tenant.NewStore()
	rule := `{"name":"every","metric":"request_count","condition":">=","threshold":1,"cooldown":"0s"}`
	store.Set("slow-org", r7OrgAlerting(t, rule, slow.URL, slow.URL))
	store.Set("other-org", r7OrgAlerting(t, rule, healthy.srv.URL, healthy.srv.URL))
	p := New(nil, false, store, egressGuard(t, slow.Listener.Addr().String(), healthy.hostPort()))

	request := func(orgID string) {
		rc := newTestRC()
		rc.Metadata[tenant.MetadataKeyOrgID] = orgID
		p.ProcessResponse(context.Background(), rc)
	}
	done := make(chan struct{})
	go func() {
		defer close(done)
		for range 100 {
			request("slow-org")
		}
		request("other-org")
	}()
	select {
	case <-done:
	case <-time.After(5 * time.Second):
		t.Fatal("the requests wait for the slow webhook")
	}
	if p.Dropped() == 0 {
		t.Error("200 alerts to a webhook that does not answer: none was dropped")
	}

	for deadline := time.Now().Add(5 * time.Second); len(healthy.Bodies()) < 2; time.Sleep(time.Millisecond) {
		if time.Now().After(deadline) {
			t.Fatalf("the other org got %d alerts while the slow webhook hangs, want 2", len(healthy.Bodies()))
		}
	}
	release()
	settle(t, p)
}
