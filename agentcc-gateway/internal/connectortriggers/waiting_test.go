package connectortriggers

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net/http"
	"slices"
	"strconv"
	"strings"
	"testing"
	"time"
)

// expiringCodec keeps the lifetime of a sealed body, as the real codec does.
type expiringCodec struct{ now func() time.Time }

func (c expiringCodec) Seal(_ string, raw []byte, ttl time.Duration) (string, error) {
	return strconv.FormatInt(c.now().Add(ttl).UnixNano(), 10) + "|" + string(raw), nil
}
func (c expiringCodec) Open(_, token string) ([]byte, error) {
	until, raw, _ := strings.Cut(token, "|")
	if at, err := strconv.ParseInt(until, 10, 64); err != nil || c.now().UnixNano() >= at {
		return nil, errors.New("sealed body expired")
	}
	return []byte(raw), nil
}

type bodyMemory struct {
	*subscriptionMemory
	bodies map[string]string
	fail   bool
}

func (m *bodyMemory) PutBody(_ context.Context, org, id, sealed string, ttl time.Duration) error {
	if m.fail || ttl <= 0 {
		return errors.New("synthetic body failure")
	}
	m.bodies[org+"/"+id] = sealed
	return nil
}
func (m *bodyMemory) GetBody(_ context.Context, org, id string) (string, error) {
	if m.fail {
		return "", errors.New("synthetic body failure")
	}
	return m.bodies[org+"/"+id], nil
}
func (m *bodyMemory) DeleteBodies(_ context.Context, org string, ids ...string) error {
	for _, id := range ids {
		delete(m.bodies, org+"/"+id)
	}
	return nil
}

type outage struct {
	*Worker
	t     *testing.T
	store *bodyMemory
	scope Scope
	sub   Subscription
	now   *time.Time
	back  time.Time // the receiver answers 503 before
	sent  []string
	at    []time.Duration
	start time.Time
}

func newOutage(t *testing.T, away time.Duration) *outage {
	t.Helper()
	w, s, _, scope, sub, now, _ := workerFixture(t, 202)
	o := &outage{Worker: w, t: t, scope: scope, sub: sub, now: now, start: *now, back: now.Add(away)}
	o.store = &bodyMemory{subscriptionMemory: s.Store.(*subscriptionMemory), bodies: map[string]string{}}
	s.Store, s.Codec = o.store, expiringCodec{s.Now}
	w.Sender = &Sender{client: &http.Client{Transport: triggerTransport(func(r *http.Request) (*http.Response, error) {
		o.sent, o.at = append(o.sent, r.Header.Get("X-Omega-Event-Id")), append(o.at, now.Sub(o.start))
		status := 202
		if now.Before(o.back) {
			status = 503
		}
		return &http.Response{StatusCode: status, Body: io.NopCloser(strings.NewReader(`{"runId":"run-1"}`)), Header: http.Header{}}, nil
	})}}
	return o
}
func (o *outage) state() *State {
	o.t.Helper()
	state, err := o.Service.Snapshot(context.Background(), o.scope.Org)
	if err != nil {
		o.t.Fatal(err)
	}
	return state
}
func (o *outage) page() DeliveryPage {
	o.t.Helper()
	page, err := o.Service.Deliveries(context.Background(), o.scope, o.sub.ID, "", 0)
	if err != nil {
		o.t.Fatal(err)
	}
	return page
}

// run works until nothing waits, going from one due time to the next.
func (o *outage) run() {
	o.t.Helper()
	for range 100 {
		jobs := o.state().Jobs
		if len(jobs) == 0 {
			return
		}
		var due time.Time
		for _, job := range jobs {
			if due.IsZero() || job.DueAt.Before(due) {
				due = job.DueAt
			}
		}
		if due.After(*o.now) {
			*o.now = due
		}
		workerStep(o.t, o.Worker, o.scope.Org, true)
	}
	o.t.Fatal("the queue is never empty")
}

