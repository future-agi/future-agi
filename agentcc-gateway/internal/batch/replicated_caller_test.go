package batch

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"net/http"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/auth"
	"github.com/futureagi/agentcc-gateway/internal/models"
)

// The org of the API key the tests submit batches with.
const callerTestKeyOrg = "org-key-caller"

// itemIdentity is what one batch item's handler saw on its context.
type itemIdentity struct {
	callerKeyID, callerOrgID string
	traceID                  string
	grant                    string
	delegated                bool
	apiKeyID, apiOrgID       string
	apiKey                   bool
}

// identityRecorder is a BatchHandler that records the identity each item ran
// with and answers it.
type identityRecorder struct {
	mu   sync.Mutex
	seen []itemIdentity
}

func (r *identityRecorder) handle(ctx context.Context, req *models.ChatCompletionRequest) (*models.ChatCompletionResponse, map[string]string, error) {
	var s itemIdentity
	if c, ok := callerFrom(ctx); ok {
		s.callerKeyID, s.callerOrgID = c.KeyID, c.OrgID
	}
	s.traceID = models.GetTraceID(ctx)
	s.grant, _, s.delegated = auth.DelegatedGrant(ctx)
	s.apiKeyID, s.apiOrgID, s.apiKey = auth.BatchKeyPrincipal(ctx)
	r.mu.Lock()
	r.seen = append(r.seen, s)
	r.mu.Unlock()
	return successHandler(ctx, req)
}

func (r *identityRecorder) calls() []itemIdentity {
	r.mu.Lock()
	defer r.mu.Unlock()
	return append([]itemIdentity(nil), r.seen...)
}

// callerTestKeys is a key store with batch733's delegation and one API key of
// callerTestKeyOrg.
func callerTestKeys() (*auth.KeyStore, *auth.APIKey) {
	keys := batch733Keys()
	k, _ := keys.Create("batch-caller", "owner", nil, nil, map[string]string{"org_id": callerTestKeyOrg})
	return keys, k
}

// callerCase is one kind of batch submitter.
type callerCase struct {
	name  string
	owner string
	make  func(t *testing.T, p *Processor, k *auth.APIKey) Caller
	check func(t *testing.T, s itemIdentity, c Caller)
}

func callerCases() []callerCase {
	return []callerCase{
		{name: "delegated", owner: batch733Org, make: delegatedTestCaller, check: checkDelegatedItem},
		{name: "api_key", owner: callerTestKeyOrg, make: apiKeyTestCaller, check: checkAPIKeyItem},
	}
}

func delegatedTestCaller(t *testing.T, p *Processor, _ *auth.APIKey) Caller {
	return batch733Caller(t, p)
}

func apiKeyTestCaller(_ *testing.T, _ *Processor, k *auth.APIKey) Caller {
	return CallerForAPIKey(r7Submit(""), auth.Identity{KeyID: k.ID, OrgID: callerTestKeyOrg})
}

func checkDelegatedItem(t *testing.T, s itemIdentity, c Caller) {
	t.Helper()
	if !s.delegated || s.grant != batch733Grant || s.callerOrgID != batch733Org || s.callerKeyID != c.KeyID {
		t.Errorf("item ran as %+v; want the delegated submitter %s of org %s", s, c.KeyID, batch733Org)
	}
}

func checkAPIKeyItem(t *testing.T, s itemIdentity, c Caller) {
	t.Helper()
	if !s.apiKey || s.apiKeyID != c.KeyID || s.apiOrgID != callerTestKeyOrg || s.callerKeyID != c.KeyID {
		t.Errorf("item ran as %+v; want the key %s of org %s", s, c.KeyID, callerTestKeyOrg)
	}
}

// A batch submitted by a key, on a replicated store, runs every item as that
// key, with the submit's trace id, with or without an idempotency key, and its
// record names the key.
func TestReplicatedBatchItemsRunAsTheirSubmitter(t *testing.T) {
	forEachStore(t, func(t *testing.T, store ReplicatedStore) {
		for _, tc := range callerCases() {
			for _, idem := range []string{"", "idem-" + tc.name} {
				t.Run(fmt.Sprintf("%s/key=%q", tc.name, idem), func(t *testing.T) {
					keys, k := callerTestKeys()
					rec := &identityRecorder{}
					p := fastReplica(t, rec.handle, store)
					WithKeyStore(keys, true)(p)
					c := tc.make(t, p, k)

					b, err := p.SubmitWithKeyAs(context.Background(), c, idem, "trace-caller", r7Requests(2), 1)
					if err != nil {
						t.Fatal(err)
					}
					if b.KeyID != c.KeyID || b.OrgID != tc.owner {
						t.Fatalf("submitted batch key_id %q org_id %q; want %q and %q", b.KeyID, b.OrgID, c.KeyID, tc.owner)
					}
					done := waitDoneFor(t, p, tc.owner, b.ID)
					if done.GetStatus() != "completed" || done.KeyID != c.KeyID {
						t.Fatalf("finished batch status %q key_id %q; want completed and %q", done.GetStatus(), done.KeyID, c.KeyID)
					}
					for i, r := range done.GetResults() {
						if r.Status != "success" {
							t.Errorf("result[%d] = %+v; want success", i, r)
						}
					}
					calls := rec.calls()
					if len(calls) != 2 {
						t.Fatalf("handler ran %d times for 2 items", len(calls))
					}
					for _, s := range calls {
						tc.check(t, s, c)
						if s.traceID != "trace-caller" {
							t.Errorf("item trace id %q; want the submit's", s.traceID)
						}
					}
				})
			}
		}
	})
}

