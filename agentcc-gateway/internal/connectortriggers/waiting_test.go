package connectortriggers

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"maps"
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
	// onPut runs once, before the first body is written.
	onPut func()
}

func (m *bodyMemory) PutBody(_ context.Context, org, id, sealed string, ttl time.Duration) error {
	if m.fail || ttl <= 0 {
		return errors.New("synthetic body failure")
	}
	if run := m.onPut; run != nil {
		m.onPut = nil
		run()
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
	// fails names events that the receiver answers 503 all the same.
	fails map[string]bool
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
		if now.Before(o.back) || o.fails[r.Header.Get("X-Omega-Event-Id")] {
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
		// A step that only ends events whose time is over has made no attempt.
		if _, err := o.Step(context.Background(), o.scope.Org); err != nil {
			o.t.Fatal(err)
		}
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
	t.Run("trigger deleted during an attempt", func(t *testing.T) {
		o := newOutage(t, time.Hour)
		accept(o)
		o.Keys = &workerKeys{before: func() {
			if o.now.Sub(o.start) == quickAttempts[len(quickAttempts)-1] {
				if err := o.Service.Delete(context.Background(), o.scope, o.sub.ID); err != nil {
					t.Error(err)
				}
			}
		}}
		for _, after := range quickAttempts {
			*o.now = o.start.Add(after)
			_, _ = o.Step(context.Background(), o.scope.Org)
		}
		if len(o.state().Jobs) != 0 || len(o.store.bodies) != 0 {
			t.Fatalf("jobs=%d bodies=%d", len(o.state().Jobs), len(o.store.bodies))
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

// queued puts events of a trigger into the queue that have waited for a while,
// and returns their ids, the oldest first. The next attempt is at due.
func (o *outage) queued(trigger string, count, bytes int, due time.Time) []string {
	o.t.Helper()
	ids := make([]string, count)
	if err := o.Service.Update(context.Background(), o.scope.Org, func(state *State) error {
		for i := range count {
			id := fmt.Sprintf("%s-%d", trigger, i)
			payload, _ := json.Marshal(jobPayload{o.scope.Org, trigger, id, []byte(`{}`)})
			o.store.bodies[o.scope.Org+"/"+id], _ = o.Service.Codec.Seal(triggerStatePurpose, payload, deliveryWindow+deliveryGrace+sealGrace)
			state.Jobs[id] = Job{ID: id, Org: o.scope.Org, SubscriptionID: trigger, Agent: o.scope.Agent, Version: state.Subscriptions[trigger].Version, Attempts: 4, Waits: true, BodyBytes: bytes,
				StartedAt: o.start.Add(time.Duration(i) * time.Millisecond), DueAt: due, Deadline: o.start.Add(deliveryWindow + deliveryGrace)}
			ids[i] = id
		}
		return nil
	}); err != nil {
		o.t.Fatal(err)
	}
	return ids
}

// fresh puts new events of a trigger into the queue that are not sent yet.
func (o *outage) fresh(trigger string, count int) {
	o.t.Helper()
	if err := o.Service.Update(context.Background(), o.scope.Org, func(state *State) error {
		for i := range count {
			id := fmt.Sprintf("fresh-%s-%d", trigger, i)
			state.Jobs[id] = Job{ID: id, Org: o.scope.Org, SubscriptionID: trigger, Sealed: "x", StartedAt: *o.now, DueAt: *o.now, Deadline: o.now.Add(deliveryWindow)}
		}
		return nil
	}); err != nil {
		o.t.Fatal(err)
	}
}
func (o *outage) accept(id, body string) error {
	_, _, err := o.Service.Accept(context.Background(), fixtureEndpoint(o.scope), fixtureVerified(id, body))
	return err
}

// mustAccept takes an event for one trigger and returns the id of its delivery.
func (o *outage) mustAccept(id, body string) string {
	o.t.Helper()
	ids, _, err := o.Service.Accept(context.Background(), fixtureEndpoint(o.scope), fixtureVerified(id, body))
	if err != nil || len(ids) != 1 {
		o.t.Fatalf("event %s at %v: %v %v", id, o.now.Sub(o.start), ids, err)
	}
	return ids[0]
}

// quick makes the quick attempts of the events that are due from now on.
func (o *outage) quick() {
	o.t.Helper()
	from := *o.now
	for _, after := range quickAttempts {
		*o.now = from.Add(after)
		for {
			worked, err := o.Step(context.Background(), o.scope.Org)
			if err != nil {
				o.t.Fatal(err)
			}
			if !worked {
				break
			}
		}
	}
}
func (o *outage) pageOf(id string) DeliveryPage {
	o.t.Helper()
	page, err := o.Service.Deliveries(context.Background(), o.scope, id, "", 0)
	if err != nil {
		o.t.Fatal(err)
	}
	return page
}
func (o *outage) switched(id string, on bool) {
	o.t.Helper()
	if err := o.Service.Update(context.Background(), o.scope.Org, func(state *State) error {
		row := state.Subscriptions[id]
		row.DTO.Enabled = on
		state.Subscriptions[id] = row
		return nil
	}); err != nil {
		o.t.Fatal(err)
	}
}

func TestTriggerQueueHasLimits(t *testing.T) {
	event := `{"text":"` + strings.Repeat("y", 3000) + `"}`
	for name, fill := range map[string]func(*outage){
		"new events":   func(o *outage) { o.queued(o.sub.ID, 1, 1, o.start); o.fresh("another", maxNewEvents) },
		"all events":   func(o *outage) { o.queued(o.sub.ID, 1, 1, o.start); o.queued("another", maxKeptEvents-1, 1, o.start) },
		"bytes of all": func(o *outage) { o.queued(o.sub.ID, 1, 1, o.start); o.queued("another", 1, maxKeptBytes, o.start) },
		"snapshot": func(o *outage) {
			if err := o.Service.Update(context.Background(), o.scope.Org, func(state *State) error {
				state.Jobs["job-0"] = Job{ID: "job-0", Org: o.scope.Org, SubscriptionID: "another", Sealed: strings.Repeat("x", acceptStateBytes-2000), StartedAt: o.start, DueAt: o.start, Deadline: o.start.Add(time.Hour)}
				return nil
			}); err != nil {
				o.t.Fatal(err)
			}
		},
	} {
		t.Run(name, func(t *testing.T) {
			o := newOutage(t, 0)
			fill(o)
			waits := o.page().WaitingCount
			subscriptionError(t, o.accept("evt-over", event), 503, "trigger_queue_full")
			page := o.page()
			if page.TurnedAway == nil || !page.TurnedAway.FirstAt.Equal(o.start) || !page.TurnedAway.LastAt.Equal(o.start) || page.WaitingCount != waits {
				t.Fatalf("page=%+v", page)
			}
			// Noted twice a minute at most, whatever arrives.
			before := string(o.store.rows[o.scope.Org])
			*o.now = o.start.Add(turnedAwayEvery / 2)
			subscriptionError(t, o.accept("evt-over-2", event), 503, "trigger_queue_full")
			if before != string(o.store.rows[o.scope.Org]) {
				t.Fatal("an event that is turned away rewrites the snapshot")
			}
			// A full queue is worked off, and the event is taken when it is sent again.
			for o.accept("evt-over", event) != nil {
				job, ok, err := o.claim(context.Background(), o.scope.Org)
				if err != nil || !ok {
					t.Fatalf("a full queue is stuck: %v", err)
				}
				if err := o.Service.Complete(context.Background(), o.scope.Org, job.ID, job.Lease, Delivery{Status: "delivered"}); err != nil {
					t.Fatal(err)
				}
			}
			// The note goes with the receipts.
			*o.now = o.start.Add(receiptRetention + time.Hour)
			if page := o.page(); page.TurnedAway != nil {
				t.Fatalf("old note=%+v", page.TurnedAway)
			}
		})
	}
}

// New events do not wait for those that wait: neither the ones of the same
// trigger, once its receiver is back, nor the ones of the others.
func TestTriggerWaitingEventsKeepNoNewOnesOut(t *testing.T) {
	const fails, works = `{"team":"alpha"}`, `{"team":"beta"}`
	t.Run("the receiver is still away", func(t *testing.T) {
		o := newOutage(t, 86*time.Minute)
		o.queued(o.sub.ID, ownWaitingEvents, 1, o.start.Add(2*time.Hour))
		// A new event is tried as before, and has no place to wait.
		*o.now = o.start.Add(80 * time.Minute)
		lost := o.mustAccept("away", fails)
		o.quick()
		if page := o.page(); len(o.sent) != len(quickAttempts) || page.WaitingCount != ownWaitingEvents || page.TurnedAway != nil || len(page.Items) != 1 ||
			page.Items[0].ID != lost || page.Items[0].Status != "failed" || page.Items[0].Error != "receiver_unavailable" || page.Items[0].Attempts != len(quickAttempts) || o.store.bodies[o.scope.Org+"/"+lost] != "" {
			t.Fatalf("sent=%d page=%+v", len(o.sent), page)
		}
	})
	t.Run("the receiver is back", func(t *testing.T) {
		o := newOutage(t, 86*time.Minute)
		waiting := o.queued(o.sub.ID, ownWaitingEvents, 1, o.start.Add(2*time.Hour))
		// Every new event is taken and delivered at once.
		for i := range 30 {
			*o.now = o.back.Add(time.Duration(i) * time.Minute)
			id := o.mustAccept(fmt.Sprintf("back-%d", i), fails)
			workerStep(t, o.Worker, o.scope.Org, true)
			if o.sent[len(o.sent)-1] != id {
				t.Fatalf("event %d is not sent first", i)
			}
			if i > 0 {
				continue
			}
			// The first one shows that the receiver is back, so the others follow,
			// the oldest first, and do not wait for their next hour.
			for range waiting {
				workerStep(t, o.Worker, o.scope.Org, true)
			}
			if !slices.Equal(o.sent[1:], waiting) || o.page().WaitingCount != 0 || len(o.store.bodies) != 0 {
				t.Fatalf("sent=%d, %d still wait", len(o.sent), o.page().WaitingCount)
			}
		}
	})
	t.Run("four triggers of an agent that is broken", func(t *testing.T) {
		o := newOutage(t, 1000*time.Hour)
		o.patch(`{"filter":{"/team":"alpha"}}`)
		broken := []Subscription{o.sub}
		for range 3 {
			broken = append(broken, createSubscription(t, o.Service, o.scope, `{"/team":"alpha"}`))
		}
		for _, sub := range broken {
			o.queued(sub.ID, (maxWaitingEvents-firstWaitingEvents)/len(broken), 1, o.start.Add(time.Hour))
		}
		good := createSubscription(t, o.Service, o.scope, `{"/team":"beta"}`)
		o.back = o.start
		for i := range 10 {
			*o.now = o.start.Add(time.Duration(i) * time.Minute)
			for j := range 3 {
				o.mustAccept(fmt.Sprintf("works-%d-%d", i, j), works)
			}
			for range 3 {
				workerStep(t, o.Worker, o.scope.Org, true)
			}
			workerStep(t, o.Worker, o.scope.Org, false) // Another trigger's success says nothing of theirs.
		}
		if page := o.pageOf(good.ID); len(page.Items) != 30 || page.WaitingCount != 0 || page.TurnedAway != nil {
			t.Fatalf("%d of 30 delivered: %+v", len(page.Items), page.TurnedAway)
		}
	})
	t.Run("many at once", func(t *testing.T) {
		o := newOutage(t, 0)
		const events = 400
		for tick := range 4 * 60 * 4 { // Four times a second the worker sends one.
			for i := range 5 { // 20 a second come in.
				if id := tick*5 + i; id < events {
					*o.now = o.start.Add(time.Duration(id) * 50 * time.Millisecond)
					o.mustAccept(fmt.Sprintf("many-%d", id), fails)
				}
			}
			*o.now = o.start.Add(time.Duration(tick+1) * 250 * time.Millisecond)
			if worked, err := o.Step(context.Background(), o.scope.Org); err != nil {
				t.Fatal(err)
			} else if !worked {
				break
			}
		}
		if state := o.state(); len(o.sent) != events || len(state.Jobs) != 0 || len(state.Receipts[o.sub.ID]) != events || state.TurnedAway != nil {
			t.Fatalf("%d of %d sent, %d left", len(o.sent), events, len(state.Jobs))
		}
	})
	t.Run("one event for both", func(t *testing.T) {
		o := newOutage(t, 1000*time.Hour)
		o.patch(`{"filter":{"/team":"alpha"}}`)
		o.queued(o.sub.ID, ownWaitingEvents, 1, o.start.Add(time.Hour))
		all := createSubscription(t, o.Service, o.scope, "")
		for range 2 { // Sent again it does not run twice.
			if err := o.accept("evt-both", fails); err != nil {
				t.Fatal(err)
			}
		}
		if a, b := o.page(), o.pageOf(all.ID); a.WaitingCount != ownWaitingEvents+1 || b.WaitingCount != 1 {
			t.Fatalf("%d and %d wait", a.WaitingCount, b.WaitingCount)
		}
		// Taken for all its triggers or for none, so that the sender knows.
		o.fresh("another", maxNewEvents-3)
		subscriptionError(t, o.accept("evt-both-2", fails), 503, "trigger_queue_full")
		if a, b := o.page(), o.pageOf(all.ID); a.WaitingCount != ownWaitingEvents+1 || b.WaitingCount != 1 || a.TurnedAway == nil || b.TurnedAway == nil {
			t.Fatalf("%d and %d wait", a.WaitingCount, b.WaitingCount)
		}
	})
	t.Run("all places taken, and nearly as many new ones as can be", func(t *testing.T) {
		o := newOutage(t, 0)
		o.queued(o.sub.ID, 1, 1, o.start.Add(time.Hour))
		o.queued("another", maxWaitingEvents-firstWaitingEvents, 1, o.start.Add(time.Hour))
		o.fresh("a third", maxNewEvents-1)
		o.mustAccept("evt-last", `{"text":"hello"}`)
	})
	t.Run("a trigger with nothing waiting always finds room", func(t *testing.T) {
		o := newOutage(t, 0)
		o.fresh("another", maxNewEvents)
		o.queued("more", maxKeptEvents-maxNewEvents, maxKeptBytes/maxNewEvents, o.start)
		o.mustAccept("works-first", works)
		subscriptionError(t, o.accept("works-second", works), 503, "trigger_queue_full")
		if page := o.page(); page.WaitingCount != 1 || page.TurnedAway == nil {
			t.Fatalf("page=%+v", page)
		}
	})
	t.Run("a trigger that is switched off", func(t *testing.T) {
		o := newOutage(t, 0)
		off := createSubscription(t, o.Service, o.scope, `{"/count":1}`)
		o.queued(o.sub.ID, 1, 1, o.start)
		o.fresh(off.ID, maxNewEvents)
		subscriptionError(t, o.accept("works", works), 503, "trigger_queue_full")
		o.switched(off.ID, false)
		o.mustAccept("works", works)
		// Its events stay as they are until it is on again, or their day is over.
		*o.now = o.start.Add(time.Hour)
		for range 3 {
			if _, err := o.Step(context.Background(), o.scope.Org); err != nil {
				t.Fatal(err)
			}
		}
		if page := o.pageOf(off.ID); page.WaitingCount != maxNewEvents || len(page.Items) != 0 {
			t.Fatalf("%d wait, given up: %d", page.WaitingCount, len(page.Items))
		}
	})
}

// A trigger that is flooded with large events fills the snapshot. Once it is
// switched off, the triggers that work take every event again.
func TestTriggerSwitchedOffLeavesTheSnapshot(t *testing.T) {
	large := func(team string, size int) string {
		return `{"team":"` + team + `","text":"` + strings.Repeat("x", size) + `"}`
	}
	// flooded has a trigger whose receiver is away, with as many new events as
	// fit, and one that works.
	flooded := func(t *testing.T) (o *outage, good Subscription, kept int) {
		o = newOutage(t, 1000*time.Hour)
		o.patch(`{"filter":{"/team":"alpha"}}`)
		good = createSubscription(t, o.Service, o.scope, `{"/team":"beta"}`)
		for o.accept(fmt.Sprintf("flood-%d", kept), large("alpha", 100_000)) == nil {
			kept++
		}
		if kept < 100 || len(o.store.rows[o.scope.Org]) < acceptStateBytes-200_000 {
			t.Fatalf("%d events, %d bytes", kept, len(o.store.rows[o.scope.Org]))
		}
		subscriptionError(t, o.accept("before", large("beta", 150_000)), 503, "trigger_queue_full")
		return o, good, kept
	}
	// takes accepts and delivers events of the trigger that works.
	takes := func(o *outage, good Subscription, name string) {
		o.t.Helper()
		before := len(o.pageOf(good.ID).Items)
		for i := range 3 {
			o.mustAccept(fmt.Sprintf("%s-%d", name, i), large("beta", 150_000))
		}
		o.back = *o.now
		for range 3 {
			workerStep(o.t, o.Worker, o.scope.Org, true)
		}
		if n := len(o.pageOf(good.ID).Items) - before; n != 3 {
			o.t.Fatalf("%s: %d of 3 delivered", name, n)
		}
	}
	t.Run("for the whole day", func(t *testing.T) {
		o, good, kept := flooded(t)
		o.patch(`{"enabled":false}`)
		if size := len(o.store.rows[o.scope.Org]); size > 200_000 || len(o.store.bodies) != kept {
			t.Fatalf("%d bytes are left, %d of %d bodies moved", size, len(o.store.bodies), kept)
		}
		for _, after := range []time.Duration{0, time.Minute, 5 * time.Minute, 30 * time.Minute, time.Hour, 6 * time.Hour, 12 * time.Hour, 23 * time.Hour} {
			*o.now = o.start.Add(after)
			takes(o, good, after.String())
		}
		if page := o.page(); page.WaitingCount != kept || len(page.Items) != 0 || page.TurnedAway == nil || o.pageOf(good.ID).WaitingCount != 0 {
			t.Fatalf("%d of %d wait, %d given up", page.WaitingCount, kept, len(page.Items))
		}
		// Their day is over: all of them end in one step, which also sends the new
		// event of the trigger that works. Nothing is left but the receipts.
		*o.now = o.start.Add(deliveryWindow + deliveryGrace)
		id := o.mustAccept("next-day", large("beta", 1_000))
		workerStep(t, o.Worker, o.scope.Org, true)
		if items := o.pageOf(good.ID).Items; items[0].ID != id || items[0].Status != "delivered" {
			t.Fatalf("the new event waited: %+v", items[0])
		}
		state := o.state()
		if len(state.Jobs) != 0 || len(o.store.bodies) != 0 || len(state.Receipts[o.sub.ID]) != kept {
			t.Fatalf("%d wait, %d bodies, %d receipts of %d", len(state.Jobs), len(o.store.bodies), len(state.Receipts[o.sub.ID]), kept)
		}
		for _, row := range state.Receipts[o.sub.ID] {
			if row.Status != "failed" || row.Error != "delivery_expired" || row.Attempts != 0 {
				t.Fatalf("receipt=%+v", row)
			}
		}
	})
	t.Run("and goes on when it is on again", func(t *testing.T) {
		o, good, kept := flooded(t)
		o.patch(`{"enabled":false}`)
		*o.now = o.start.Add(time.Hour)
		takes(o, good, "meanwhile")
		sent := len(o.sent)
		o.patch(`{"enabled":true}`)
		o.run()
		state := o.state()
		var delivered, failed int
		for _, row := range state.Receipts[o.sub.ID] {
			if row.Status == "delivered" {
				delivered++
			} else if failed++; row.Error != "delivery_expired" {
				t.Fatalf("receipt=%+v", row)
			}
		}
		// As many as there are places for; the others are given up, as ever.
		if places := ownWaitingBytes / 134_000; delivered < places-5 || delivered+failed != kept || len(o.sent)-sent != delivered || len(o.store.bodies) != 0 {
			t.Fatalf("%d delivered, %d given up of %d; %d bodies left", delivered, failed, kept, len(o.store.bodies))
		}
	})
	t.Run("the store refused the bodies then", func(t *testing.T) {
		o, good, kept := flooded(t)
		o.store.fail = true
		o.patch(`{"enabled":false}`)
		subscriptionError(t, o.accept("still-full", large("beta", 150_000)), 503, "trigger_queue_full")
		workerStep(t, o.Worker, o.scope.Org, false)
		if page := o.page(); page.WaitingCount != kept || page.Items != nil && len(page.Items) != 0 {
			t.Fatalf("%d of %d are left", page.WaitingCount, kept)
		}
		// The worker makes up for it.
		o.store.fail = false
		workerStep(t, o.Worker, o.scope.Org, false)
		takes(o, good, "after")
		if len(o.store.bodies) != kept {
			t.Fatalf("%d of %d bodies moved", len(o.store.bodies), kept)
		}
	})
	t.Run("deleted at the same moment", func(t *testing.T) {
		o, _, _ := flooded(t)
		o.store.onPut = func() {
			if err := o.Service.Delete(context.Background(), o.scope, o.sub.ID); err != nil {
				t.Error(err)
			}
		}
		o.patch(`{"enabled":false}`)
		if len(o.state().Jobs) != 0 || len(o.store.bodies) != 0 {
			t.Fatalf("%d events and %d bodies are left", len(o.state().Jobs), len(o.store.bodies))
		}
	})
	// In the last quick attempt the worker moves the body as well.
	for name, last := range map[string]int{"during the first attempt": 0, "during the last quick attempt": len(quickAttempts) - 1} {
		t.Run(name, func(t *testing.T) {
			o := newOutage(t, time.Hour)
			id := o.mustAccept("evt", large("alpha", 100_000))
			off := false
			o.Keys = &workerKeys{before: func() {
				if !off && o.now.Sub(o.start) == quickAttempts[last] {
					off = true
					o.patch(`{"enabled":false}`)
				}
			}}
			for _, after := range quickAttempts[:last+1] {
				*o.now = o.start.Add(after)
				workerStep(t, o.Worker, o.scope.Org, true)
			}
			if job := o.state().Jobs[id]; job.Sealed != "" || job.bodyBytes() < 100_000 || o.store.bodies[o.scope.Org+"/"+id] == "" || len(o.sent) != last {
				t.Fatalf("job=%+v, %d bodies, %d sent", job, len(o.store.bodies), len(o.sent))
			}
			o.patch(`{"enabled":true}`)
			o.back = o.start
			o.run()
			if row := o.page().Items; len(row) != 1 || row[0].Status != "delivered" || len(o.store.bodies) != 0 {
				t.Fatalf("receipt=%+v bodies=%d", row, len(o.store.bodies))
			}
		})
	}
}

// A receiver that takes the call and does not answer uses up the ten seconds of
// each attempt. Its events do not get the attempt after which their bodies left
// the snapshot, so these have to leave it before.
func TestTriggerSlowReceiverKeepsNoNewOnesOut(t *testing.T) {
	o := newOutage(t, 0)
	o.patch(`{"filter":{"/count":0}}`)
	slow := []Subscription{o.sub, createSubscription(t, o.Service, o.scope, `{"/count":1}`)}
	good := createSubscription(t, o.Service, o.scope, `{"/count":2}`)
	hangs := true
	o.Sender = &Sender{client: &http.Client{Transport: triggerTransport(func(r *http.Request) (*http.Response, error) {
		body, _ := io.ReadAll(r.Body)
		if hangs && !strings.Contains(string(body), `"count":2`) {
			*o.now = o.now.Add(10 * time.Second)
			return nil, context.DeadlineExceeded
		}
		return &http.Response{StatusCode: 202, Body: io.NopCloser(strings.NewReader(`{"runId":"run-1"}`)), Header: http.Header{}}, nil
	})}}
	accept := func(n, trigger int) {
		if err := o.accept(fmt.Sprintf("%d-%d", trigger, n), fmt.Sprintf(`{"count":%d,"text":"%s"}`, trigger, strings.Repeat("x", 250_000))); err != nil {
			t.Fatalf("after %v: %v, the snapshot has %d bytes", o.now.Sub(o.start), err, len(o.store.rows[o.scope.Org]))
		}
	}
	// Every 15 seconds one for a receiver that hangs, every minute one for the
	// other. What comes in during an attempt is taken after it.
	largest, sent := 0, 0
	for n, next := 0, o.start; o.now.Sub(o.start) < 20*time.Minute; {
		for ; !next.After(*o.now); n, next = n+1, next.Add(15*time.Second) {
			accept(n, n%2)
			if n%4 == 0 {
				accept(n, 2)
				sent++
			}
		}
		largest = max(largest, len(o.store.rows[o.scope.Org]))
		if worked, err := o.Step(context.Background(), o.scope.Org); err != nil {
			t.Fatal(err)
		} else if !worked {
			*o.now = o.now.Add(time.Second)
		}
	}
	workerStep(t, o.Worker, o.scope.Org, true)
	if page := o.pageOf(good.ID); len(page.Items)+page.WaitingCount != sent || page.WaitingCount > 1 {
		t.Fatalf("%d of %d events of the working trigger are delivered, %d wait", len(page.Items), sent, page.WaitingCount)
	}
	// The bodies of two minutes, and not of all that wait.
	waiting := 0
	for _, sub := range slow {
		page := o.pageOf(sub.ID)
		if waiting += page.WaitingCount; page.TurnedAway != nil || page.WaitingCount < 20 {
			t.Fatalf("%d wait, turned away %+v", page.WaitingCount, page.TurnedAway)
		}
	}
	if largest > 5<<20 {
		t.Fatalf("the snapshot had %d bytes", largest)
	}
	// The receivers answer again: what waits is delivered.
	hangs = false
	o.run()
	delivered := 0
	for _, sub := range slow {
		for _, row := range o.state().Receipts[sub.ID] {
			if row.Status == "delivered" {
				delivered++
			}
		}
	}
	if delivered != waiting || len(o.store.bodies) != 0 {
		t.Fatalf("%d of %d delivered, %d bodies left", delivered, waiting, len(o.store.bodies))
	}
}

// By number, too: events of switched-off triggers do not count for the others,
// and have a bound of their own.
func TestTriggerSwitchedOffDoesNotCount(t *testing.T) {
	o := newOutage(t, 0)
	good := createSubscription(t, o.Service, o.scope, `{"/team":"beta"}`)
	o.patch(`{"filter":{"/team":"alpha"}}`)
	var off []Subscription
	for range 2 {
		off = append(off, createSubscription(t, o.Service, o.scope, `{"/count":1}`))
		o.fresh(off[len(off)-1].ID, maxNewEvents)
		o.switched(off[len(off)-1].ID, false)
	}
	sent := 0
	for hour := range 24 {
		*o.now = o.start.Add(time.Duration(hour) * time.Hour)
		burst := 10
		if hour == 1 {
			burst = 2 * firstWaitingEvents
		}
		for i := range burst {
			o.mustAccept(fmt.Sprintf("works-%d-%d", hour, i), `{"team":"beta"}`)
		}
		for range burst {
			workerStep(t, o.Worker, o.scope.Org, true)
		}
		sent += burst
	}
	if page := o.pageOf(good.ID); page.WaitingCount != 0 || page.TurnedAway != nil || len(o.sent) != sent {
		t.Fatalf("%d sent, page=%+v", len(o.sent), page.TurnedAway)
	}
	for _, sub := range off {
		if page := o.pageOf(sub.ID); page.WaitingCount != maxNewEvents || len(page.Items) != 0 {
			t.Fatalf("%d wait, %d given up", page.WaitingCount, len(page.Items))
		}
	}
	// More than are kept: the oldest go, but not one that is being sent.
	*o.now = o.start.Add(time.Hour)
	third := createSubscription(t, o.Service, o.scope, `{"/count":1}`)
	o.fresh(third.ID, 5)
	o.switched(third.ID, false)
	busy := "fresh-" + off[0].ID + "-0"
	if err := o.Service.Update(context.Background(), o.scope.Org, func(state *State) error {
		job := state.Jobs[busy]
		job.StartedAt, job.Lease, job.LeaseUntil = o.start.Add(-time.Hour), "lease", o.now.Add(time.Minute)
		state.Jobs[busy] = job
		return nil
	}); err != nil {
		t.Fatal(err)
	}
	workerStep(t, o.Worker, o.scope.Org, false)
	state := o.state()
	given := len(state.Receipts[off[0].ID]) + len(state.Receipts[off[1].ID])
	if _, ok := state.Jobs[busy]; !ok || given != 5 || len(state.Jobs) != maxKeptEvents || o.pageOf(third.ID).WaitingCount != 5 {
		t.Fatalf("%d given up, %d kept, busy one kept: %v", given, len(state.Jobs), ok)
	}
	if len(o.store.bodies) != maxKeptEvents {
		t.Fatalf("%d bodies for %d events", len(o.store.bodies), maxKeptEvents)
	}
}

// The places to wait are given out when the quick attempts are over.
func TestTriggerWaitingHasPlaces(t *testing.T) {
	const shared = maxWaitingEvents - firstWaitingEvents
	for name, tc := range map[string]struct {
		fill  func(o *outage, other string)
		waits bool
	}{
		"the last of its own":      {func(o *outage, _ string) { o.queued(o.sub.ID, ownWaitingEvents-1, 1, o.back) }, true},
		"none of its own left":     {func(o *outage, _ string) { o.queued(o.sub.ID, ownWaitingEvents, 1, o.back) }, false},
		"no bytes of its own left": {func(o *outage, _ string) { o.queued(o.sub.ID, 1, ownWaitingBytes, o.back) }, false},
		"the last shared one":      {func(o *outage, other string) { o.queued(o.sub.ID, 1, 1, o.back); o.queued(other, shared-2, 1, o.back) }, true},
		"no shared one left":       {func(o *outage, other string) { o.queued(o.sub.ID, 1, 1, o.back); o.queued(other, shared-1, 1, o.back) }, false},
		"no shared bytes left": {func(o *outage, other string) {
			o.queued(o.sub.ID, 1, 1, o.back)
			o.queued(other, 1, maxWaitingBytes, o.back)
		}, false},
		"the first of its own": {func(o *outage, other string) { o.queued(other, shared, maxWaitingBytes/shared+1, o.back) }, true},
		"new ones of its own": {func(o *outage, _ string) {
			was := *o.now
			*o.now = o.back
			o.fresh(o.sub.ID, ownWaitingEvents)
			*o.now = was
		}, true},
		"others that are switched off": {func(o *outage, other string) {
			o.queued(o.sub.ID, 1, 1, o.back)
			o.queued(other, shared, 1, o.back)
			o.switched(other, false)
		}, true},
	} {
		t.Run(name, func(t *testing.T) {
			o := newOutage(t, 50*time.Hour)
			other := createSubscription(t, o.Service, o.scope, `{"/count":1}`).ID
			*o.now = o.start.Add(-time.Second)
			id := o.mustAccept("evt-new", `{}`)
			tc.fill(o, other)
			for i, after := range quickAttempts {
				*o.now = o.start.Add(after - time.Second)
				job, ok, err := o.claim(context.Background(), o.scope.Org)
				if err != nil || !ok || job.ID != id || job.Attempts != i+1 {
					t.Fatalf("attempt %d: %+v %v", i+1, job, err)
				}
				due, ok := job.next(*o.now)
				if !ok {
					t.Fatal("no next attempt")
				}
				err = o.Service.wait(context.Background(), job, due, "receiver_unavailable")
				if last := i == len(quickAttempts)-1; (last && !tc.waits) != errors.Is(err, noPlace) {
					t.Fatalf("after attempt %d: %v", i+1, err)
				}
			}
			if job := o.state().Jobs[id]; job.Waits != tc.waits {
				t.Fatalf("job=%+v", job)
			}
		})
	}
	t.Run("those that wait keep their place", func(t *testing.T) {
		o := newOutage(t, 50*time.Hour)
		o.queued(o.sub.ID, ownWaitingEvents+1, 1, o.start)
		for range 3 {
			workerStep(t, o.Worker, o.scope.Org, true)
		}
		if page := o.page(); page.WaitingCount != ownWaitingEvents+1 || len(page.Items) != 0 {
			t.Fatalf("%d wait, given up: %+v", page.WaitingCount, page.Items)
		}
	})
}

// A slow receiver or a long queue can keep an event from its quick attempts.
// It is not new for ever, and does not keep new ones waiting.
func TestTriggerQuickAttemptsTakeTwoMinutes(t *testing.T) {
	o := newOutage(t, 0)
	for i := range ownWaitingEvents + 10 {
		*o.now = o.start.Add(time.Duration(i) * time.Millisecond)
		o.mustAccept(fmt.Sprintf("slow-%d", i), `{}`)
	}
	oldest := o.state().Jobs
	*o.now = o.start.Add(newFor - time.Millisecond)
	if job, ok, err := o.claim(context.Background(), o.scope.Org); err != nil || !ok || job.Waits || !job.StartedAt.Equal(o.start) {
		t.Fatalf("before: %+v %v", job, err)
	}
	*o.now = o.start.Add(newFor + time.Second)
	id := o.mustAccept("evt-new", `{}`)
	if job, ok, err := o.claim(context.Background(), o.scope.Org); err != nil || !ok || job.ID != id {
		t.Fatalf("the new event is behind %+v: %v", job, err)
	}
	state := o.state()
	waits := 0
	for _, job := range state.Jobs {
		if job.Waits {
			waits++
		}
	}
	// One is in its attempt, one is new, and nine found no place: the youngest.
	if waits != ownWaitingEvents || len(state.Jobs) != ownWaitingEvents+2 || len(state.Receipts[o.sub.ID]) != 9 {
		t.Fatalf("%d wait, %d are kept, %d given up", waits, len(state.Jobs), len(state.Receipts[o.sub.ID]))
	}
	for _, row := range state.Receipts[o.sub.ID] {
		if row.Status != "failed" || row.Error != "delivery_expired" || row.Attempts != 0 || oldest[row.ID].StartedAt.Before(o.start.Add((ownWaitingEvents+1)*time.Millisecond)) {
			t.Fatalf("receipt=%+v", row)
		}
	}
	// Those that wait go on by the clock, however few attempts they had.
	o.back = o.start.Add(time.Hour)
	workerStep(t, o.Worker, o.scope.Org, true)
	if due := o.state().Jobs[o.sent[0]]; due.Attempts != 1 || !due.DueAt.Equal(due.StartedAt.Add(5*time.Minute)) || due.Sealed != "" {
		t.Fatalf("job=%+v", due)
	}
}

// Also when nothing else is due at that moment.
func TestTriggerGivesUpALateEventWithoutAPlace(t *testing.T) {
	o := newOutage(t, time.Minute)
	o.queued(o.sub.ID, ownWaitingEvents, 1, o.start.Add(3*time.Hour))
	tried := o.mustAccept("tried", `{}`)
	workerStep(t, o.Worker, o.scope.Org, true)
	untried := o.mustAccept("untried", `{}`)
	*o.now = o.start.Add(newFor + time.Second)
	workerStep(t, o.Worker, o.scope.Org, false)
	page := o.page()
	if page.WaitingCount != ownWaitingEvents || len(page.Items) != 2 {
		t.Fatalf("page=%+v", page)
	}
	// The page says why the last attempt failed, if there was one.
	want := map[string]string{tried: "receiver_unavailable", untried: "delivery_expired"}
	for _, item := range page.Items {
		if item.Status != "failed" || item.Error != want[item.ID] {
			t.Fatalf("item=%+v want %v", item, want)
		}
	}
}

// One event that always fails is not sent again after every other one.
func TestTriggerSuccessBringsTheOthersForwardOnce(t *testing.T) {
	o := newOutage(t, 0)
	other := createSubscription(t, o.Service, o.scope, `{"/count":1}`)
	ids := o.queued(o.sub.ID, 3, 1, o.start.Add(3*time.Hour))
	o.queued(other.ID, 1, 1, o.start.Add(3*time.Hour))
	o.fails = map[string]bool{ids[0]: true}
	tries := func() (n int) {
		for _, id := range o.sent {
			if id == ids[0] {
				n++
			}
		}
		return n
	}
	for i := range 200 {
		*o.now = o.start.Add(2*time.Hour + time.Duration(i+1)*time.Minute)
		o.mustAccept(fmt.Sprintf("works-%d", i), `{}`)
		for {
			worked, err := o.Step(context.Background(), o.scope.Org)
			if err != nil {
				t.Fatal(err)
			}
			if !worked {
				break
			}
		}
		// Once forward before each hour, and once at the hour.
		want := 1 + 2*((i+1)/60)
		if i > 0 && (i+1)%60 == 0 {
			want--
		}
		if got := tries(); got != want {
			t.Fatalf("%v after the start it was sent %d times, want %d", o.now.Sub(o.start), got, want)
		}
	}
	if len(o.state().Jobs) != 1 || o.pageOf(other.ID).WaitingCount != 0 {
		t.Fatalf("%d left, %d of the other trigger", len(o.state().Jobs), o.pageOf(other.ID).WaitingCount)
	}
}

// Nor is it given up before its day is over.
func TestTriggerFailsForADayBesideSuccesses(t *testing.T) {
	o := newOutage(t, 0)
	id := o.queued(o.sub.ID, 1, 1, o.start.Add(time.Hour))[0]
	o.fails = map[string]bool{id: true}
	for after := 20 * time.Minute; after < deliveryWindow; after += 20 * time.Minute {
		*o.now = o.start.Add(after)
		o.mustAccept(fmt.Sprintf("works-%v", after), `{}`)
		for range 3 {
			if _, err := o.Step(context.Background(), o.scope.Org); err != nil {
				t.Fatal(err)
			}
		}
	}
	if job, ok := o.state().Jobs[id]; !ok || job.Attempts < 2*24 {
		t.Fatalf("given up early: %+v", job)
	}
	*o.now = o.start.Add(deliveryWindow)
	workerStep(t, o.Worker, o.scope.Org, true)
	if rows := o.page().Items; rows[0].ID != id || rows[0].Status != "failed" || rows[0].Error != "receiver_unavailable" {
		t.Fatalf("receipt=%+v", rows[0])
	}
}

// The receiver works, and refuses the event until somebody changes something.
func TestTriggerRefusedEventDoesNotWait(t *testing.T) {
	answer := `{"error":"dispatch_refused"}`
	o := newOutage(t, 0)
	o.Sender = &Sender{client: &http.Client{Transport: triggerTransport(func(r *http.Request) (*http.Response, error) {
		o.sent = append(o.sent, r.Header.Get("X-Omega-Event-Id"))
		return &http.Response{StatusCode: 503, Body: io.NopCloser(strings.NewReader(answer)), Header: http.Header{}}, nil
	})}}
	refused := func(id string, sent, attempts int) {
		t.Helper()
		page := o.page()
		if len(o.sent) != sent || page.WaitingCount != 0 || page.Items[0].ID != id || page.Items[0].Status != "failed" || page.Items[0].Error != "receiver_refused" || page.Items[0].Attempts != attempts {
			t.Fatalf("sent=%d page=%+v", len(o.sent), page)
		}
	}
	id := enqueueWorker(t, o.Service, o.scope)
	o.quick()
	refused(id, len(quickAttempts), len(quickAttempts))
	// One that has waited for its receiver is not kept either.
	*o.now = o.start.Add(time.Hour)
	waited := o.queued(o.sub.ID, 1, 1, *o.now)[0]
	workerStep(t, o.Worker, o.scope.Org, true)
	refused(waited, len(quickAttempts)+1, len(quickAttempts)+1)
	// Any other answer of that status is an outage.
	for _, answer = range []string{`{"error":"dispatch_unavailable"}`, `{"error":{"code":"dispatch_refused"}}`, `dispatch_refused`, ``} {
		if got := o.Sender.Send(context.Background(), "https://receiver.example/run", "sub", "evt", nil, make([]byte, 32), *o.now); got != (AttemptResult{Retry: true, Code: "receiver_unavailable"}) {
			t.Fatalf("%q: %+v", answer, got)
		}
	}
}

// The receipts of the last days are kept in the same snapshot as the queue.
func TestTriggerOldReceiptsMakeRoom(t *testing.T) {
	// fill keeps so many receipts that no event fits any more; every age is the same share of them,
	// and a hundred of them are of the same second.
	fill := func(o *outage, ages ...time.Duration) (other string) {
		other = createSubscription(o.t, o.Service, o.scope, `{"/count":1}`).ID
		if err := o.Service.Update(context.Background(), o.scope.Org, func(state *State) error {
			one, _ := json.Marshal(Delivery{ID: strings.Repeat("i", 26), At: o.start, Status: "delivered", RunID: "run-1"})
			for i := range (acceptStateBytes - 10_000) / (len(one) + 1) {
				id := []string{o.sub.ID, other}[i/2%2]
				state.Receipts[id] = append(state.Receipts[id], Delivery{ID: fmt.Sprintf("%026d", i), At: o.start.Add(-ages[i%len(ages)] - time.Duration(i/100)*time.Second), Status: "delivered", RunID: "run-1"})
			}
			return nil
		}); err != nil {
			o.t.Fatal(err)
		}
		return other
	}
	event := `{"text":"` + strings.Repeat("y", 20_000) + `"}`
	count := func(o *outage) map[time.Duration]int {
		ages := map[time.Duration]int{}
		for _, rows := range o.state().Receipts {
			for _, row := range rows {
				ages[o.start.Sub(row.At).Truncate(time.Hour)]++
			}
		}
		return ages
	}
	t.Run("the oldest go first, of every trigger", func(t *testing.T) {
		o := newOutage(t, 0)
		other := fill(o, 23*time.Hour, 6*24*time.Hour, 3*24*time.Hour, 5*24*time.Hour)
		before := count(o)
		if err := o.accept("evt-1", event); err != nil {
			t.Fatalf("old receipts keep a new event out: %v", err)
		}
		after := count(o)
		if gone := before[6*24*time.Hour] - after[6*24*time.Hour]; gone == 0 || after[6*24*time.Hour] == 0 || after[5*24*time.Hour] != before[5*24*time.Hour] || after[3*24*time.Hour] != before[3*24*time.Hour] || after[23*time.Hour] != before[23*time.Hour] {
			t.Fatalf("before %v, after %v", before, after)
		}
		if state := o.state(); len(state.Receipts[o.sub.ID]) == 0 || len(state.Receipts[other]) == 0 {
			t.Fatal("one trigger lost all")
		}
		// It makes room for more than this one event, and drops nothing for the next.
		if err := o.accept("evt-2", event); err != nil || !maps.Equal(count(o), after) {
			t.Fatalf("the next event: %v, left %v", err, count(o))
		}
	})
	t.Run("none of the last day", func(t *testing.T) {
		o := newOutage(t, 0)
		fill(o, 23*time.Hour, time.Hour)
		before := count(o)
		subscriptionError(t, o.accept("evt-1", event), 503, "trigger_queue_full")
		if after := count(o); after[23*time.Hour] != before[23*time.Hour] || after[time.Hour] != before[time.Hour] {
			t.Fatalf("before %v, after %v", before, after)
		}
		// As soon as they are a day old they go.
		*o.now = o.start.Add(time.Hour)
		if err := o.accept("evt-1", event); err != nil || count(o)[23*time.Hour] >= before[23*time.Hour] || count(o)[time.Hour] != before[time.Hour] {
			t.Fatalf("a day later: %v, left %v", err, count(o))
		}
	})
}

func TestTriggerReceiptSaysNoMoreThanItMust(t *testing.T) {
	o := newOutage(t, 0)
	*o.now = o.start.Add(123456789 * time.Nanosecond)
	enqueueWorker(t, o.Service, o.scope)
	workerStep(t, o.Worker, o.scope.Org, true)
	row := o.state().Receipts[o.sub.ID][0]
	raw, _ := json.Marshal(row)
	if want := fmt.Sprintf(`{"id":%q,"at":%q,"status":"delivered","runId":"run-1"}`, row.ID, o.start.Add(123*time.Millisecond).Format(time.RFC3339Nano)); string(raw) != want {
		t.Fatalf("receipt=%s, want %s", raw, want)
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
		workerStep(t, o.Worker, o.scope.Org, false)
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
		for i := range maxKeptEvents - 1 {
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
			job.Lease, job.LastError, job.Waits, job.BroughtForward = strings.Repeat("l", 26), strings.Repeat("e", 64), true, o.start.Add(time.Nanosecond)
			state.Jobs[id] = job
		}
	}); err != nil {
		t.Fatalf("a full queue is stuck: %v", err)
	}
}

// A gateway with other limits can have left more events than this one keeps.
func TestTriggerQueueOverItsLimitCanBeWorkedOff(t *testing.T) {
	o := newOutage(t, 0)
	o.queued("another", maxKeptEvents+firstWaitingEvents, 1, o.start)
	state := o.state()
	for _, id := range []string{"more-1", "more-2", "more-3"} {
		job := state.Jobs["another-0"]
		job.ID = id
		state.Jobs[id] = job
	}
	raw, err := json.Marshal(state)
	if err != nil {
		t.Fatal(err)
	}
	o.store.rows[o.scope.Org] = raw
	if err := o.Service.Update(context.Background(), o.scope.Org, func(state *State) error { delete(state.Jobs, "more-1"); return nil }); err != nil {
		t.Fatalf("one less: %v", err)
	}
	if err := o.Service.Update(context.Background(), o.scope.Org, func(state *State) error { state.Jobs["more-1"] = state.Jobs["more-2"]; return nil }); !errors.Is(err, queueFull) {
		t.Fatalf("one more: %v", err)
	}
	if n := len(o.state().Jobs); n != maxKeptEvents+firstWaitingEvents+2 {
		t.Fatalf("%d are kept", n)
	}
}