func TestTriggerEventOutlivesAnOutage(t *testing.T) {
	for _, away := range []time.Duration{0, 20 * time.Second, time.Minute, 3 * time.Minute, time.Hour, 10 * time.Hour, 24 * time.Hour} {
		t.Run(away.String(), func(t *testing.T) {
			o := newOutage(t, away)
			id := enqueueWorker(t, o.Service, o.scope)
			o.run()
			page := o.page()
			if len(page.Items) != 1 || page.Items[0].Status != "delivered" || page.Items[0].RunID != "run-1" || page.Items[0].ID != id {
				t.Fatalf("receiver away for %v: %+v", away, page)
			}
			for _, sent := range o.sent {
				if sent != id {
					t.Fatalf("an attempt changed the delivery id: %v", o.sent)
				}
			}
			// It does not wait much longer than the outage lasted.
			if late := o.at[len(o.at)-1] - away; late > max(30*time.Second, min(2*away, time.Hour)) {
				t.Fatalf("delivered %v after the receiver was back", late)
			}
			if len(o.store.bodies) != 0 {
				t.Fatalf("a body outlived its event: %v", o.store.bodies)
			}
		})
	}
}

func TestTriggerWaitsGrowForADay(t *testing.T) {
	o := newOutage(t, 1000*time.Hour)
	enqueueWorker(t, o.Service, o.scope)
	o.run()
	if last := o.at[len(o.at)-1]; last < 24*time.Hour {
		t.Fatalf("gave up after %v", last)
	}
	for i := 2; i < len(o.at); i++ {
		if before, wait := o.at[i-1]-o.at[i-2], o.at[i]-o.at[i-1]; wait < before || wait > time.Hour {
			t.Fatalf("attempt %d waits %v after %v", i+1, wait, before)
		}
	}
	if len(o.at) > 40 {
		t.Fatalf("%d attempts for one event", len(o.at))
	}
	page := o.page()
	if len(page.Items) != 1 || page.WaitingCount != 0 {
		t.Fatalf("page=%+v", page)
	}
	row := page.Items[0]
	if row.Status != "failed" || row.Error != "receiver_unavailable" || row.Attempts != len(o.at) || !row.ReceivedAt.Equal(o.start) || row.At.Sub(row.ReceivedAt) < 24*time.Hour {
		t.Fatalf("receipt=%+v", row)
	}
}

// Somebody waits for the answer of a test event; a day later it is of no use.
func TestTriggerTestEventIsNotKept(t *testing.T) {
	o := newOutage(t, time.Hour)
	if _, err := o.Service.Test(context.Background(), o.scope, o.sub.ID); err != nil {
		t.Fatal(err)
	}
	o.run()
	if row := o.page().Items; len(row) != 1 || row[0].Status != "failed" || len(o.at) != 4 || o.at[3] != 30*time.Second {
		t.Fatalf("receipt=%+v attempts=%v", row, o.at)
	}
}

// A job from before events were kept has its short deadline and still ends.
func TestTriggerOlderJobsStillEnd(t *testing.T) {
	o := newOutage(t, time.Hour)
	id := enqueueWorker(t, o.Service, o.scope)
	var state map[string]any
	if err := json.Unmarshal(o.store.rows[o.scope.Org], &state); err != nil {
		t.Fatal(err)
	}
	job := state["Jobs"].(map[string]any)[id].(map[string]any)
	job["Deadline"] = o.start.Add(120 * time.Second)
	for _, added := range []string{"LastError", "BodyBytes"} {
		if _, ok := job[added]; ok {
			t.Fatalf("a new event already has %s", added)
		}
	}
	o.store.rows[o.scope.Org], _ = json.Marshal(state)
	o.run()
	if row := o.page().Items; len(row) != 1 || row[0].Status != "failed" || len(o.at) != 4 {
		t.Fatalf("receipt=%+v attempts=%v", row, o.at)
	}
}

