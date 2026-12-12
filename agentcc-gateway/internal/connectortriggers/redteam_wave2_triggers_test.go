package connectortriggers

import (
	"bytes"
	"context"
	"fmt"
	"io"
	"net/http"
	"strings"
	"sync"
	"testing"
	"time"
)

func TestWave2_DJ004_CanonicalSignedTriggerHeadersAndNestedReceiptRunID(t *testing.T) {
	key, now := triggerKey(t), time.Unix(1_800_000_000, 0)
	body := []byte(`{"event":"fixture.created","connectorId":"c1","occurredAt":"2026-12-06T00:00:00Z","data":{"id":"e1"}}`)

	var captured http.Header
	sender := &Sender{
		client: &http.Client{
			Transport: triggerTransport(func(r *http.Request) (*http.Response, error) {
				captured = r.Header.Clone()
				return &http.Response{
					StatusCode: 201,
					Header:     make(http.Header),
					Body:       io.NopCloser(strings.NewReader(`{"receipt":{"id":"rcpt-1","runId":"run-ee-nested-99"}}`)),
				}, nil
			}),
		},
	}

	res := sender.Send(context.Background(), "https://203.0.113.10/workspace/triggers/sub-1/events", "sub-1", "deliv-1", body, key, now)
	if !res.Delivered {
		t.Fatalf("expected delivered=true, got %+v", res)
	}
	if res.RunID != "run-ee-nested-99" {
		t.Fatalf("DJ-004 nested receipt.runId dropped: got %q, want %q", res.RunID, "run-ee-nested-99")
	}

	// Verify both canonical omega-ee headers and X-Omega-Trigger-* compatibility headers match.
	if captured.Get("X-Omega-Timestamp") != captured.Get("X-Omega-Trigger-Timestamp") || captured.Get("X-Omega-Timestamp") == "" {
		t.Fatalf("missing/mismatched X-Omega-Timestamp: %q vs %q", captured.Get("X-Omega-Timestamp"), captured.Get("X-Omega-Trigger-Timestamp"))
	}
	if captured.Get("X-Omega-Event-Id") != "deliv-1" || captured.Get("X-Omega-Trigger-Delivery") != "deliv-1" {
		t.Fatalf("missing/mismatched X-Omega-Event-Id: %q", captured.Get("X-Omega-Event-Id"))
	}
	if captured.Get("X-Omega-Signature") != captured.Get("X-Omega-Trigger-Signature") || captured.Get("X-Omega-Signature") == "" {
		t.Fatalf("missing/mismatched X-Omega-Signature: %q vs %q", captured.Get("X-Omega-Signature"), captured.Get("X-Omega-Trigger-Signature"))
	}
}

func TestWave2_DJ005_ReplayPruningAndDeleteCleansJobsEndpointsNoZombieReceipts(t *testing.T) {
	s, _, _, _, scope := subscriptionFixture()
	now := time.Date(2026, 12, 6, 10, 0, 0, 0, time.UTC)
	s.Now = func() time.Time { return now }
	s.ReplayTTL = 1 * time.Hour

	ctx, ep := context.Background(), fixtureEndpoint(scope)
	sub := createSubscription(t, s, scope, "")

	// Fill 10,000 timestamped replay keys at t=0.
	if err := s.Update(ctx, scope.Org, func(state *State) error {
		state.ReplayAt = map[string]time.Time{}
		for i := 0; i < 10000; i++ {
			k := fmt.Sprintf("old-%d", i)
			state.Replays[k] = "deadbeef"
			state.ReplayAt[k] = now
		}
		return nil
	}); err != nil {
		t.Fatalf("seed replays: %v", err)
	}

	// Advance clock past ReplayTTL: org must NOT be bricked with 503 trigger_queue_full!
	now = now.Add(2 * time.Hour)
	ev := fixtureVerified("evt-after-expiry", `{"team":"alpha"}`)
	ev.DigestReplay = true
	ids, dup, err := s.Accept(ctx, ep, ev)
	if err != nil || dup || len(ids) != 1 {
		t.Fatalf("DJ-005 permanent replay lockout: ids=%v dup=%v err=%v", ids, dup, err)
	}

	// Delete subscription: queued jobs and unreferenced endpoints must be purged cleanly.
	if err := s.Delete(ctx, scope, sub.ID); err != nil {
		t.Fatalf("delete sub: %v", err)
	}
	state, err := s.Snapshot(ctx, scope.Org)
	if err != nil {
		t.Fatal(err)
	}
	if len(state.Jobs) != 0 || len(state.Endpoints) != 0 || len(state.Receipts[sub.ID]) != 0 {
		t.Fatalf("DJ-005 delete left orphaned state: jobs=%d endpoints=%d receipts=%d", len(state.Jobs), len(state.Endpoints), len(state.Receipts[sub.ID]))
	}
}

