package connectortriggers

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"math/rand/v2"
	"net/http"
	"strings"
	"testing"
	"time"
)

// refusing lets the receiver of the outage answer that it works and refuses
// every event until open says otherwise.
func refusing(o *outage) (open *bool) {
	open = new(bool)
	o.Worker.Sender = &Sender{client: &http.Client{Transport: triggerTransport(func(r *http.Request) (*http.Response, error) {
		o.sent = append(o.sent, r.Header.Get("X-Omega-Event-Id"))
		status, body := 202, `{"runId":"run-1"}`
		if o.now.Before(o.back) {
			status, body = 503, `{"error":"dispatch_unavailable"}`
		} else if !*open {
			status, body = 503, `{"error":"dispatch_refused"}`
		}
		return &http.Response{StatusCode: status, Body: io.NopCloser(strings.NewReader(body)), Header: http.Header{}}, nil
	})}}
	return open
}

func (o *outage) event(id string, size int) string {
	o.t.Helper()
	ids, _, err := o.Service.Accept(context.Background(), fixtureEndpoint(o.scope), fixtureVerified(id, `{"text":"`+strings.Repeat("x", size)+`"}`))
	if err != nil || len(ids) != 1 {
		o.t.Fatalf("accept %v %v", ids, err)
	}
	return ids[0]
}

// tick lets the worker look once without anything to send.
func (o *outage) tick() {
	o.t.Helper()
	if _, err := o.Step(context.Background(), o.scope.Org); err != nil {
		o.t.Fatal(err)
	}
}

func (o *outage) again(id string) error {
	return o.Service.SendAgain(context.Background(), o.scope, o.sub.ID, id, "acct-1")
}

// fill puts n events where those are that may be sent again, a second apart, as
// if each had come and been refused, and returns their ids, the oldest first.
func (o *outage) fill(n int) []string {
	o.t.Helper()
	ids := []string{o.event("evt-first", 10)}
	o.run()
	first, body := o.state().Kept[ids[0]], o.store.bodies[o.scope.Org+"/"+ids[0]]
	for i := 1; i < n; i++ {
		ids = append(ids, fmt.Sprintf("FILLED%020d", i))
		o.store.bodies[o.scope.Org+"/"+ids[i]] = body
	}
	*o.now = o.now.Add(time.Duration(n) * time.Second)
	if err := o.Service.Update(context.Background(), o.scope.Org, func(state *State) error {
		for i, id := range ids {
			job, later := first, time.Duration(i)*time.Second
			job.ID, job.StartedAt, job.Deadline = id, first.StartedAt.Add(later), first.Deadline.Add(later)
			state.Kept[id] = job
		}
		return nil
	}); err != nil {
		o.t.Fatal(err)
	}
	return ids
}

func wantCode(t *testing.T, err error, status int, code string) {
	t.Helper()
	var e *Error
	if !errors.As(err, &e) || e.Status != status || e.Code != code {
		t.Fatalf("got %v, want %d %s", err, status, code)
	}
}

// whole checks that every kept event has its body, that no body is left without
// an event, and that an organization holds no more than its waiting events may.
func (o *outage) whole() {
	o.t.Helper()
	state := o.state()
	var kept load
	for id, job := range state.Kept {
		kept.add(job)
		if job.Sealed != "" || len(o.store.bodies[o.scope.Org+"/"+id]) != job.BodyBytes || job.BodyBytes == 0 {
			o.t.Fatalf("kept event without its body: %+v", job)
		}
	}
	own := map[string]load{}
	for _, jobs := range []map[string]Job{state.Jobs, state.Kept} {
		for id, job := range jobs {
			if _, both := state.Kept[id]; job.Waits || both {
				l := own[job.SubscriptionID]
				l.add(job)
				own[job.SubscriptionID] = l
				if id != job.ID {
					o.t.Fatalf("job under another id: %+v", job)
				}
			}
		}
	}
	all := load{}
	for id, l := range own {
		if kept.events > 0 && (l.events > ownWaitingEvents || l.bytes > ownWaitingBytes) {
			o.t.Fatalf("trigger %s holds %+v", id, l)
		}
		all.events, all.bytes = all.events+l.events, all.bytes+l.bytes
	}
	if kept.events > 0 && (all.events > maxWaitingEvents || all.bytes > maxWaitingBytes) {
		o.t.Fatalf("the organization holds %+v", all)
	}
	for key := range o.store.bodies {
		id := strings.TrimPrefix(key, o.scope.Org+"/")
		_, waits := state.Jobs[id]
		if _, ok := state.Kept[id]; !ok && !waits {
			o.t.Fatalf("a body outlived its event %s", id)
		}
	}
}