// The replica that accepted a key's batch holds its caller; a replica that
// takes the batch over does not, so it runs none of its items and answers the
// unstarted ones instead of sending them with no identity.
func TestReplicatedKeyBatchTakenOverIsNotRunWithoutItsCaller(t *testing.T) {
	forEachStore(t, func(t *testing.T, store ReplicatedStore) {
		for _, tc := range callerCases() {
			t.Run(tc.name, func(t *testing.T) {
				ctx := context.Background()
				keys, k := callerTestKeys()
				entered := make(chan struct{}, 1)
				release := make(chan struct{})
				releaseOnce := sync.OnceFunc(func() { close(release) })
				t.Cleanup(releaseOnce)
				var first atomic.Bool
				stalling := func(c context.Context, req *models.ChatCompletionRequest) (*models.ChatCompletionResponse, map[string]string, error) {
					if first.CompareAndSwap(false, true) {
						entered <- struct{}{}
						<-release
					}
					return successHandler(c, req)
				}
				a := newSharedProcessor(stalling, store, time.Hour, time.Hour, time.Hour)
				t.Cleanup(a.Stop)
				WithKeyStore(keys, true)(a)
				other := &identityRecorder{}
				b := newSharedProcessor(other.handle, store, time.Hour, time.Hour, time.Hour)
				t.Cleanup(b.Stop)
				WithKeyStore(keys, true)(b)

				created, err := a.SubmitWithKeyAs(ctx, tc.make(t, a, k), "", "", r7Requests(2), 1)
				if err != nil {
					t.Fatal(err)
				}
				select {
				case <-entered:
				case <-time.After(10 * time.Second):
					t.Fatal("replica A never sent an item")
				}

				expireLease(t, store, created.ID)
				// Within its grace, B leaves the batch to A, which accepted it.
				b.reapOnce(ctx)
				if pending, err := b.Lookup(ctx, tc.owner, created.ID); err != nil || pending.GetCompletedAt() != nil {
					t.Fatalf("replica B took the batch within its grace: %+v, %v", pending, err)
				}
				// Past the grace, A is taken to be gone.
				b.unheldGrace = 0
				b.reapOnce(ctx)
				done := waitDoneFor(t, b, tc.owner, created.ID)
				releaseOnce()
				drainAll(t, a, b)

				if n := len(other.calls()); n != 0 {
					t.Fatalf("replica B ran %d items of a batch whose caller it does not hold", n)
				}
				// Either item may be the one A started: that one reads interrupted,
				// the other is answered as not run.
				interrupted, notRun := 0, 0
				for i, r := range done.GetResults() {
					switch {
					case r.Status == "error" && r.Error == interruptedMessage:
						interrupted++
					case r.Status == "error" && r.Error == callerUnavailableMessage:
						notRun++
					default:
						t.Errorf("result[%d] = %+v; want interrupted or not run", i, r)
					}
				}
				if interrupted != 1 || notRun != 1 {
					t.Errorf("%d interrupted and %d not run; want 1 and 1", interrupted, notRun)
				}
			})
		}
	})
}

