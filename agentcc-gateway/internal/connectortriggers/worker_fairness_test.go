package connectortriggers

import (
	"context"
	"fmt"
	"strings"
	"sync"
	"testing"
	"time"
)

// With more busy orgs than slots, every org makes progress. One slot, two
// orgs with queued work, and a delivery that takes about a poll and a half:
// an org passed over because the slot was taken is the first offered the
// slot once it is free, so the orgs alternate and neither one starves.
func TestWorkerRunServesEveryOrgWhenBusyOrgsOutnumberSlots(t *testing.T) {
	store := &syncTriggerStore{rows: map[string][]byte{}}
	now := time.Date(2026, 12, 6, 10, 0, 0, 0, time.UTC)
	orgs := []string{"org-first", "org-second"}
	resolver := &multiOrgResolver{base: &subscriptionResolver{active: true}, dests: map[string]string{}}
	for _, org := range orgs {
		resolver.dests[org] = "https://203.0.113.10/" + org
	}
	svc := &Service{Store: store, Resolver: resolver, Codec: &subscriptionCodec{}, Now: func() time.Time { return now }}
	const queued = 8
	for _, org := range orgs {
		scope := Scope{Org: org, Agent: "agent-" + org, Actor: "actor-1"}
		createSubscription(t, svc, scope, "")
		for i := 0; i < queued; i++ {
			if _, _, err := svc.Accept(context.Background(), fixtureEndpoint(scope), fixtureVerified(fmt.Sprintf("%s-e%d", org, i), `{"team":"alpha"}`)); err != nil {
				t.Fatal(err)
			}
		}
	}

	var mu sync.Mutex
	delivered := map[string]int{}
	sender := &funcSender{fn: func(ctx context.Context, dest string) AttemptResult {
		// Busy for about one and a half 250 ms polls.
		select {
		case <-time.After(375 * time.Millisecond):
		case <-ctx.Done():
			return AttemptResult{Retry: true, Code: "cancelled"}
		}
		mu.Lock()
		delivered[dest[strings.LastIndex(dest, "/")+1:]]++
		mu.Unlock()
		return AttemptResult{Delivered: true, RunID: "run"}
	}}

	w := &Worker{Service: svc, Keys: &workerKeys{}, Sender: sender, MaxConcurrency: 1}
	ctx, cancel := context.WithTimeout(context.Background(), 2600*time.Millisecond)
	defer cancel()
	w.Run(ctx, func(context.Context) ([]string, error) { return orgs, nil })

	mu.Lock()
	defer mu.Unlock()
	total := delivered[orgs[0]] + delivered[orgs[1]]
	if total < 3 {
		t.Fatalf("too few deliveries to judge fairness: %v", delivered)
	}
	for _, org := range orgs {
		if delivered[org] == 0 {
			t.Fatalf("org %q starved with 1 slot and %d busy orgs: deliveries %v", org, len(orgs), delivered)
		}
	}
	if d := delivered[orgs[0]] - delivered[orgs[1]]; d > 1 || d < -1 {
		t.Fatalf("one slot shared unevenly between 2 busy orgs: deliveries %v", delivered)
	}
}