func TestTriggerRefusedEventCanBeSentAgain(t *testing.T) {
	o := newOutage(t, 0)
	open := refusing(o)
	id := enqueueWorker(t, o.Service, o.scope)
	o.run()
	row := o.page().Items[0]
	if row.Status != "failed" || row.Error != "receiver_refused" || !row.SendAgainUntil.Equal(o.start.Add(24*time.Hour)) || row.SentAgain != nil {
		t.Fatalf("receipt=%+v", row)
	}
	o.whole()
	// Still refused: one attempt, and it can be tried once more.
	*o.now = o.start.Add(time.Hour)
	before := len(o.sent)
	if err := o.again(id); err != nil {
		t.Fatal(err)
	}
	if page := o.page(); len(page.Items) != 0 || page.WaitingCount != 1 || page.Waiting[0].SentAgain == nil || page.Waiting[0].SentAgain.By != "acct-1" {
		t.Fatalf("page=%+v", page)
	}
	if err := o.again(id); err != nil { // A second press starts nothing new.
		t.Fatal(err)
	}
	o.run()
	if row := o.page().Items[0]; len(o.sent) != before+1 || row.Status != "failed" || row.SentAgain == nil || row.SendAgainUntil.IsZero() {
		t.Fatalf("sent=%v receipt=%+v", o.sent, row)
	}
	o.whole()
	// The reason is gone.
	*open, *o.now = true, o.start.Add(23*time.Hour)
	if err := o.again(id); err != nil {
		t.Fatal(err)
	}
	o.run()
	page := o.page()
	if len(page.Items) != 1 || page.Items[0].Status != "delivered" || page.Items[0].RunID != "run-1" || !page.Items[0].SendAgainUntil.IsZero() ||
		page.Items[0].SentAgain.By != "acct-1" || !page.Items[0].SentAgain.At.Equal(o.start.Add(23*time.Hour)) || len(o.store.bodies) != 0 {
		t.Fatalf("page=%+v bodies=%d", page, len(o.store.bodies))
	}
	for _, sent := range o.sent {
		if sent != id {
			t.Fatalf("another delivery id: %v", o.sent)
		}
	}
	wantCode(t, o.again(id), 409, "delivery_not_kept")
}

// The receiver is away when somebody presses: the event waits like any other.
func TestTriggerSentAgainWaitsForAReceiverThatIsAway(t *testing.T) {
	o := newOutage(t, 0)
	open := refusing(o)
	id := enqueueWorker(t, o.Service, o.scope)
	o.run()
	*open, *o.now, o.back = true, o.start.Add(2*time.Hour), o.start.Add(5*time.Hour)
	if err := o.again(id); err != nil {
		t.Fatal(err)
	}
	o.run()
	if row := o.page().Items; len(row) != 1 || row[0].Status != "delivered" || o.now.Sub(o.start) > 6*time.Hour {
		t.Fatalf("receipt=%+v after %v", row, o.now.Sub(o.start))
	}
	o.whole()
}

