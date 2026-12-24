package connectortriggers

import (
	"context"
	"encoding/json"
	"errors"
	"slices"
	"sort"
	"time"
)

// An accepted event is kept and sent again until the receiver takes it, or
// until the last attempt a day after it arrived. The sender of the event was
// answered 202 and does not send it again, so giving it up is final.
const (
	deliveryWindow = 24 * time.Hour
	// deliveryGrace lets a worker that is late still make the last attempt.
	deliveryGrace = 30 * time.Minute
	// testDeliveryWindow is short: somebody looks at the page for the answer.
	testDeliveryWindow = 120 * time.Second
	// sealGrace is how long a body stays readable after its job's deadline.
	sealGrace = time.Minute

	// The triggers of an organization share the places for this many waiting
	// events, with this many bytes of sealed bodies. An event that finds no
	// place is not accepted, so its sender knows that it has to send it again.
	maxWaitingEvents = 1000
	maxWaitingBytes  = 32 << 20
	// One trigger holds at most a quarter, so that one whose receiver is away
	// does not take the places of the others.
	ownWaitingEvents = maxWaitingEvents / 4
	ownWaitingBytes  = maxWaitingBytes / 4
	// These places are free for triggers that have nothing waiting. Those always
	// find one: an organization has no more triggers than this (see Create).
	firstWaitingEvents = maxTriggers
	// The events of a trigger that is switched off take no place of the others.
	// This bounds all that is kept, also when many triggers are switched off.
	maxKeptEvents = 2 * maxWaitingEvents
	maxKeptBytes  = 2 * maxWaitingBytes
	// acceptStateBytes leaves room in the snapshot for the leases, receipts
	// and reasons that later updates write: a full queue can always be worked off.
	acceptStateBytes = MaxStateBytes - 512<<10

	// receiptRetention is how long the page shows what became of an event. The
	// oldest receipts go earlier when the snapshot is full, but none that is
	// younger than receiptMinimum.
	receiptRetention = 7 * 24 * time.Hour
	receiptMinimum   = 24 * time.Hour
	receiptsDropped  = 256 << 10
	// turnedAwayEvery bounds the writes that note events turned away.
	turnedAwayEvery   = 30 * time.Second
	maxWaitingRows    = 50
	attemptsOfOneSlot = 4
)

// quickAttempts bridge a short fault; an event that is not delivered by then
// waits, at the times of laterAttempts, both counted from its arrival.
var (
	quickAttempts = []time.Duration{0, time.Second, 5 * time.Second, 30 * time.Second}
	laterAttempts = func() []time.Duration {
		at := []time.Duration{2 * time.Minute, 5 * time.Minute, 15 * time.Minute, 30 * time.Minute}
		for hour := time.Hour; hour <= deliveryWindow; hour += time.Hour {
			at = append(at, hour)
		}
		return at
	}()
	// maxAttempts ends a job whose worker dies at every attempt.
	maxAttempts = len(quickAttempts) + len(laterAttempts) + attemptsOfOneSlot
)

var queueFull = &Error{503, "trigger_queue_full"}

// NextAttempt calculates the next due time, not a durable retry reservation.
// Initial dispatch is at start; completed counts the attempts already made.
func NextAttempt(start time.Time, completed int, now time.Time) (time.Time, bool) {
	if completed < 1 {
		return time.Time{}, false
	}
	if completed < len(quickAttempts) {
		next := start.Add(quickAttempts[completed])
		if next.Before(now) {
			next = now
		}
		return next, true
	}
	// By the clock, not by the count: a worker that comes back late goes on
	// with the next slot and does not make up for the ones it missed.
	for _, after := range laterAttempts {
		if next := start.Add(after); next.After(now) {
			return next, true
		}
	}
	return time.Time{}, false
}

// next is the time of this job's next attempt, if it has one.
func (j Job) next(now time.Time) (time.Time, bool) {
	due, ok := NextAttempt(j.StartedAt, j.Attempts, now)
	return due, ok && due.Before(j.Deadline)
}

// waits reports whether the quick attempts are over.
func (j Job) waits() bool { return j.Attempts >= len(quickAttempts) }

func (j Job) bodyBytes() int {
	if j.Sealed == "" {
		return j.BodyBytes
	}
	return len(j.Sealed)
}

// BodyStore is optional. With it the body of an event that waits is kept
// beside the snapshot, which every worker reads several times a second.
type BodyStore interface {
	PutBody(ctx context.Context, org, id, sealed string, ttl time.Duration) error
	// GetBody returns "" and no error when there is no such body.
	GetBody(ctx context.Context, org, id string) (string, error)
	DeleteBodies(ctx context.Context, org string, ids ...string) error
}

func (s *Service) bodies() (BodyStore, bool) {
	store, ok := s.Store.(BodyStore)
	return store, ok
}

// sealedBody returns the job with its body, wherever that is kept.
func (s *Service) sealedBody(ctx context.Context, job Job) (Job, error) {
	if job.Sealed != "" {
		return job, nil
	}
	store, ok := s.bodies()
	if !ok {
		return job, nil
	}
	sealed, err := store.GetBody(ctx, job.Org, job.ID)
	job.Sealed = sealed
	return job, err
}

func (s *Service) forgetBodies(ctx context.Context, org string, ids ...string) {
	if store, ok := s.bodies(); ok && len(ids) > 0 {
		// Each body also has its own expiry; a failure here only delays it.
		_ = store.DeleteBodies(ctx, org, ids...)
	}
}