func TestTriggerWaitingBodyLeavesTheSnapshot(t *testing.T) {
	body := `{"text":"` + strings.Repeat("x", 100_000) + `"}`
	accept := func(o *outage) string {
		ids, _, err := o.Service.Accept(context.Background(), fixtureEndpoint(o.scope), fixtureVerified("evt-large", body))
		if err != nil || len(ids) != 1 {
			o.t.Fatalf("accept %v %v", ids, err)
		}
		return ids[0]
	}
	quick := func(o *outage) {
		for _, after := range quickAttempts {
			*o.now = o.start.Add(after)
			workerStep(o.t, o.Worker, o.scope.Org, true)
		}
	}
	t.Run("moved", func(t *testing.T) {
		o := newOutage(t, time.Hour)
		id := accept(o)
		quick(o)
		if size := len(o.store.rows[o.scope.Org]); size > 10_000 {
			t.Fatalf("every poll reads %d bytes for one waiting event", size)
		}
		job := o.state().Jobs[id]
		if job.Sealed != "" || job.bodyBytes() < 100_000 || o.store.bodies[o.scope.Org+"/"+id] == "" {
			t.Fatalf("job=%+v bodies=%d", job, len(o.store.bodies))
		}
		// The store fails for a while: the event waits on.
		o.store.fail, *o.now = true, job.DueAt
		workerStep(t, o.Worker, o.scope.Org, true)
		if page := o.page(); page.WaitingCount != 1 || page.Waiting[0].Error != "delivery_unavailable" {
			t.Fatalf("page=%+v", page)
		}
		o.store.fail = false
		o.run()
		if row := o.page().Items; len(row) != 1 || row[0].Status != "delivered" || len(o.store.bodies) != 0 {
			t.Fatalf("receipt=%+v bodies=%d", row, len(o.store.bodies))
		}
	})
	t.Run("kept in the snapshot when the store refuses it", func(t *testing.T) {
		o := newOutage(t, time.Hour)
		o.store.fail = true
		id := accept(o)
		quick(o)
		if o.state().Jobs[id].Sealed == "" {
			t.Fatal("the body is nowhere")
		}
		o.run()
		if row := o.page().Items; len(row) != 1 || row[0].Status != "delivered" {
			t.Fatalf("receipt=%+v", row)
		}
	})
	t.Run("gone", func(t *testing.T) {
		o := newOutage(t, time.Hour)
		accept(o)
		quick(o)
		clear(o.store.bodies)
		o.run()
		if row := o.page().Items; len(row) != 1 || row[0].Status != "failed" || row[0].Error != "payload_unavailable" {
			t.Fatalf("receipt=%+v", row)
		}
	})
	t.Run("trigger deleted", func(t *testing.T) {
		o := newOutage(t, time.Hour)
		accept(o)
		quick(o)
		if err := o.Service.Delete(context.Background(), o.scope, o.sub.ID); err != nil || len(o.store.bodies) != 0 {
			t.Fatalf("delete=%v, bodies left=%d", err, len(o.store.bodies))
		}
	})
}