func TestTriggerKeptEventGoesInTime(t *testing.T) {
	failed := func(t *testing.T) (*outage, string) {
		o := newOutage(t, 0)
		refusing(o)
		id := enqueueWorker(t, o.Service, o.scope)
		o.run()
		if len(o.state().Kept) != 1 || len(o.store.bodies) != 1 {
			t.Fatalf("kept=%v", o.state().Kept)
		}
		return o, id
	}
	gone := func(t *testing.T, o *outage) {
		t.Helper()
		if len(o.state().Kept) != 0 || len(o.store.bodies) != 0 {
			t.Fatalf("kept=%v bodies=%d", o.state().Kept, len(o.store.bodies))
		}
	}
	t.Run("a day after it arrived, without a new event", func(t *testing.T) {
		o, id := failed(t)
		*o.now = o.start.Add(24*time.Hour - time.Second)
		o.tick()
		if len(o.state().Kept) != 1 {
			t.Fatal("forgotten too early")
		}
		*o.now = o.start.Add(24 * time.Hour)
		if row := o.page().Items[0]; !row.SendAgainUntil.IsZero() {
			t.Fatalf("offered after its day: %+v", row)
		}
		wantCode(t, o.again(id), 409, "delivery_not_kept")
		o.tick()
		gone(t, o)
	})
	t.Run("with its trigger", func(t *testing.T) {
		o, _ := failed(t)
		if err := o.Service.Delete(context.Background(), o.scope, o.sub.ID); err != nil {
			t.Fatal(err)
		}
		gone(t, o)
	})
	t.Run("with its connection, within a minute", func(t *testing.T) {
		for _, change := range []struct {
			name string
			with func(Binding) (Binding, error)
			goes bool
		}{
			{"has to be signed in again", signedOut, false},
			{"signed out, and another account", func(b Binding) (Binding, error) { b.Active, b.Endpoint.Account = false, "other"; return b, nil }, true},
			{"switched off", func(b Binding) (Binding, error) { return Binding{}, switchedOff }, false},
			{"deleted", func(b Binding) (Binding, error) { return b, notFound }, true},
			{"another account", otherAccount, true},
			{"cannot be read now", func(b Binding) (Binding, error) { return b, errors.New("synthetic") }, false},
		} {
			t.Run(change.name, func(t *testing.T) {
				o, _ := failed(t)
				o.Service.Resolver = changedResolver{o.Service.Resolver, change.with}
				*o.now = o.now.Add(2 * unboundEvery)
				o.tick()
				if change.goes {
					gone(t, o)
				} else if len(o.state().Kept) != 1 {
					t.Fatal("forgotten although it can be back")
				}
			})
		}
	})
	t.Run("with its organization", func(t *testing.T) {
		o, id := failed(t)
		var jobs []string
		events, err := (orgRemoverFunc(func(ids func([]byte) ([]string, []string, error)) (err error) {
			jobs, _, err = ids(o.store.rows[o.scope.Org])
			return err
		})).remove(o.Service, o.scope.Org)
		if err != nil {
			t.Fatal(err)
		}
		if len(jobs) != 1 || jobs[0] != id || events != 1 {
			t.Fatalf("bodies of %v go, %d events counted", jobs, events)
		}
	})
}

// changedResolver answers with another binding than before.
type changedResolver struct {
	BindingResolver
	with func(Binding) (Binding, error)
}

func (r changedResolver) Resolve(ctx context.Context, scope Scope, connector, event, id string) (Binding, error) {
	b, err := r.BindingResolver.Resolve(ctx, scope, connector, event, id)
	if err != nil {
		return b, err
	}
	return r.with(b)
}
func otherAccount(b Binding) (Binding, error) { b.Endpoint.KeyEpoch = "epoch-other"; return b, nil }
func signedOut(b Binding) (Binding, error)    { b.Active = false; return b, nil }

// orgRemoverFunc stands for a store that can forget an organization.
type orgRemoverFunc func(ids func([]byte) ([]string, []string, error)) error

type removingStore struct {
	SnapshotStore
	with orgRemoverFunc
}

func (s removingStore) RemoveOrg(_ context.Context, _ string, ids func([]byte) ([]string, []string, error)) error {
	return s.with(ids)
}
func (f orgRemoverFunc) remove(s *Service, org string) (int, error) {
	copied := *s
	copied.Store = removingStore{s.Store, f}
	return copied.RemoveOrg(context.Background(), org)
}