// A batch whose record names no caller kind (stored by an earlier gateway) is
// never run: its items are answered as not run.
func TestReplicatedBatchWithNoRecordedCallerIsNotRun(t *testing.T) {
	forEachStore(t, func(t *testing.T, store ReplicatedStore) {
		ctx := context.Background()
		rec := &identityRecorder{}
		p := newSharedProcessor(rec.handle, store, time.Hour, time.Hour, time.Hour)
		t.Cleanup(p.Stop)
		p.unheldGrace = 0
		id := "batch-no-caller-kind"
		if err := store.Create(ctx, Meta{ID: id, Owner: testOwner, Status: "processing", Total: 2, MaxConc: 1, CreatedAt: time.Now()}, namedRequests(2), time.Hour); err != nil {
			t.Fatal(err)
		}
		if err := store.Register(ctx, id, time.Hour); err != nil {
			t.Fatal(err)
		}
		if err := store.Confirm(ctx, id); err != nil {
			t.Fatal(err)
		}

		p.reapOnce(ctx)
		done := waitDone(t, p, id)
		if n := len(rec.calls()); n != 0 {
			t.Fatalf("ran %d items of a batch with no recorded caller", n)
		}
		for i, r := range done.GetResults() {
			if r.Status != "error" || r.Error != callerUnavailableMessage {
				t.Errorf("result[%d] = %+v; want it answered as not run", i, r)
			}
		}
	})
}

// A held caller runs only the batch record it was stored for: a later record
// under the same id (another CreatedAt) does not run as it. An internal batch
// runs with no caller; a record with no kind does not run.
func TestHeldCallerRunsOnlyItsOwnBatchRecord(t *testing.T) {
	p := newSharedProcessor(successHandler, newRepMemStore(), time.Hour, time.Hour, time.Hour)
	t.Cleanup(p.Stop)
	created := time.Now()
	p.callers.Store("batch-held", runAs{createdNs: created.UnixNano()})

	cases := []struct {
		name string
		m    Meta
		runs bool
	}{
		{"same record", Meta{ID: "batch-held", CallerKind: callerKindAPIKey, CreatedAt: created}, true},
		{"later record", Meta{ID: "batch-held", CallerKind: callerKindAPIKey, CreatedAt: created.Add(time.Second)}, false},
		{"not held", Meta{ID: "batch-other", CallerKind: callerKindDelegated, CreatedAt: created}, false},
		{"internal", Meta{ID: "batch-internal", CallerKind: callerKindInternal}, true},
		{"no kind", Meta{ID: "batch-no-kind"}, false},
	}
	for _, tc := range cases {
		if _, runs := p.runAsFor(&tc.m); runs != tc.runs {
			t.Errorf("%s: runs %v, want %v", tc.name, runs, tc.runs)
		}
	}
}

// A key revoked (or a delegation withdrawn) while its batch runs starts no
// further item: the batch is cancelled, and the item that found the refusal
// says why.
func TestReplicatedBatchStopsWhenItsSubmitterIsRefused(t *testing.T) {
	forEachStore(t, func(t *testing.T, store ReplicatedStore) {
		for _, tc := range callerCases() {
			t.Run(tc.name, func(t *testing.T) {
				keys, k := callerTestKeys()
				entered := make(chan struct{}, 1)
				release := make(chan struct{})
				releaseOnce := sync.OnceFunc(func() { close(release) })
				t.Cleanup(releaseOnce)
				var calls atomic.Int32
				var first atomic.Bool
				stalling := func(c context.Context, req *models.ChatCompletionRequest) (*models.ChatCompletionResponse, map[string]string, error) {
					calls.Add(1)
					if first.CompareAndSwap(false, true) {
						entered <- struct{}{}
						<-release
					}
					return successHandler(c, req)
				}
				p := fastReplica(t, stalling, store)
				WithKeyStore(keys, true)(p)

				b, err := p.SubmitWithKeyAs(context.Background(), tc.make(t, p, k), "", "", r7Requests(3), 1)
				if err != nil {
					t.Fatal(err)
				}
				select {
				case <-entered:
				case <-time.After(10 * time.Second):
					t.Fatal("the first item never ran")
				}
				if tc.name == "api_key" {
					keys.Revoke(k.ID)
				} else {
					keys.SyncDelegations(&auth.DelegationSnapshot{Complete: true}, time.Now())
				}
				releaseOnce()

				done := waitDoneFor(t, p, tc.owner, b.ID)
				if n := calls.Load(); n != 1 {
					t.Fatalf("handler ran %d items; want only the one started before the refusal", n)
				}
				if done.GetStatus() != "cancelled" {
					t.Fatalf("status %q; want cancelled", done.GetStatus())
				}
				// The item started before the refusal succeeds; the other two are
				// cancelled, and the one that found the refusal says why.
				succeeded, cancelled, refused := 0, 0, 0
				for i, r := range done.GetResults() {
					switch r.Status {
					case "success":
						succeeded++
					case "cancelled":
						cancelled++
						if strings.HasPrefix(r.Error, callerRefusedMessage) {
							refused++
						}
					default:
						t.Errorf("result[%d] = %+v; want success or cancelled", i, r)
					}
				}
				if succeeded != 1 || cancelled != 2 || refused != 1 {
					t.Errorf("%d succeeded, %d cancelled, %d refused; want 1, 2 and 1", succeeded, cancelled, refused)
				}
			})
		}
	})
}

