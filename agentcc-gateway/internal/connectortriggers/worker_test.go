package connectortriggers

import (
	"context"
	"errors"
	"io"
	"net/http"
	"strings"
	"sync"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/connectorcatalog/manifest"
)

type workerKeys struct {
	fail   bool
	before func()
}

func (k *workerKeys) SigningKey(context.Context, Binding) ([]byte, error) {
	if k.before != nil {
		k.before()
	}
	if k.fail {
		return nil, errors.New("private diagnostics must not reach receipts")
	}
	return []byte(strings.Repeat("s", 32)), nil
}
func workerFixture(t *testing.T, response int) (*Worker, *Service, *subscriptionResolver, Scope, Subscription, *time.Time, *[]string) {
	t.Helper()
	s, _, resolver, _, scope := subscriptionFixture()
	now := s.now()
	s.Now = func() time.Time { return now }
	sub := createSubscription(t, s, scope, "")
	ids := []string{}
	sender := &Sender{client: &http.Client{Transport: triggerTransport(func(r *http.Request) (*http.Response, error) {
		ids = append(ids, r.Header.Get("X-Omega-Trigger-Delivery"))
		return &http.Response{StatusCode: response, Body: io.NopCloser(strings.NewReader(`{"runId":"run-fixture"}`)), Header: http.Header{}}, nil
	})}}
	w := &Worker{Service: s, Sender: sender, Keys: &workerKeys{}}
	return w, s, resolver, scope, sub, &now, &ids
}
func enqueueWorker(t *testing.T, s *Service, scope Scope) string {
	t.Helper()
	ids, _, err := s.Accept(context.Background(), fixtureEndpoint(scope), fixtureVerified("evt-worker", `{}`))
	if err != nil || len(ids) != 1 {
		t.Fatalf("enqueue %v %v", ids, err)
	}
	return ids[0]
}
func workerStep(t *testing.T, w *Worker, org string, want bool) {
	t.Helper()
	got, err := w.Step(context.Background(), org)
	if err != nil || got != want {
		t.Fatalf("Step=%v %v want %v", got, err, want)
	}
}
func TestTriggerWorkerRetries(t *testing.T) {
	w, s, _, scope, sub, now, sent := workerFixture(t, 503)
	id := enqueueWorker(t, s, scope)
	start := *now
	for i, seconds := range []int{0, 1, 5, 30} {
		*now = start.Add(time.Duration(seconds) * time.Second)
		workerStep(t, w, scope.Org, true)
		workerStep(t, w, scope.Org, false)
		if len(*sent) != i+1 || (*sent)[i] != id {
			t.Fatalf("attempts=%v", *sent)
		}
	}
	page, err := s.Deliveries(context.Background(), scope, sub.ID, "", 0)
	if err != nil || len(page.Items) != 0 || page.WaitingCount != 1 || page.Waiting[0].Error != "receiver_unavailable" || !page.Waiting[0].NextAttemptAt.Equal(start.Add(2*time.Minute)) {
		t.Fatalf("waiting=%+v %v", page, err)
	}
}
func TestTriggerWorkerRunID(t *testing.T) {
	w, s, _, scope, sub, _, sent := workerFixture(t, 202)
	id := enqueueWorker(t, s, scope)
	workerStep(t, w, scope.Org, true)
	page, err := s.Deliveries(context.Background(), scope, sub.ID, "", 0)
	if err != nil || len(page.Items) != 1 || page.Items[0].ID != id || page.Items[0].Status != "delivered" || page.Items[0].RunID != "run-fixture" || len(*sent) != 1 {
		t.Fatalf("receipt=%+v %v attempts=%v", page, err, *sent)
	}
}
func TestTriggerWorkerLeaseRecovery(t *testing.T) {
	w, s, _, scope, sub, now, sent := workerFixture(t, 202)
	id := enqueueWorker(t, s, scope)
	job, ok, err := w.claim(context.Background(), scope.Org)
	if err != nil || !ok {
		t.Fatalf("claim=%+v %v %v", job, ok, err)
	}
	workerStep(t, w, scope.Org, false)
	*now = job.LeaseUntil
	// A new service and worker share only the durable store and codec.
	reopened := &Service{Store: s.Store, Resolver: s.Resolver, Codec: s.Codec, Now: s.Now}
	other := &Worker{Service: reopened, Sender: w.Sender, Keys: w.Keys}
	workerStep(t, other, scope.Org, true)
	if len(*sent) != 1 || (*sent)[0] != id {
		t.Fatalf("recovery changed identity: %v", *sent)
	}
	if err := s.Complete(context.Background(), scope.Org, id, job.Lease, Delivery{Status: "failed"}); err == nil {
		t.Fatal("stale lease completed")
	}
	page, _ := reopened.Deliveries(context.Background(), scope, sub.ID, "", 0)
	if len(page.Items) != 1 || page.Items[0].ID != id {
		t.Fatalf("recovery receipts=%+v", page)
	}
}
func TestTriggerWorkerRejectsChangedBindings(t *testing.T) {
	for _, change := range []string{"revoked", "disabled", "deleted", "changed_after_key"} {
		t.Run(change, func(t *testing.T) {
			w, s, resolver, scope, sub, _, sent := workerFixture(t, 202)
			enqueueWorker(t, s, scope)
			switch change {
			case "revoked":
				resolver.active = false
			case "disabled":
				_, _ = s.Patch(context.Background(), scope, sub.ID, []byte(`{"enabled":false}`))
			case "deleted":
				_ = s.Delete(context.Background(), scope, sub.ID)
			case "changed_after_key":
				w.Keys = &workerKeys{before: func() { _, _ = s.Patch(context.Background(), scope, sub.ID, []byte(`{"enabled":false}`)) }}
			}
			if change == "deleted" {
				// Delete purges queued jobs and unreferenced endpoints; Step finds nothing and never resurrects zombie receipts (DJ-005).
				workerStep(t, w, scope.Org, false)
				state, _ := s.Snapshot(context.Background(), scope.Org)
				if len(*sent) != 0 || len(state.Jobs) != 0 || len(state.Endpoints) != 0 || len(state.Receipts[sub.ID]) != 0 {
					t.Fatalf("deleted subscription leaked state: sent=%v state=%+v", *sent, state)
				}
				return
			}
			// A trigger that is off is not asked for its events; one that is
			// switched off during the attempt keeps the event, unsent.
			workerStep(t, w, scope.Org, change != "disabled")
			state, _ := s.Snapshot(context.Background(), scope.Org)
			if change != "revoked" {
				if len(*sent) != 0 || len(state.Jobs) != 1 || len(state.Receipts[sub.ID]) != 0 {
					t.Fatalf("switched off: sent=%v state=%+v", *sent, state)
				}
				return
			}
			if len(*sent) != 0 || len(state.Jobs) != 0 || len(state.Receipts[sub.ID]) != 1 || state.Receipts[sub.ID][0].Status != "rejected" {
				t.Fatalf("sent=%v state=%+v", *sent, state)
			}
		})
	}
}