func TestTriggerSwitchedOffSendsNothingAgain(t *testing.T) {
	o := newOutage(t, 0)
	open := refusing(o)
	id := enqueueWorker(t, o.Service, o.scope)
	o.run()
	patch := func(body string) {
		t.Helper()
		if _, err := o.Service.Patch(context.Background(), o.scope, o.sub.ID, []byte(body)); err != nil {
			t.Fatal(err)
		}
	}
	patch(`{"enabled":false}`)
	*open = true
	wantCode(t, o.again(id), 409, "trigger_disabled")
	if row := o.page().Items[0]; !row.SendAgainUntil.IsZero() {
		t.Fatalf("offered while the trigger is off: %+v", row)
	}
	// It is kept meanwhile, and an edited filter does not take it away.
	patch(`{"enabled":true,"filter":{}}`)
	if err := o.again(id); err != nil {
		t.Fatal(err)
	}
	o.run()
	if row := o.page().Items[0]; row.Status != "delivered" {
		t.Fatalf("receipt=%+v", row)
	}
}

func TestTriggerSendAgainRefusals(t *testing.T) {
	o := newOutage(t, 0)
	refusing(o)
	id := enqueueWorker(t, o.Service, o.scope)
	o.run()
	other := o.scope
	other.Agent = "agent-other"
	wantCode(t, o.Service.SendAgain(context.Background(), other, o.sub.ID, id, ""), 404, "trigger_not_found")
	wantCode(t, o.again("no-such-delivery"), 409, "delivery_not_kept")
	wantCode(t, o.again(""), 400, "invalid_body")
	wantCode(t, o.Service.SendAgain(context.Background(), o.scope, o.sub.ID, id, "two\nlines"), 400, "invalid_body")
	o.Service.Resolver = changedResolver{o.Service.Resolver, otherAccount}
	wantCode(t, o.again(id), 409, "binding_changed")
}

// What cannot be sent again is not offered: a test event, one whose body cannot
// be put beside the snapshot, and one whose trigger went during its last attempt.
func TestTriggerNotKept(t *testing.T) {
	t.Run("a test event", func(t *testing.T) {
		o := newOutage(t, 0)
		refusing(o)
		if _, err := o.Service.Test(context.Background(), o.scope, o.sub.ID); err != nil {
			t.Fatal(err)
		}
		o.run()
		if row := o.page().Items[0]; row.Status != "failed" || !row.SendAgainUntil.IsZero() || len(o.store.bodies) != 0 {
			t.Fatalf("receipt=%+v bodies=%d", row, len(o.store.bodies))
		}
	})
	t.Run("the store refuses its body", func(t *testing.T) {
		o := newOutage(t, 0)
		refusing(o)
		enqueueWorker(t, o.Service, o.scope)
		o.store.fail = true
		o.run()
		if row := o.page().Items[0]; row.Status != "failed" || !row.SendAgainUntil.IsZero() || len(o.state().Kept) != 0 {
			t.Fatalf("receipt=%+v", row)
		}
	})
	t.Run("its trigger is deleted while its body is written", func(t *testing.T) {
		o := newOutage(t, 0)
		refusing(o)
		enqueueWorker(t, o.Service, o.scope)
		o.store.onPut = func() {
			if err := o.Service.Delete(context.Background(), o.scope, o.sub.ID); err != nil {
				t.Fatal(err)
			}
		}
		for range 4 {
			*o.now = o.now.Add(31 * time.Second)
			_, _ = o.Step(context.Background(), o.scope.Org)
		}
		o.whole()
		if len(o.store.bodies) != 0 {
			t.Fatalf("bodies=%d", len(o.store.bodies))
		}
	})
}

// Kept events take only what those that wait leave free, the oldest go first.
func TestTriggerKeptEventsMakeRoom(t *testing.T) {
	o := newOutage(t, 0)
	refusing(o)
	ids := o.fill(ownWaitingEvents)
	for i := range 10 {
		*o.now = o.now.Add(time.Second)
		ids = append(ids, o.event(fmt.Sprintf("evt-%d", i), 10))
		o.run()
	}
	kept := o.state().Kept
	if len(kept) != ownWaitingEvents {
		t.Fatalf("%d kept", len(kept))
	}
	for i, id := range ids {
		if _, ok := kept[id]; ok != (i >= 10) {
			t.Fatalf("event %d kept: %v", i, ok)
		}
	}
	o.whole()
	// Now the receiver is away, and new events want to wait.
	o.back = o.now.Add(time.Hour)
	for i := range 20 {
		o.event(fmt.Sprintf("evt-late-%d", i), 10)
	}
	for range 8 * 20 {
		*o.now = o.now.Add(time.Second)
		o.tick()
	}
	waits := 0
	for _, job := range o.state().Jobs {
		if job.Waits {
			waits++
		}
	}
	if waits != 20 || len(o.state().Kept) != ownWaitingEvents-20 {
		t.Fatalf("%d wait, %d are kept", waits, len(o.state().Kept))
	}
	o.whole()
}

