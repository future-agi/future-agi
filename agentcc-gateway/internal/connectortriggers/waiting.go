package connectortriggers

import (
	"context"
	"errors"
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

	// At most this many events of an organization wait, with at most this many
	// bytes of sealed bodies. An event over either limit is not accepted, so
	// its sender knows that it has to send it again.
	maxWaitingEvents = 1000
	maxWaitingBytes  = 32 << 20
	// acceptStateBytes leaves room in the snapshot for the leases, receipts
	// and reasons that later updates write: a full queue can always be worked off.
	acceptStateBytes = MaxStateBytes - 1<<20

	// receiptRetention is how long the page shows what became of an event.
	receiptRetention = 7 * 24 * time.Hour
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
	moved := false
	if store, ok := s.bodies(); ok && job.waits() && job.Sealed != "" {
		moved = store.PutBody(ctx, job.Org, job.ID, job.Sealed, job.Deadline.Add(sealGrace).Sub(s.now())) == nil
	}
	return s.Update(ctx, job.Org, func(state *State) error {
		j, ok := state.Jobs[job.ID]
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
}

// roomFor reports whether the organization may let this much more wait.
func (state *State) roomFor(events, bytes int) bool {
	for _, job := range state.Jobs {
		bytes += job.bodyBytes()
	}
	return len(state.Jobs)+events <= maxWaitingEvents && bytes <= maxWaitingBytes
}

// TurnedAway says from when to when events were not accepted because the
// organization's queue was full. Their senders may have sent them again.
type TurnedAway struct {
	FirstAt time.Time `json:"firstAt"`
	LastAt  time.Time `json:"lastAt"`
}

func (s *Service) noteTurnedAway(ctx context.Context, org string, subscriptions []string) {
	_ = s.Update(ctx, org, func(state *State) error {
		now, changed := s.now(), false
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
		if !changed {
			return unchanged
		}
		return nil
	})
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