func TestTriggerQueueHasLimits(t *testing.T) {
	accept := func(o *outage, id, body string) error {
		_, _, err := o.Service.Accept(context.Background(), fixtureEndpoint(o.scope), fixtureVerified(id, body))
		return err
	}
	for name, fill := range map[string]func(*State){
		"count": func(state *State) {
			for i := range maxWaitingEvents {
				id := fmt.Sprintf("job-%d", i)
				state.Jobs[id] = Job{ID: id, Org: "org-a", SubscriptionID: "another", Attempts: 4, BodyBytes: 1}
			}
		},
		"bytes": func(state *State) {
			state.Jobs["job-0"] = Job{ID: "job-0", Org: "org-a", SubscriptionID: "another", Attempts: 4, BodyBytes: maxWaitingBytes}
		},
		"snapshot": func(state *State) {
			state.Jobs["job-0"] = Job{ID: "job-0", Org: "org-a", SubscriptionID: "another", Sealed: strings.Repeat("x", acceptStateBytes-2000)}
		},
	} {
		t.Run(name, func(t *testing.T) {
			o := newOutage(t, 0)
			if err := o.Service.Update(context.Background(), o.scope.Org, func(state *State) error {
				fill(state)
				for id, job := range state.Jobs {
					job.StartedAt, job.DueAt, job.Deadline = o.start, o.start, o.start.Add(time.Hour)
					state.Jobs[id] = job
				}
				return nil
			}); err != nil {
				t.Fatal(err)
			}
			subscriptionError(t, accept(o, "evt-over", `{"text":"`+strings.Repeat("y", 3000)+`"}`), 503, "trigger_queue_full")
			page := o.page()
			if page.TurnedAway == nil || !page.TurnedAway.FirstAt.Equal(o.start) || !page.TurnedAway.LastAt.Equal(o.start) || page.WaitingCount != 0 {
				t.Fatalf("page=%+v", page)
			}
			// Noted twice a minute at most, whatever arrives.
			before := string(o.store.rows[o.scope.Org])
			*o.now = o.start.Add(turnedAwayEvery / 2)
			subscriptionError(t, accept(o, "evt-over-2", `{"text":"`+strings.Repeat("y", 3000)+`"}`), 503, "trigger_queue_full")
			if before != string(o.store.rows[o.scope.Org]) {
				t.Fatal("an event that is turned away rewrites the snapshot")
			}
			// A full queue is worked off, and the event is taken when it is sent again.
			if job, ok, err := o.claim(context.Background(), o.scope.Org); err != nil || !ok {
				t.Fatalf("a full queue is stuck: %v", err)
			} else if err := o.Service.Complete(context.Background(), o.scope.Org, job.ID, job.Lease, Delivery{Status: "delivered"}); err != nil {
				t.Fatal(err)
			}
			if err := accept(o, "evt-over", `{"text":"`+strings.Repeat("y", 3000)+`"}`); err != nil {
				t.Fatalf("sent again: %v", err)
			}
			// The note goes with the receipts.
			*o.now = o.start.Add(receiptRetention + time.Hour)
			if page := o.page(); page.TurnedAway != nil {
				t.Fatalf("old note=%+v", page.TurnedAway)
			}
		})
	}
}

func TestTriggerPageSaysWhatWaits(t *testing.T) {
	o := newOutage(t, time.Hour)
	id := enqueueWorker(t, o.Service, o.scope)
	if page := o.page(); page.WaitingCount != 1 || page.Waiting[0].Attempts != 0 || page.Waiting[0].Error != "" || len(page.Items) != 0 {
		t.Fatalf("new event: %+v", page)
	}
	workerStep(t, o.Worker, o.scope.Org, true)
	want := WaitingDelivery{ID: id, ReceivedAt: o.start, Attempts: 1, Error: "receiver_unavailable", NextAttemptAt: o.start.Add(time.Second), GivenUpAt: o.start.Add(deliveryWindow + deliveryGrace)}
	page := o.page()
	if page.WaitingCount != 1 || page.Waiting[0] != want || len(page.Items) != 0 {
		t.Fatalf("waiting=%+v want %+v", page, want)
	}
	raw, _ := json.Marshal(page)
	for _, secret := range []string{"Sealed", "issue.created", "receiver.example"} {
		if strings.Contains(string(raw), secret) {
			t.Fatalf("the page shows %s: %s", secret, raw)
		}
	}
	other := o.scope
	other.Agent = "agent-b"
	if _, err := o.Service.Deliveries(context.Background(), other, o.sub.ID, "", 0); err == nil {
		t.Fatal("another agent sees what waits")
	}
	// The newest are listed, all are counted, and only on the first page.
	if err := o.Service.Update(context.Background(), o.scope.Org, func(state *State) error {
		for i := range 2 * maxWaitingRows {
			extra := state.Jobs[id]
			extra.ID, extra.StartedAt = fmt.Sprintf("extra-%d", i), o.start.Add(time.Duration(i+1)*time.Minute)
			state.Jobs[extra.ID] = extra
			state.Receipts[o.sub.ID] = append(state.Receipts[o.sub.ID], Delivery{ID: extra.ID, At: o.start, Status: "failed", Error: "receiver_refused"})
		}
		return nil
	}); err != nil {
		t.Fatal(err)
	}
	page = o.page()
	if page.WaitingCount != 2*maxWaitingRows+1 || len(page.Waiting) != maxWaitingRows || page.Waiting[0].ID != "extra-99" || page.NextCursor == "" {
		t.Fatalf("count=%d rows=%d first=%+v", page.WaitingCount, len(page.Waiting), page.Waiting[0])
	}
	next, err := o.Service.Deliveries(context.Background(), o.scope, o.sub.ID, page.NextCursor, 0)
	if err != nil || next.WaitingCount != 0 || next.Waiting != nil || len(next.Items) != 50 {
		t.Fatalf("second page=%+v %v", next, err)
	}
}