// A connection that is back within the day sends what was kept.
func TestTriggerKeptEventOutlivesItsConnection(t *testing.T) {
	for name, with := range map[string]func(Binding) (Binding, error){
		"switched off": func(Binding) (Binding, error) { return Binding{}, switchedOff }, "signed out": signedOut,
	} {
		t.Run(name, func(t *testing.T) {
			o := newOutage(t, 0)
			open := refusing(o)
			id := enqueueWorker(t, o.Service, o.scope)
			o.run()
			*open = true
			before, sent := o.Service.Resolver, len(o.sent)
			o.Service.Resolver = changedResolver{before, with}
			*o.now = o.now.Add(time.Hour)
			o.tick()
			wantCode(t, o.again(id), 409, "connector_not_connected")
			o.Service.Resolver = before
			o.tick()
			if err := o.again(id); err != nil {
				t.Fatal(err)
			}
			o.run()
			if row := o.page().Items[0]; row.Status != "delivered" || row.ID != id || len(o.sent) != sent+1 {
				t.Fatalf("%+v after %d attempts", row, len(o.sent)-sent)
			}
			o.whole()
		})
	}
}

// Another gateway ends the event while this one has just written its body.
func TestTriggerKeptMeanwhileKeepsItsBody(t *testing.T) {
	for name, writes := range map[string]func(*outage, Job, Delivery){
		"its body moves aside": func(o *outage, job Job, _ Delivery) { o.Service.putAside(context.Background(), job.Org, []Job{job}) },
		"it begins to wait": func(o *outage, job Job, _ Delivery) {
			job.Attempts = maxAttempts
			wantCode(o.t, o.Service.wait(context.Background(), job, o.now.Add(time.Minute), "receiver_unavailable"), 409, "lease_lost")
		},
		"it fails here too": func(o *outage, job Job, receipt Delivery) {
			wantCode(o.t, o.Service.Complete(context.Background(), job.Org, job.ID, job.Lease, receipt), 409, "lease_lost")
		},
	} {
		t.Run(name, func(t *testing.T) {
			o := newOutage(t, 0)
			open := refusing(o)
			id := enqueueWorker(t, o.Service, o.scope)
			job, ok, err := o.claim(context.Background(), o.scope.Org)
			if err != nil || !ok || job.ID != id {
				t.Fatalf("claim %v %v %v", job.ID, ok, err)
			}
			receipt := Delivery{ID: id, At: *o.now, Status: "failed", Error: "receiver_refused"}
			ended := false
			o.store.onPut = func() {
				ended = true
				if err := o.Service.Complete(context.Background(), job.Org, id, job.Lease, receipt); err != nil {
					t.Fatal(err)
				}
			}
			writes(o, job, receipt)
			if !ended || len(o.state().Kept) != 1 || len(o.store.bodies) != 1 {
				t.Fatalf("ended=%v kept=%d bodies=%d", ended, len(o.state().Kept), len(o.store.bodies))
			}
			o.whole()
			*open = true
			if err := o.again(id); err != nil {
				t.Fatal(err)
			}
			o.run()
			if row := o.page().Items[0]; row.Status != "delivered" {
				t.Fatalf("%+v", row)
			}
		})
	}
}