// SubmitFor (POST /v1/batches) on a replicated processor submits the batch to
// the store and runs it as the caller. A batch with no caller has no owner and
// is refused there.
func TestSubmitForOnAReplicatedProcessorRunsAsTheCaller(t *testing.T) {
	keys, k := callerTestKeys()
	rec := &identityRecorder{}
	p := NewSharedProcessor(rec.handle, newRepMemStore(), WithKeyStore(keys, true))
	t.Cleanup(p.Stop)
	c := CallerForAPIKey(r7Submit(""), auth.Identity{KeyID: k.ID, OrgID: callerTestKeyOrg})

	b, err := p.SubmitFor(r7Requests(2), 1, "trace-v1", c)
	if err != nil {
		t.Fatal(err)
	}
	if b.KeyID != k.ID || b.OrgID != callerTestKeyOrg {
		t.Fatalf("batch key_id %q org_id %q; want %q and %q", b.KeyID, b.OrgID, k.ID, callerTestKeyOrg)
	}
	waitDoneFor(t, p, callerTestKeyOrg, b.ID)
	calls := rec.calls()
	if len(calls) != 2 {
		t.Fatalf("handler ran %d times for 2 items", len(calls))
	}
	for _, s := range calls {
		if !s.apiKey || s.apiKeyID != k.ID || s.traceID != "trace-v1" {
			t.Errorf("item ran as %+v; want key %s with the submit's trace id", s, k.ID)
		}
	}
	if got := p.SubmitAs(r7Requests(1), 1, "", Caller{}); got != nil {
		t.Fatalf("a batch with no caller and no owner was accepted: %+v", got)
	}
}

// A keyed batch on a single node (no replicated store) runs as its caller, and
// the same key returns the same batch without running it again.
func TestKeyedLocalBatchRunsAsTheCaller(t *testing.T) {
	rec := &identityRecorder{}
	p := NewProcessor(rec.handle, WithKeyStore(batch733Keys(), true))
	t.Cleanup(p.Stop)
	c := batch733Caller(t, p)

	b, err := p.SubmitWithKeyAs(context.Background(), c, "idem-local", "trace-local", r7Requests(2), 1)
	if err != nil {
		t.Fatal(err)
	}
	if b.KeyID != c.KeyID || b.OrgID != batch733Org {
		t.Fatalf("batch key_id %q org_id %q; want %q and %q", b.KeyID, b.OrgID, c.KeyID, batch733Org)
	}
	waitBatch733(t, b)
	again, err := p.SubmitWithKeyAs(context.Background(), c, "idem-local", "trace-local", r7Requests(2), 1)
	if err != nil || again.ID != b.ID {
		t.Fatalf("resubmit with the same key: %v, %v; want batch %s", again, err, b.ID)
	}
	calls := rec.calls()
	if len(calls) != 2 {
		t.Fatalf("handler ran %d times for 2 items", len(calls))
	}
	for _, s := range calls {
		if !s.delegated || s.grant != batch733Grant || s.callerKeyID != c.KeyID || s.traceID != "trace-local" {
			t.Errorf("item ran as %+v; want the delegated submitter %s", s, c.KeyID)
		}
	}
}

// The stored batch names its submitter by key id and kind only: no grant,
// user or other credential reaches the store or a read of the batch.
func TestReplicatedBatchRecordHoldsNoCredential(t *testing.T) {
	keys, _ := callerTestKeys()
	store := newRepMemStore()
	p := fastReplica(t, successHandler, store)
	WithKeyStore(keys, true)(p)
	c := batch733Caller(t, p)

	b, err := p.SubmitWithKeyAs(context.Background(), c, "", "", r7Requests(1), 1)
	if err != nil {
		t.Fatal(err)
	}
	done := waitDoneFor(t, p, batch733Org, b.ID)

	store.mu.Lock()
	stored := store.batches[b.ID].meta
	store.mu.Unlock()
	if stored.KeyID != c.KeyID || stored.CallerKind != callerKindDelegated {
		t.Fatalf("stored key_id %q caller %q; want %q and %q", stored.KeyID, stored.CallerKind, c.KeyID, callerKindDelegated)
	}
	read, err := json.Marshal(done)
	if err != nil {
		t.Fatal(err)
	}
	for _, text := range []string{fmt.Sprintf("%+v", stored), string(read)} {
		for _, secret := range []string{batch733Grant, batch733User} {
			if strings.Contains(text, secret) {
				t.Fatalf("the batch record or read holds %q", secret)
			}
		}
	}
}