func (o *outage) patch(body string) {
	o.t.Helper()
	if _, err := o.Service.Patch(context.Background(), o.scope, o.sub.ID, []byte(body)); err != nil {
		o.t.Fatal(err)
	}
}

func TestTriggerWaitingEventsGoOnAfterAChange(t *testing.T) {
	// fail makes the first attempts, so that the event waits.
	fail := func(o *outage) string {
		id := enqueueWorker(o.t, o.Service, o.scope)
		for _, after := range quickAttempts {
			*o.now = o.start.Add(after)
			workerStep(o.t, o.Worker, o.scope.Org, true)
		}
		return id
	}
	delivered := func(o *outage, id string) {
		o.t.Helper()
		if row := o.page().Items; len(row) != 1 || row[0].Status != "delivered" || row[0].ID != id || o.sent[len(o.sent)-1] != id {
			o.t.Fatalf("receipt=%+v sent=%v", row, o.sent)
		}
	}
	t.Run("switched off and on", func(t *testing.T) {
		o := newOutage(t, time.Minute)
		id := fail(o)
		o.patch(`{"enabled":false}`)
		before := string(o.store.rows[o.scope.Org])
		for _, after := range []time.Duration{2 * time.Minute, 5 * time.Hour, 24 * time.Hour} {
			*o.now = o.start.Add(after)
			workerStep(t, o.Worker, o.scope.Org, false)
		}
		if page := o.page(); len(o.sent) != len(quickAttempts) || page.WaitingCount != 1 || before != string(o.store.rows[o.scope.Org]) {
			t.Fatalf("sent=%v page=%+v", o.sent, page)
		}
		o.patch(`{"enabled":true}`)
		workerStep(t, o.Worker, o.scope.Org, true)
		delivered(o, id)
	})
	t.Run("off until its day is over", func(t *testing.T) {
		o := newOutage(t, time.Minute)
		fail(o)
		o.patch(`{"enabled":false}`)
		*o.now = o.start.Add(deliveryWindow + deliveryGrace)
		workerStep(t, o.Worker, o.scope.Org, true)
		if row := o.page().Items; len(row) != 1 || row[0].Status != "failed" || row[0].Error != "delivery_expired" || len(o.sent) != len(quickAttempts) || len(o.store.bodies) != 0 {
			t.Fatalf("receipt=%+v sent=%v", row, o.sent)
		}
	})
	t.Run("nothing changed, then another filter", func(t *testing.T) {
		o := newOutage(t, time.Minute)
		id := fail(o)
		o.patch(`{"enabled":true}`)
		o.patch(`{"filter":{"/team":"beta"}}`)
		if ids, _, err := o.Service.Accept(context.Background(), fixtureEndpoint(o.scope), fixtureVerified("evt-new", `{"team":"alpha"}`)); err != nil || len(ids) != 0 {
			t.Fatalf("the new filter does not hold for new events: %v %v", ids, err)
		}
		o.run()
		delivered(o, id)
	})
	t.Run("another filter during the attempt", func(t *testing.T) {
		o := newOutage(t, 0)
		id := enqueueWorker(t, o.Service, o.scope)
		o.Keys = &workerKeys{before: func() { o.patch(`{"filter":{"/team":"beta"}}`) }}
		o.run()
		delivered(o, id)
	})
	t.Run("another connection", func(t *testing.T) {
		for name, change := range map[string]func(*Binding){
			"key":         func(b *Binding) { b.SecretRef = "other" },
			"owner":       func(b *Binding) { b.Owner = "other" },
			"destination": func(b *Binding) { b.Destination = "https://other.example/run" },
		} {
			o := newOutage(t, time.Minute)
			fail(o)
			o.patch(`{"enabled":false}`)
			o.Service.Resolver = workerChangedResolver{base: o.Service.Resolver, change: change}
			o.patch(`{"enabled":true}`)
			o.run()
			if row := o.page().Items; len(row) != 1 || row[0].Status != "rejected" || len(o.sent) != len(quickAttempts) {
				t.Fatalf("%s: receipt=%+v sent=%v", name, row, o.sent)
			}
		}
	})
}