type workerChangedResolver struct {
	base   BindingResolver
	change func(*Binding)
}

func (r workerChangedResolver) Resolve(ctx context.Context, scope Scope, connector, event, id string) (Binding, error) {
	b, err := r.base.Resolve(ctx, scope, connector, event, id)
	r.change(&b)
	return b, err
}
func TestTriggerWorkerRejectsIdentityChanges(t *testing.T) {
	for name, change := range map[string]func(*Binding){
		"org": func(b *Binding) { b.Endpoint.Org = "other" }, "account": func(b *Binding) { b.Endpoint.Account = "other" },
		"provider": func(b *Binding) { b.Endpoint.ProviderID = "other" }, "epoch": func(b *Binding) { b.Endpoint.KeyEpoch = "other" },
		"agent": func(b *Binding) { b.Agent = "other" }, "owner": func(b *Binding) { b.Owner = "other" },
		"scope":       func(b *Binding) { b.Personal = true; b.Owner = "user-a" },
		"destination": func(b *Binding) { b.Destination = "https://other.example/run" }, "key": func(b *Binding) { b.SecretRef = "other" },
	} {
		t.Run(name, func(t *testing.T) {
			w, s, resolver, scope, sub, _, sent := workerFixture(t, 202)
			enqueueWorker(t, s, scope)
			s.Resolver = workerChangedResolver{base: resolver, change: change}
			workerStep(t, w, scope.Org, true)
			page, _ := s.Deliveries(context.Background(), scope, sub.ID, "", 0)
			if len(*sent) != 0 || len(page.Items) != 1 || page.Items[0].Status != "rejected" {
				t.Fatalf("changed %s sent=%v page=%+v", name, *sent, page)
			}
		})
	}
}
func TestTriggerWorkerRejectsBindingChangesDuringSigning(t *testing.T) {
	for name, change := range map[string]func(*Binding){
		"revoked":     func(b *Binding) { b.Active = false },
		"owner":       func(b *Binding) { b.Owner = "other" },
		"scope":       func(b *Binding) { b.Personal = true; b.Owner = "user-a" },
		"org":         func(b *Binding) { b.Endpoint.Org = "other" },
		"agent":       func(b *Binding) { b.Agent = "other" },
		"account":     func(b *Binding) { b.Endpoint.Account = "other" },
		"connector":   func(b *Binding) { b.Endpoint.ConnectorID = "other" },
		"provider":    func(b *Binding) { b.Endpoint.ProviderID = "other" },
		"endpoint":    func(b *Binding) { b.Endpoint.ID = "other" },
		"epoch":       func(b *Binding) { b.Endpoint.KeyEpoch = "other" },
		"event":       func(b *Binding) { b.Endpoint.Event = "other" },
		"destination": func(b *Binding) { b.Destination = "https://other.example/run" },
		"key":         func(b *Binding) { b.SecretRef = "other" },
	} {
		t.Run(name, func(t *testing.T) {
			w, s, resolver, scope, sub, _, sent := workerFixture(t, 202)
			id := enqueueWorker(t, s, scope)
			signed, refreshed := false, false
			s.Resolver = workerChangedResolver{base: resolver, change: func(b *Binding) {
				if signed {
					refreshed = true
					change(b)
				}
			}}
			w.Keys = &workerKeys{before: func() { signed = true }}
			workerStep(t, w, scope.Org, true)
			state, err := s.Snapshot(context.Background(), scope.Org)
			if err != nil {
				t.Fatal(err)
			}
			rows := state.Receipts[sub.ID]
			if !signed || !refreshed || len(*sent) != 0 || len(state.Jobs) != 0 || len(rows) != 1 || rows[0].ID != id || rows[0].Status != "rejected" {
				t.Fatalf("signed=%v refreshed=%v sent=%v state=%+v", signed, refreshed, *sent, state)
			}
		})
	}
	for _, change := range []string{"disabled", "deleted"} {
		t.Run("subscription_"+change+"_during_refresh", func(t *testing.T) {
			w, s, resolver, scope, sub, _, sent := workerFixture(t, 202)
			id := enqueueWorker(t, s, scope)
			signed, refreshed := false, false
			s.Resolver = workerChangedResolver{base: resolver, change: func(_ *Binding) {
				if !signed {
					return
				}
				refreshed = true
				// Mutate only the subscription; return the unchanged active binding.
				var err error
				if change == "disabled" {
					_, err = s.Patch(context.Background(), scope, sub.ID, []byte(`{"enabled":false}`))
				} else {
					err = s.Delete(context.Background(), scope, sub.ID)
				}
				if err != nil {
					t.Fatal(err)
				}
			}}
			w.Keys = &workerKeys{before: func() { signed = true }}
			if change == "deleted" {
				// Delete mid-flight removes the subscription & queued job; Step completes without sending or resurrecting zombie receipts (DJ-005).
				_, _ = w.Step(context.Background(), scope.Org)
				state, err := s.Snapshot(context.Background(), scope.Org)
				if err != nil {
					t.Fatal(err)
				}
				if !signed || !refreshed || len(*sent) != 0 || len(state.Jobs) != 0 || len(state.Endpoints) != 0 || len(state.Receipts[sub.ID]) != 0 {
					t.Fatalf("deleted mid-flight resurrected state: signed=%v refreshed=%v sent=%v state=%+v", signed, refreshed, *sent, state)
				}
				return
			}
			workerStep(t, w, scope.Org, true)
			state, err := s.Snapshot(context.Background(), scope.Org)
			if err != nil {
				t.Fatal(err)
			}
			if _, waits := state.Jobs[id]; !signed || !refreshed || len(*sent) != 0 || !waits || len(state.Receipts[sub.ID]) != 0 {
				t.Fatalf("signed=%v refreshed=%v sent=%v state=%+v", signed, refreshed, *sent, state)
			}
		})
	}
}