// A cancel of a batch that had finished with every item failed answers
// failed, as a read does.
func TestReplicatedCancelOfAFailedBatchAnswersFailed(t *testing.T) {
	forEachStore(t, func(t *testing.T, store ReplicatedStore) {
		keys, k := callerTestKeys()
		p := fastReplica(t, errorHandler, store)
		WithKeyStore(keys, true)(p)
		b, err := p.SubmitWithKeyAs(context.Background(), apiKeyTestCaller(t, p, k), "failed", "", r7Requests(2), 1)
		if err != nil {
			t.Fatal(err)
		}
		if got := waitDoneFor(t, p, callerTestKeyOrg, b.ID).GetStatus(); got != "failed" {
			t.Fatalf("read status %q; want failed", got)
		}
		cancelled, err := p.CancelByID(context.Background(), callerTestKeyOrg, b.ID)
		if err != nil || cancelled.GetStatus() != "failed" {
			t.Fatalf("cancel = %q, %v; want failed", cancelled.GetStatus(), err)
		}
	})
}

// An item that a cancel cut off says so, not that its provider could not be
// reached; an answer the provider gave is kept.
func TestReplicatedCancelNamesTheItemItCutOff(t *testing.T) {
	refused := &models.APIError{Status: 400, Code: "bad", Message: "refused", ProviderStatus: 400}
	overLimit := &models.APIError{Status: 402, Code: "managed_credits_insufficient", Message: "not enough credit"}
	unavailable := &models.APIError{Status: 503, Code: "managed_billing_unavailable", Message: "retry shortly"}
	charged := errors.New("cancelled: the batch was cancelled while this item was running; it has no answer, and its cost is what it was charged")
	for name, c := range map[string]struct {
		err, want error
		cost      string // "" when it is not known
	}{
		"cut off":                     {err: models.ErrUpstreamProvider(0, "request canceled"), want: errors.New("cancelled: the batch was cancelled while this item was running; its outcome and charge are unknown")},
		"answered":                    {err: refused, want: refused},
		"cut off with a known charge": {models.ErrInternal("internal server error"), charged, "0.04"},
		"unreachable, known charge":   {models.ErrUpstreamProvider(0, "request canceled"), charged, "0.04"},
		"refused by the gateway":      {overLimit, overLimit, "0"},
		"no billing state":            {unavailable, unavailable, "0"},
		"answered with a charge":      {refused, refused, "0.04"},
		"a provider's withheld 408":   {models.UpstreamRejection(408), models.UpstreamRejection(408), "0"},
	} {
		t.Run(name, func(t *testing.T) {
			forEachStore(t, func(t *testing.T, store ReplicatedStore) {
				entered := make(chan struct{})
				keys, k := callerTestKeys()
				p := fastReplica(t, func(ctx context.Context, _ *models.ChatCompletionRequest) (*models.ChatCompletionResponse, map[string]string, error) {
					close(entered)
					<-ctx.Done()
					if c.cost != "" {
						return nil, map[string]string{"cost": c.cost, "cost_known": "true"}, c.err
					}
					return nil, nil, c.err
				}, store)
				WithKeyStore(keys, true)(p)
				b, err := p.SubmitWithKeyAs(context.Background(), apiKeyTestCaller(t, p, k), "cut", "", r7Requests(1), 1)
				if err != nil {
					t.Fatal(err)
				}
				waitForBatchSignal(t, entered)
				if _, err := p.CancelByID(context.Background(), callerTestKeyOrg, b.ID); err != nil {
					t.Fatal(err)
				}
				r := waitDoneFor(t, p, callerTestKeyOrg, b.ID).GetResults()[0]
				if r.Status != "error" || r.Error != c.want.Error() || r.CostKnown != (c.cost != "") {
					t.Fatalf("result = %+v; want error %q with cost %q", r, c.want, c.cost)
				}
			})
		})
	}
}

// An item that a cancel ended just before its provider call says so too, with the
// error as the chat endpoint answers it.
func TestReplicatedCancelNamesTheItemItEndedBeforeTheCall(t *testing.T) {
	forEachStore(t, func(t *testing.T, store ReplicatedStore) {
		entered := make(chan struct{})
		keys, k := callerTestKeys()
		chat := http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
			close(entered)
			<-r.Context().Done()
			w.Header().Set("x-agentcc-charge-known", "true")
			w.Header().Set("x-agentcc-charge", "0")
			models.WriteError(w, models.ErrEndedBeforeCall(r.Context()))
		})
		p := fastReplica(t, RunAsChatRequest(func() http.Handler { return chat }), store)
		WithKeyStore(keys, true)(p)
		b, err := p.SubmitWithKeyAs(context.Background(), apiKeyTestCaller(t, p, k), "early", "", r7Requests(1), 1)
		if err != nil {
			t.Fatal(err)
		}
		waitForBatchSignal(t, entered)
		if _, err := p.CancelByID(context.Background(), callerTestKeyOrg, b.ID); err != nil {
			t.Fatal(err)
		}
		r := waitDoneFor(t, p, callerTestKeyOrg, b.ID).GetResults()[0]
		const want = "cancelled: the batch was cancelled while this item was running; it has no answer, and its cost is what it was charged"
		if r.Status != "error" || r.Error != want || !r.CostKnown || r.Cost != 0 {
			t.Fatalf("result = %+v; want error %q at no cost", r, want)
		}
	})
}