// wait gives the job back until due. The first time after the quick attempts
// its body leaves the snapshot. The body is written first: a committed job
// always has one, and one without a job expires.
func (s *Service) wait(ctx context.Context, job Job, due time.Time, reason string) error {
	moved, gone := false, false
	if store, ok := s.bodies(); ok && job.waits() && job.Sealed != "" {
		moved = store.PutBody(ctx, job.Org, job.ID, job.Sealed, job.Deadline.Add(sealGrace).Sub(s.now())) == nil
	}
	err := s.Update(ctx, job.Org, func(state *State) error {
		j, ok := state.Jobs[job.ID]
		gone = !ok
		if !ok || j.Lease != job.Lease || !s.now().Before(j.LeaseUntil) {
			return &Error{409, "lease_lost"}
		}
		j.DueAt, j.Lease, j.LeaseUntil, j.LastError = due, "", time.Time{}, reason
		if moved {
			j.BodyBytes, j.Sealed = len(j.Sealed), ""
		}
		state.Jobs[j.ID] = j
		return nil
	})
	if moved && gone {
		// The trigger was deleted during the attempt, and its bodies with it.
		s.forgetBodies(ctx, job.Org, job.ID)
	}
	return err
}

// hasRoom reports whether one more event of this size may wait for the trigger.
func (state *State) hasRoom(subscription string, size int) bool {
	type load struct{ events, bytes int }
	var own, shared, all load
	add := func(to *load, job Job) { to.events, to.bytes = to.events+1, to.bytes+job.bodyBytes() }
	for _, job := range state.Jobs {
		add(&all, job)
		if job.SubscriptionID == subscription {
			add(&own, job)
		}
		if r, ok := state.Subscriptions[job.SubscriptionID]; !ok || r.DTO.Enabled {
			add(&shared, job)
		}
	}
	fits := func(in load, events, bytes int) bool { return in.events < events && in.bytes+size <= bytes }
	return own.events == 0 || fits(own, ownWaitingEvents, ownWaitingBytes) &&
		fits(shared, maxWaitingEvents-firstWaitingEvents, maxWaitingBytes) && fits(all, maxKeptEvents, maxKeptBytes)
}

// dropReceipts forgets the oldest receipts of the organization, about this many
// bytes of them, and reports whether there was one old enough.
func (state *State) dropReceipts(now time.Time, size int) bool {
	cutoff := now.Add(-receiptMinimum)
	var old []Delivery
	for _, rows := range state.Receipts {
		for _, row := range rows {
			if !row.At.After(cutoff) {
				old = append(old, row)
			}
		}
	}
	if len(old) == 0 {
		return false
	}
	sort.Slice(old, func(i, j int) bool { return old[i].At.Before(old[j].At) })
	last := 0
	for ; last < len(old)-1 && size > 0; last++ {
		raw, _ := json.Marshal(old[last])
		size -= len(raw) + 1
	}
	for id, rows := range state.Receipts {
		state.Receipts[id] = slices.DeleteFunc(rows, func(row Delivery) bool { return !row.At.After(old[last].At) })
		if len(state.Receipts[id]) == 0 {
			delete(state.Receipts, id)
		}
	}
	return true
}

// TurnedAway says from when to when events of a trigger were not accepted
// because too many waited. Their senders may have sent them again, except when
// another trigger took the same event.
type TurnedAway struct {
	FirstAt time.Time `json:"firstAt"`
	LastAt  time.Time `json:"lastAt"`
}

// turnAway notes this for the subscriptions, and reports whether that changed
// anything.
func (state *State) turnAway(now time.Time, subscriptions []string) bool {
	changed := false
	for _, id := range subscriptions {
		row, seen := state.TurnedAway[id]
		if _, ok := state.Subscriptions[id]; !ok || (seen && now.Sub(row.LastAt) < turnedAwayEvery) {
			continue
		}
		if !seen {
			row.FirstAt = now
		}
		row.LastAt, changed = now, true
		if state.TurnedAway == nil {
			state.TurnedAway = map[string]TurnedAway{}
		}
		state.TurnedAway[id] = row
	}
	return changed
}

func isQueueFull(err error) bool {
	var e *Error
	return errors.As(err, &e) && e.Code == queueFull.Code
}

// WaitingDelivery is an accepted event that is not delivered yet.
type WaitingDelivery struct {
	ID         string    `json:"id"`
	ReceivedAt time.Time `json:"receivedAt"`
	Attempts   int       `json:"attempts"`
	// Error is why the last attempt failed, NextAttemptAt when the next one is.
	Error         string    `json:"error,omitempty"`
	NextAttemptAt time.Time `json:"nextAttemptAt"`
	// GivenUpAt is when it is given up if no attempt succeeds.
	GivenUpAt time.Time `json:"givenUpAt"`
}

// waiting lists the newest events of a subscription that wait, and counts all.
func (state *State) waiting(subscription string) ([]WaitingDelivery, int) {
	rows := []WaitingDelivery{}
	for _, job := range state.Jobs {
		if job.SubscriptionID == subscription {
			rows = append(rows, WaitingDelivery{ID: job.ID, ReceivedAt: job.StartedAt, Attempts: job.Attempts, Error: job.LastError, NextAttemptAt: job.DueAt, GivenUpAt: job.Deadline})
		}
	}
	count := len(rows)
	sort.Slice(rows, func(i, j int) bool {
		if rows[i].ReceivedAt.Equal(rows[j].ReceivedAt) {
			return rows[i].ID > rows[j].ID
		}
		return rows[i].ReceivedAt.After(rows[j].ReceivedAt)
	})
	return rows[:min(count, maxWaitingRows)], count
}