// Receipts that are older than a day make room before what was promised for one.
func TestTriggerOldReceiptsGoBeforeKeptEvents(t *testing.T) {
	o := newOutage(t, 0)
	refusing(o)
	id := enqueueWorker(t, o.Service, o.scope)
	o.run()
	if err := o.Service.Update(context.Background(), o.scope.Org, func(state *State) error {
		for i := range 5_000 {
			state.Receipts[o.sub.ID] = append(state.Receipts[o.sub.ID], Delivery{ID: fmt.Sprintf("OLD%023d", i), At: o.now.Add(-48*time.Hour - time.Duration(i)*time.Second), Status: "delivered", RunID: "run-1"})
		}
		return nil
	}); err != nil {
		t.Fatal(err)
	}
	size := len(o.store.rows[o.scope.Org])
	if err := o.Service.update(context.Background(), o.scope.Org, size-1, unavailable, func(*State) error { return nil }); err != nil {
		t.Fatal(err)
	}
	if _, ok := o.state().Kept[id]; !ok || len(o.store.rows[o.scope.Org]) >= size || len(o.store.bodies) != 1 {
		t.Fatalf("kept=%v, %d of %d bytes, %d bodies", ok, len(o.store.rows[o.scope.Org]), size, len(o.store.bodies))
	}
}

// A full snapshot drops what somebody may send again before it refuses an event.
func TestTriggerKeptEventsLeaveAFullSnapshot(t *testing.T) {
	o := newOutage(t, 0)
	refusing(o)
	enqueueWorker(t, o.Service, o.scope)
	o.run()
	size := len(o.store.rows[o.scope.Org])
	if err := o.Service.update(context.Background(), o.scope.Org, size-1, unavailable, func(*State) error { return nil }); err != nil {
		t.Fatal(err)
	}
	if len(o.state().Kept) != 0 || len(o.page().Items) != 1 || len(o.store.bodies) != 0 {
		t.Fatalf("kept=%d page=%+v bodies=%d", len(o.state().Kept), o.page(), len(o.store.bodies))
	}
}

// A gateway from before this change reads the snapshot and drops what it does
// not know with its next change; nothing else is lost.
func TestTriggerOlderGatewayReadsKeptEvents(t *testing.T) {
	o := newOutage(t, 0)
	refusing(o)
	enqueueWorker(t, o.Service, o.scope)
	o.run()
	var state map[string]json.RawMessage
	if err := json.Unmarshal(o.store.rows[o.scope.Org], &state); err != nil {
		t.Fatal(err)
	}
	if _, ok := state["Kept"]; !ok {
		t.Fatal("no kept events in the snapshot")
	}
	delete(state, "Kept")
	o.store.rows[o.scope.Org], _ = json.Marshal(state)
	if row := o.page().Items[0]; row.Status != "failed" || !row.SendAgainUntil.IsZero() {
		t.Fatalf("receipt=%+v", row)
	}
}

func TestTriggerKeptEventsStayWhole(t *testing.T) {
	for seed := range uint64(6) {
		r := rand.New(rand.NewPCG(seed, 7))
		o := newOutage(t, 0)
		open := refusing(o)
		var ids []string
		for step := range 250 {
			switch r.IntN(8) {
			case 0, 1, 2:
				// A trigger that is switched off takes none.
				made, _, err := o.Service.Accept(context.Background(), fixtureEndpoint(o.scope), fixtureVerified(fmt.Sprintf("evt-%d-%d", seed, step), `{"text":"`+strings.Repeat("x", r.IntN(3_000))+`"}`))
				if err != nil {
					t.Fatal(err)
				}
				ids = append(ids, made...)
			case 3:
				*open = r.IntN(3) == 0
			case 4:
				o.back = o.now.Add(time.Duration(r.IntN(90)) * time.Minute)
			case 5:
				if len(ids) > 0 {
					_ = o.again(ids[r.IntN(len(ids))])
				}
			case 6:
				*o.now = o.now.Add(time.Duration(r.IntN(120)) * time.Minute)
			default:
				_, err := o.Service.Patch(context.Background(), o.scope, o.sub.ID, []byte(fmt.Sprintf(`{"enabled":%v}`, r.IntN(4) != 0)))
				if err != nil {
					t.Fatal(err)
				}
			}
			for range r.IntN(4) {
				o.tick()
			}
			o.whole()
		}
		for _, row := range o.page().Items {
			if job, ok := o.state().Kept[row.ID]; !row.SendAgainUntil.IsZero() && (!ok || !row.SendAgainUntil.Equal(job.keptUntil())) {
				t.Fatalf("offered in vain: %+v", row)
			}
		}
	}
}