// When the replica that accepted a delegated or API-key batch stops, the same
// submitter can resume the batch on another replica so its unstarted items run
// with the submitter's verified identity instead of failing closed.
func TestReplicatedBatchResumedBySameSubmitterAfterTakeover(t *testing.T) {
	forEachStore(t, func(t *testing.T, store ReplicatedStore) {
		for _, tc := range callerCases() {
			t.Run(tc.name, func(t *testing.T) {
				ctx := context.Background()
				keys, k := callerTestKeys()
				entered := make(chan struct{}, 1)
				release := make(chan struct{})
				releaseOnce := sync.OnceFunc(func() { close(release) })
				t.Cleanup(releaseOnce)
				var first atomic.Bool
				stalling := func(c context.Context, req *models.ChatCompletionRequest) (*models.ChatCompletionResponse, map[string]string, error) {
					if first.CompareAndSwap(false, true) {
						entered <- struct{}{}
						<-release
					}
					return successHandler(c, req)
				}
				a := newSharedProcessor(stalling, store, time.Hour, time.Hour, time.Hour)
				t.Cleanup(a.Stop)
				WithKeyStore(keys, true)(a)
				rec := &identityRecorder{}
				b := newSharedProcessor(rec.handle, store, time.Hour, time.Hour, time.Hour)
				t.Cleanup(b.Stop)
				WithKeyStore(keys, true)(b)

				origCaller := tc.make(t, a, k)
				created, err := a.SubmitWithKeyAs(ctx, origCaller, "", "trace-orig", r7Requests(2), 1)
				if err != nil {
					t.Fatal(err)
				}
				select {
				case <-entered:
				case <-time.After(10 * time.Second):
					t.Fatal("replica A never sent an item")
				}

				expireLease(t, store, created.ID)
				resumeCaller := tc.make(t, b, k)
				resumed, err := b.ResumeAs(ctx, resumeCaller, created.ID, "trace-resume")
				if err != nil {
					t.Fatalf("ResumeAs failed: %v", err)
				}
				if resumed.ID != created.ID {
					t.Fatalf("resumed batch id %q; want %q", resumed.ID, created.ID)
				}

				done := waitDoneFor(t, b, tc.owner, created.ID)
				releaseOnce()
				drainAll(t, a, b)

				seen := rec.calls()
				if len(seen) != 1 {
					t.Fatalf("replica B ran %d items; want 1 unstarted item", len(seen))
				}
				tc.check(t, seen[0], resumeCaller)
				if seen[0].traceID != "trace-resume" {
					t.Errorf("resumed item trace_id %q; want %q", seen[0].traceID, "trace-resume")
				}
				interrupted, succeeded := 0, 0
				for i, r := range done.GetResults() {
					switch {
					case r.Status == "error" && r.Error == interruptedMessage:
						interrupted++
					case r.Status == "success":
						succeeded++
					default:
						t.Errorf("result[%d] = %+v; want interrupted or success", i, r)
					}
				}
				if interrupted != 1 || succeeded != 1 {
					t.Errorf("%d interrupted and %d succeeded; want 1 and 1", interrupted, succeeded)
				}
			})
		}
	})
}