func workerEventWithdrawals() map[string]func(*Binding) {
	return map[string]func(*Binding){
		"event_removed":        func(b *Binding) { b.Provider.Triggers = nil },
		"citation_withdrawn":   func(b *Binding) { b.Provider.Triggers.Events[0].Sources = nil },
		"adapter_unauthorized": func(b *Binding) { b.AdapterAuthorized = func(manifest.TriggerEvent) bool { return false } },
		"only_other_event":     func(b *Binding) { b.Provider.Triggers.Events[0].Event = "issue.updated" },
	}
}

func TestTriggerWorkerRejectsWithdrawnEvents(t *testing.T) {
	for name, change := range workerEventWithdrawals() {
		for _, mode := range []string{"real", "synthetic"} {
			for _, phase := range []string{"before_attempt", "during_signing"} {
				t.Run(name+"/"+mode+"/"+phase, func(t *testing.T) {
					w, s, resolver, scope, sub, _, sent := workerFixture(t, 202)
					var id string
					if mode == "synthetic" {
						var err error
						id, err = s.Test(context.Background(), scope, sub.ID)
						if err != nil {
							t.Fatal(err)
						}
					} else {
						id = enqueueWorker(t, s, scope)
					}
					withdrawn, signed := phase == "before_attempt", false
					s.Resolver = workerChangedResolver{base: resolver, change: func(b *Binding) {
						if withdrawn {
							change(b)
						}
					}}
					w.Keys = &workerKeys{before: func() { signed, withdrawn = true, true }}
					workerStep(t, w, scope.Org, true)
					state, err := s.Snapshot(context.Background(), scope.Org)
					if err != nil {
						t.Fatal(err)
					}
					rows := state.Receipts[sub.ID]
					if signed != (phase == "during_signing") || len(*sent) != 0 || len(state.Jobs) != 0 || len(rows) != 1 || rows[0].ID != id || rows[0].Status != "rejected" {
						t.Fatalf("signed=%v sent=%v state=%+v", signed, *sent, state)
					}
				})
			}
		}
	}
}