type syncTriggerStore struct {
	mu   sync.Mutex
	rows map[string][]byte
}

func (s *syncTriggerStore) Load(_ context.Context, org string) ([]byte, error) {
	s.mu.Lock()
	defer s.mu.Unlock()
	raw, ok := s.rows[org]
	if !ok {
		return nil, nil
	}
	return bytes.Clone(raw), nil
}

func (s *syncTriggerStore) CompareSwap(_ context.Context, org string, expected, next []byte) (bool, error) {
	s.mu.Lock()
	defer s.mu.Unlock()
	cur, ok := s.rows[org]
	if expected == nil {
		if ok {
			return false, nil
		}
	} else if !ok || !bytes.Equal(cur, expected) {
		return false, nil
	}
	s.rows[org] = bytes.Clone(next)
	return true, nil
}

func TestWave2_DJ105_WorkerRunNoCrossTenantHeadOfLineBlocking(t *testing.T) {
	store := &syncTriggerStore{rows: map[string][]byte{}}
	now := time.Date(2026, 12, 6, 10, 0, 0, 0, time.UTC)
	baseResolver := &subscriptionResolver{active: true}
	codec := &subscriptionCodec{}

	scopeSlow := Scope{Org: "org-slow", Agent: "agent-slow", Actor: "actor-1"}
	scopeFast := Scope{Org: "org-fast", Agent: "agent-fast", Actor: "actor-1"}

	resolver := &multiOrgResolver{
		base: baseResolver,
		dests: map[string]string{
			"org-slow": "https://203.0.113.10/slow",
			"org-fast": "https://203.0.113.10/fast",
		},
	}

	svc := &Service{Store: store, Resolver: resolver, Codec: codec, Now: func() time.Time { return now }}
	createSubscription(t, svc, scopeSlow, "")
	createSubscription(t, svc, scopeFast, "")

	if _, _, err := svc.Accept(context.Background(), fixtureEndpoint(scopeSlow), fixtureVerified("e-slow", `{}`)); err != nil {
		t.Fatal(err)
	}
	if _, _, err := svc.Accept(context.Background(), fixtureEndpoint(scopeFast), fixtureVerified("e-fast", `{}`)); err != nil {
		t.Fatal(err)
	}

	fastDone := make(chan time.Duration, 1)
	start := time.Now()
	sender := &funcSender{
		fn: func(ctx context.Context, dest string) AttemptResult {
			if strings.HasSuffix(dest, "/slow") {
				select {
				case <-time.After(600 * time.Millisecond):
				case <-ctx.Done():
				}
				return AttemptResult{Delivered: true, RunID: "run-slow"}
			}
			select {
			case fastDone <- time.Since(start):
			default:
			}
			return AttemptResult{Delivered: true, RunID: "run-fast"}
		},
	}

	w := &Worker{Service: svc, Keys: &workerKeys{}, Sender: sender, MaxConcurrency: 4}
	runCtx, cancel := context.WithCancel(context.Background())
	var wg sync.WaitGroup
	wg.Add(1)
	go func() {
		defer wg.Done()
		w.Run(runCtx, func(context.Context) ([]string, error) {
			return []string{"org-slow", "org-fast"}, nil
		})
	}()

	select {
	case elapsed := <-fastDone:
		cancel()
		wg.Wait()
		if elapsed > 250*time.Millisecond {
			t.Fatalf("DJ-105 cross-tenant HOL blocking: org-fast took %v (blocked behind 600ms org-slow)", elapsed)
		}
	case <-time.After(2 * time.Second):
		cancel()
		wg.Wait()
		t.Fatal("org-fast never delivered")
	}
}

type multiOrgResolver struct {
	base  *subscriptionResolver
	dests map[string]string
}

func (m *multiOrgResolver) Resolve(ctx context.Context, scope Scope, connector, event, id string) (Binding, error) {
	b, err := m.base.Resolve(ctx, scope, connector, event, id)
	if err != nil {
		return b, err
	}
	if d, ok := m.dests[scope.Org]; ok {
		b.Destination = d
	}
	return b, nil
}

type funcSender struct {
	fn func(ctx context.Context, dest string) AttemptResult
}

func (f *funcSender) Send(ctx context.Context, dest, _, _ string, _, _ []byte, _ time.Time) AttemptResult {
	return f.fn(ctx, dest)
}