// ResumeAs refuses a different key, different org, mismatched caller kind, or
// internal caller with ErrNotFound and never stores the rejected caller.
func TestReplicatedBatchResumeRejectsDifferentSubmitterOrKind(t *testing.T) {
	forEachStore(t, func(t *testing.T, store ReplicatedStore) {
		ctx := context.Background()
		keys, k := callerTestKeys()
		otherKey, _ := keys.Create("other-key", "owner", nil, nil, map[string]string{"org_id": callerTestKeyOrg})
		otherOrgKey, _ := keys.Create("other-org-key", "owner", nil, nil, map[string]string{"org_id": "org-other"})

		entered := make(chan struct{}, 1)
		release := make(chan struct{})
		releaseOnce := sync.OnceFunc(func() { close(release) })
		t.Cleanup(releaseOnce)
		stalling := func(c context.Context, req *models.ChatCompletionRequest) (*models.ChatCompletionResponse, map[string]string, error) {
			select {
			case entered <- struct{}{}:
			default:
			}
			<-release
			return successHandler(c, req)
		}
		a := newSharedProcessor(stalling, store, time.Hour, time.Hour, time.Hour)
		t.Cleanup(a.Stop)
		WithKeyStore(keys, true)(a)
		rec := &identityRecorder{}
		b := newSharedProcessor(rec.handle, store, time.Hour, time.Hour, time.Hour)
		t.Cleanup(b.Stop)
		WithKeyStore(keys, true)(b)

		delegated := batch733Caller(t, a)
		created, err := a.SubmitWithKeyAs(ctx, delegated, "", "", r7Requests(2), 1)
		if err != nil {
			t.Fatal(err)
		}
		select {
		case <-entered:
		case <-time.After(10 * time.Second):
			t.Fatal("replica A never sent an item")
		}
		expireLease(t, store, created.ID)

		wrongCallers := []struct {
			name   string
			caller Caller
		}{
			{"empty caller", Caller{}},
			{"different key same org", CallerForAPIKey(r7Submit(""), auth.Identity{KeyID: otherKey.ID, OrgID: callerTestKeyOrg})},
			{"different org", CallerForAPIKey(r7Submit(""), auth.Identity{KeyID: otherOrgKey.ID, OrgID: "org-other"})},
			{"same key id wrong kind", CallerForAPIKey(r7Submit(""), auth.Identity{KeyID: delegated.KeyID, OrgID: delegated.OrgID})},
			{"api key caller on delegated batch", CallerForAPIKey(r7Submit(""), auth.Identity{KeyID: k.ID, OrgID: callerTestKeyOrg})},
		}
		for _, wc := range wrongCallers {
			if _, err := b.ResumeAs(ctx, wc.caller, created.ID, ""); !errors.Is(err, ErrNotFound) {
				t.Errorf("%s: ResumeAs err = %v; want ErrNotFound", wc.name, err)
			}
		}
		if _, held := b.callers.Load(created.ID); held {
			t.Fatal("rejected ResumeAs stored a caller on replica B")
		}
		if n := len(rec.calls()); n != 0 {
			t.Fatalf("replica B ran %d items after rejected ResumeAs", n)
		}
		releaseOnce()
		drainAll(t, a, b)
	})
}

// ResumeAs refuses a submitter whose key was revoked or delegation withdrawn,
// stores no caller, and runs no items.
func TestReplicatedBatchResumeRejectsRevokedSubmitter(t *testing.T) {
	forEachStore(t, func(t *testing.T, store ReplicatedStore) {
		for _, tc := range callerCases() {
			t.Run(tc.name, func(t *testing.T) {
				ctx := context.Background()
				keys, k := callerTestKeys()
				entered := make(chan struct{}, 1)
				release := make(chan struct{})
				releaseOnce := sync.OnceFunc(func() { close(release) })
				t.Cleanup(releaseOnce)
				stalling := func(c context.Context, req *models.ChatCompletionRequest) (*models.ChatCompletionResponse, map[string]string, error) {
					select {
					case entered <- struct{}{}:
					default:
					}
					<-release
					return successHandler(c, req)
				}
				a := newSharedProcessor(stalling, store, time.Hour, time.Hour, time.Hour)
				t.Cleanup(a.Stop)
				WithKeyStore(keys, true)(a)
				rec := &identityRecorder{}
				b := newSharedProcessor(rec.handle, store, time.Hour, time.Hour, time.Hour)
				t.Cleanup(b.Stop)
				WithKeyStore(keys, true)(b)

				origCaller := tc.make(t, a, k)
				created, err := a.SubmitWithKeyAs(ctx, origCaller, "", "", r7Requests(2), 1)
				if err != nil {
					t.Fatal(err)
				}
				select {
				case <-entered:
				case <-time.After(10 * time.Second):
					t.Fatal("replica A never sent an item")
				}
				expireLease(t, store, created.ID)

				if tc.name == "api_key" {
					keys.Revoke(k.ID)
				} else {
					keys.SyncDelegations(&auth.DelegationSnapshot{Complete: true}, time.Now())
				}

				if _, err := b.ResumeAs(ctx, origCaller, created.ID, ""); !errors.Is(err, ErrCallerRefused) {
					t.Fatalf("ResumeAs with revoked submitter err = %v; want ErrCallerRefused", err)
				}
				if _, held := b.callers.Load(created.ID); held {
					t.Fatal("refused ResumeAs stored a caller on replica B")
				}
				if n := len(rec.calls()); n != 0 {
					t.Fatalf("replica B ran %d items for a revoked submitter", n)
				}
				releaseOnce()
				drainAll(t, a, b)
			})
		}
	})
}