func TestTriggerNewEventGoesBeforeThoseThatWait(t *testing.T) {
	o := newOutage(t, time.Hour)
	if err := o.Service.Update(context.Background(), o.scope.Org, func(state *State) error {
		for i := range 20 {
			id := fmt.Sprintf("job-%d", i)
			state.Jobs[id] = Job{ID: id, Org: o.scope.Org, SubscriptionID: o.sub.ID, Attempts: 5, StartedAt: o.start.Add(-time.Hour), DueAt: o.start.Add(-time.Minute), Deadline: o.start.Add(time.Hour)}
		}
		return nil
	}); err != nil {
		t.Fatal(err)
	}
	id := enqueueWorker(t, o.Service, o.scope)
	if job, ok, err := o.claim(context.Background(), o.scope.Org); err != nil || !ok || job.ID != id {
		t.Fatalf("claimed %q, want the new event: %v", job.ID, err)
	}
}

// A worker that dies in every attempt neither loses the event nor sends it
// again and again.
func TestTriggerCrashedAttemptsKeepTheSchedule(t *testing.T) {
	o := newOutage(t, 0)
	enqueueWorker(t, o.Service, o.scope)
	// Every worker dies right after it has taken the event.
	var at []time.Duration
	for len(at) < maxAttempts && o.now.Before(o.start.Add(deliveryWindow+deliveryGrace)) {
		if _, ok, err := o.claim(context.Background(), o.scope.Org); err != nil {
			t.Fatal(err)
		} else if ok {
			at = append(at, o.now.Sub(o.start))
		}
		*o.now = o.now.Add(20 * time.Second)
	}
	later := at[len(quickAttempts) : len(quickAttempts)+len(laterAttempts)]
	if !slices.Equal(later, laterAttempts) || len(at) != maxAttempts {
		t.Fatalf("attempts at %v", at)
	}
	// Then it is over, although the day is not.
	workerStep(t, o.Worker, o.scope.Org, true)
	if row := o.page().Items; len(row) != 1 || row[0].Error != "delivery_expired" || len(o.sent) != 0 || !o.now.Before(o.start.Add(deliveryWindow+deliveryGrace)) {
		t.Fatalf("receipt=%+v sent=%d", row, len(o.sent))
	}
}

// The snapshot of a full queue still takes the lease, the reason and the
// receipt of every event in it, so that it can be worked off.
func TestTriggerFullQueueCanBeWorkedOff(t *testing.T) {
	o := newOutage(t, 0)
	update := func(apply func(*State)) error {
		return o.Service.Update(context.Background(), o.scope.Org, func(state *State) error {
			apply(state)
			return nil
		})
	}
	filler := Job{ID: "job-0", Org: "org-a", SubscriptionID: "another", Attempts: 4, DueAt: o.start, Deadline: o.start.Add(time.Hour)}
	if err := update(func(state *State) {
		for i := range maxWaitingEvents - 1 {
			job := filler
			job.ID = fmt.Sprintf("job-%d", i)
			state.Jobs[job.ID] = job
		}
	}); err != nil {
		t.Fatal(err)
	}
	filler.Sealed = strings.Repeat("x", acceptStateBytes-len(o.store.rows[o.scope.Org])-2000)
	if err := update(func(state *State) { state.Jobs[filler.ID] = filler }); err != nil {
		t.Fatal(err)
	}
	if _, _, err := o.Service.Accept(context.Background(), fixtureEndpoint(o.scope), fixtureVerified("evt-last", `{"text":"y"}`)); err != nil {
		t.Fatalf("the last event that fits: %v", err)
	}
	if err := update(func(state *State) {
		for id, job := range state.Jobs {
			job.Lease, job.LastError = strings.Repeat("l", 26), strings.Repeat("e", 64)
			state.Jobs[id] = job
		}
	}); err != nil {
		t.Fatalf("a full queue is stuck: %v", err)
	}
}