func TestTriggerTestDeliveryRejectsWithdrawnEvents(t *testing.T) {
	for name, change := range workerEventWithdrawals() {
		t.Run(name, func(t *testing.T) {
			w, s, resolver, scope, sub, _, sent := workerFixture(t, 202)
			before, err := s.Store.Load(context.Background(), scope.Org)
			if err != nil {
				t.Fatal(err)
			}
			s.Resolver = workerChangedResolver{base: resolver, change: change}
			if name == "only_other_event" {
				events, err := s.Events(context.Background(), scope, sub.ConnectorID)
				if err != nil || len(events) != 1 || events[0].Event != "issue.updated" {
					t.Fatalf("other runnable event=%+v %v", events, err)
				}
			}
			id, err := s.Test(context.Background(), scope, sub.ID)
			subscriptionError(t, err, 400, "event_unknown")
			after, err := s.Store.Load(context.Background(), scope.Org)
			if err != nil || id != "" || string(before) != string(after) {
				t.Fatalf("withdrawn event queued/mutated state: id=%q err=%v", id, err)
			}
			workerStep(t, w, scope.Org, false)
			if len(*sent) != 0 {
				t.Fatalf("withdrawn test sent: %v", *sent)
			}
		})
	}
}

func TestTriggerWorkerConcurrentClaims(t *testing.T) {
	w, s, _, scope, _, _, _ := workerFixture(t, 202)
	enqueueWorker(t, s, scope)
	var wg sync.WaitGroup
	var mu sync.Mutex
	claimed := 0
	for range 16 {
		wg.Add(1)
		go func() {
			defer wg.Done()
			_, ok, err := w.claim(context.Background(), scope.Org)
			if err != nil {
				t.Error(err)
			}
			if ok {
				mu.Lock()
				claimed++
				mu.Unlock()
			}
		}()
	}
	wg.Wait()
	if claimed != 1 {
		t.Fatalf("claims=%d", claimed)
	}
}
func TestTriggerWorkerDeadlineAndCancelledSend(t *testing.T) {
	w, s, _, scope, sub, now, sent := workerFixture(t, 202)
	enqueueWorker(t, s, scope)
	*now = now.Add(deliveryWindow + deliveryGrace)
	workerStep(t, w, scope.Org, false) // It ends without an attempt.
	page, _ := s.Deliveries(context.Background(), scope, sub.ID, "", 0)
	if len(*sent) != 0 || len(page.Items) != 1 || page.Items[0].Error != "delivery_expired" {
		t.Fatalf("deadline=%+v sent=%v", page, *sent)
	}
	w, s, _, scope, _, _, sent = workerFixture(t, 202)
	enqueueWorker(t, s, scope)
	ctx, cancel := context.WithCancel(context.Background())
	cancel()
	_, _ = w.Step(ctx, scope.Org)
	state, _ := s.Snapshot(context.Background(), scope.Org)
	if len(*sent) != 0 || len(state.Jobs) != 1 {
		t.Fatal("shutdown lost or sent job")
	}
}
func TestTriggerWorkerRetryReauthorizes(t *testing.T) {
	w, s, resolver, scope, sub, now, sent := workerFixture(t, 503)
	enqueueWorker(t, s, scope)
	workerStep(t, w, scope.Org, true)
	resolver.active = false
	*now = now.Add(time.Second)
	workerStep(t, w, scope.Org, true)
	page, _ := s.Deliveries(context.Background(), scope, sub.ID, "", 0)
	if len(*sent) != 1 || len(page.Items) != 1 || page.Items[0].Status != "rejected" {
		t.Fatalf("revoked retry sent=%v receipt=%+v", *sent, page)
	}
}
func TestTriggerWorkerRecoversAmbiguousReceiverAcceptance(t *testing.T) {
	w, s, _, scope, sub, now, _ := workerFixture(t, 202)
	id := enqueueWorker(t, s, scope)
	store := s.Store.(*subscriptionMemory)
	accepted := map[string]bool{}
	calls := 0
	w.Sender = &Sender{client: &http.Client{Transport: triggerTransport(func(r *http.Request) (*http.Response, error) {
		calls++
		accepted[r.Header.Get("X-Omega-Trigger-Delivery")] = true
		if calls == 1 {
			store.failCommit = true
		}
		return &http.Response{StatusCode: 202, Body: io.NopCloser(strings.NewReader(`{"runId":"same-run"}`)), Header: http.Header{}}, nil
	})}}
	if worked, err := w.Step(context.Background(), scope.Org); !worked || err == nil {
		t.Fatalf("receipt outage=%v %v", worked, err)
	}
	store.failCommit = false
	state, _ := s.Snapshot(context.Background(), scope.Org)
	*now = state.Jobs[id].LeaseUntil
	workerStep(t, w, scope.Org, true)
	page, _ := s.Deliveries(context.Background(), scope, sub.ID, "", 0)
	if calls != 2 || len(accepted) != 1 || !accepted[id] || len(page.Items) != 1 || page.Items[0].ID != id || page.Items[0].RunID != "same-run" {
		t.Fatalf("ambiguous acceptance calls=%d ids=%v page=%+v", calls, accepted, page)
	}
}
func TestTriggerWorkerTerminalAndSafeFailures(t *testing.T) {
	w, s, _, scope, sub, _, sent := workerFixture(t, 400)
	enqueueWorker(t, s, scope)
	workerStep(t, w, scope.Org, true)
	workerStep(t, w, scope.Org, false)
	page, _ := s.Deliveries(context.Background(), scope, sub.ID, "", 0)
	if len(*sent) != 1 || len(page.Items) != 1 || page.Items[0].Status != "failed" || page.Items[0].Error != "receiver_refused" {
		t.Fatalf("terminal=%+v sent=%v", page, *sent)
	}
	w, s, _, scope, sub, now, sent := workerFixture(t, 202)
	w.Keys = &workerKeys{fail: true}
	enqueueWorker(t, s, scope)
	start := *now
	for _, seconds := range []int{0, 1, 5, 30} {
		*now = start.Add(time.Duration(seconds) * time.Second)
		workerStep(t, w, scope.Org, true)
	}
	page, _ = s.Deliveries(context.Background(), scope, sub.ID, "", 0)
	if len(*sent) != 0 || page.WaitingCount != 1 || page.Waiting[0].Error != "signing_unavailable" {
		t.Fatalf("unsafe signing failure=%+v", page)
	}
}
func TestTriggerWorkerCancellationDuringSendKeepsLease(t *testing.T) {
	w, s, _, scope, _, _, _ := workerFixture(t, 202)
	id := enqueueWorker(t, s, scope)
	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	w.Sender = &Sender{client: &http.Client{Transport: triggerTransport(func(r *http.Request) (*http.Response, error) { cancel(); return nil, context.Canceled })}}
	if worked, err := w.Step(ctx, scope.Org); !worked || !errors.Is(err, context.Canceled) {
		t.Fatalf("cancel=%v %v", worked, err)
	}
	state, _ := s.Snapshot(context.Background(), scope.Org)
	if len(state.Jobs) != 1 || state.Jobs[id].Lease == "" || len(state.Receipts) != 0 {
		t.Fatalf("cancelled job not recoverable: %+v", state)
	}
}
func TestTriggerTestDeliveryIsolation(t *testing.T) {
	_, s, _, scope, sub, _, _ := workerFixture(t, 202)
	other := scope
	other.Org = "org-b"
	if _, err := s.Test(context.Background(), other, sub.ID); err == nil {
		t.Fatal("foreign test accepted")
	}
	id, err := s.Test(context.Background(), scope, sub.ID)
	state, _ := s.Snapshot(context.Background(), scope.Org)
	body, openErr := s.OpenJob(state.Jobs[id])
	if err != nil || openErr != nil || len(state.Jobs) != 1 || !strings.Contains(string(body), `"synthetic":true`) {
		t.Fatalf("test=%s %v %v", body, err, openErr)
	}
	_, _ = s.Patch(context.Background(), scope, sub.ID, []byte(`{"enabled":false}`))
	if _, err := s.Test(context.Background(), scope, sub.ID); err == nil {
		t.Fatal("disabled test accepted")
	}
}