// ResumeAs on an already completed batch returns the completed snapshot without
// storing a caller or re-running any items.
func TestReplicatedBatchResumeOnCompletedBatchIsNoOp(t *testing.T) {
	forEachStore(t, func(t *testing.T, store ReplicatedStore) {
		ctx := context.Background()
		keys, k := callerTestKeys()
		a := newSharedProcessor(successHandler, store, time.Hour, time.Hour, time.Hour)
		t.Cleanup(a.Stop)
		WithKeyStore(keys, true)(a)
		rec := &identityRecorder{}
		b := newSharedProcessor(rec.handle, store, time.Hour, time.Hour, time.Hour)
		t.Cleanup(b.Stop)
		WithKeyStore(keys, true)(b)

		c := apiKeyTestCaller(t, a, k)
		created, err := a.SubmitWithKeyAs(ctx, c, "", "", r7Requests(1), 1)
		if err != nil {
			t.Fatal(err)
		}
		waitDoneFor(t, a, callerTestKeyOrg, created.ID)

		got, err := b.ResumeAs(ctx, c, created.ID, "trace-noop")
		if err != nil {
			t.Fatalf("ResumeAs on completed batch failed: %v", err)
		}
		if got.GetCompletedAt() == nil {
			t.Fatal("expected completed batch snapshot")
		}
		if _, held := b.callers.Load(created.ID); held {
			t.Fatal("ResumeAs stored a caller for an already completed batch")
		}
		if n := len(rec.calls()); n != 0 {
			t.Fatalf("replica B ran %d items on a completed batch", n)
		}
	})
}

// A matching delegated idempotency retry attaches its caller on the replica
// that receives the retry and runs only the item that was not started before
// the original lease ended.
func TestReplicatedDelegatedKeyRetryResumesUnstartedItems(t *testing.T) {
	forEachStore(t, func(t *testing.T, store ReplicatedStore) {
		ctx := context.Background()
		keys, _ := callerTestKeys()
		entered := make(chan struct{}, 1)
		release := make(chan struct{})
		var releaseOnce sync.Once
		t.Cleanup(func() { releaseOnce.Do(func() { close(release) }) })
		var first atomic.Bool
		stalling := func(c context.Context, req *models.ChatCompletionRequest) (*models.ChatCompletionResponse, map[string]string, error) {
			if first.CompareAndSwap(false, true) {
				entered <- struct{}{}
				<-release
			}
			return successHandler(c, req)
		}
		a := newSharedProcessor(stalling, store, time.Hour, time.Hour, time.Hour)
		t.Cleanup(a.Stop)
		WithKeyStore(keys, true)(a)
		rec := &identityRecorder{}
		b := newSharedProcessor(rec.handle, store, time.Hour, time.Hour, time.Hour)
		t.Cleanup(b.Stop)
		WithKeyStore(keys, true)(b)

		orig := batch733Caller(t, a)
		created, err := a.SubmitWithKeyAs(ctx, orig, "delegated-retry", "trace-original", r7Requests(2), 1)
		if err != nil {
			t.Fatal(err)
		}
		select {
		case <-entered:
		case <-time.After(10 * time.Second):
			t.Fatal("the original replica did not start an item")
		}
		expireLease(t, store, created.ID)

		resume := batch733Caller(t, b)
		got, err := b.SubmitWithKeyAs(ctx, resume, "delegated-retry", "trace-retry", r7Requests(2), 1)
		if err != nil || got.ID != created.ID {
			t.Fatalf("matching retry = %+v, %v; want %s", got, err, created.ID)
		}
		done := waitDoneFor(t, b, batch733Org, created.ID)
		releaseOnce.Do(func() { close(release) })
		drainAll(t, a, b)
		calls := rec.calls()
		if len(calls) != 1 {
			t.Fatalf("the retry replica ran %d items, want 1", len(calls))
		}
		checkDelegatedItem(t, calls[0], resume)
		if calls[0].traceID != "trace-retry" {
			t.Fatalf("resumed item trace id %q, want trace-retry", calls[0].traceID)
		}
		interrupted, succeeded := 0, 0
		for _, result := range done.GetResults() {
			switch {
			case result.Status == "error" && result.Error == interruptedMessage:
				interrupted++
			case result.Status == "success":
				succeeded++
			}
		}
		if interrupted != 1 || succeeded != 1 {
			t.Fatalf("%d interrupted and %d succeeded, want 1 and 1", interrupted, succeeded)
		}
	})
}
