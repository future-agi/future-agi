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

	// An organization can have this many new events. With more, another one is
	// not accepted, so its sender knows that it has to send it again. An event is
	// new until its quick attempts are over, and no longer than newFor.
	maxNewEvents = 1000
	newFor       = 2 * time.Minute
	// Then it waits, if there is a place for it: the triggers share the places
	// for this many events, with this many bytes of sealed bodies. Without a
	// place it is given up.
	maxWaitingEvents = 1000
	maxWaitingBytes  = 32 << 20
	// One trigger holds at most a quarter, so that one whose receiver is away
	// does not take the places of the others.
	ownWaitingEvents = maxWaitingEvents / 4
	ownWaitingBytes  = maxWaitingBytes / 4
	// These places are free for triggers that have nothing waiting. Those always
	// find one: an organization has no more triggers than this (see Create).
	firstWaitingEvents = maxTriggers
	// This bounds what is kept for the triggers that are switched on. The events
	// of the others take none of it, and have the same bound for themselves: with
	// more, the oldest of them are given up.
	maxKeptEvents = maxNewEvents + maxWaitingEvents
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
	turnedAwayEvery = 30 * time.Second
	// asideFor bounds how long one call moves the bodies of events out of the
	// snapshot. The next one goes on with the rest.
	asideFor          = 2 * time.Second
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
	// maxAttempts ends a job whose worker dies at every attempt. A job can have
	// two attempts for each later time, see bringForward.
	maxAttempts = len(quickAttempts) + 2*len(laterAttempts) + attemptsOfOneSlot
)

var queueFull = &Error{503, "trigger_queue_full"}

// noPlace says that an event cannot wait: too many do.
var noPlace = errors.New("no place to wait")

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
	completed := j.Attempts
	if j.waits() {
		completed = max(completed, len(quickAttempts))
	}
	due, ok := NextAttempt(j.StartedAt, completed, now)
	return due, ok && due.Before(j.Deadline)
}

// waits reports whether the quick attempts are over.
func (j Job) waits() bool { return j.Waits || j.Attempts >= len(quickAttempts) }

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
// it needs a place, and its body leaves the snapshot. The body is written first:
// a committed job always has one, and one without a job expires.
func (s *Service) wait(ctx context.Context, job Job, due time.Time, reason string) error {
	moved, gone := false, false
	if store, ok := s.bodies(); ok && job.waits() && job.Sealed != "" {
		moved = store.PutBody(ctx, job.Org, job.ID, job.Sealed, job.Deadline.Add(sealGrace).Sub(s.now())) == nil
	}
	err := s.Update(ctx, job.Org, func(state *State) error {
		j, ok := state.Jobs[job.ID]
		gone = !state.holds(job.ID)
		if !ok || j.Lease != job.Lease || !s.now().Before(j.LeaseUntil) {
			return &Error{409, "lease_lost"}
		}
		if j.waits() && !j.Waits {
			if !state.hasPlace(j) {
				return noPlace
			}
			j.Waits = true
		}
		j.DueAt, j.Lease, j.LeaseUntil, j.LastError = due, "", time.Time{}, reason
		if moved && j.Sealed != "" { // Not when putAside was here meanwhile.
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

// aside returns the events that are not new any more and whose bodies are still
// in the snapshot, the largest first: those that wait, and those of switched-off
// triggers, which nobody sends now. There they would keep out the new events of
// the triggers that work. An event that waits may not get its next attempt for a
// long time, so its body does not stay until then: the attempts of a receiver
// that does not answer take ten seconds each, and new events go before it.
func (state *State) aside(now time.Time) []Job {
	var jobs []Job
	for _, job := range state.Jobs {
		if job.Sealed != "" && now.Before(job.Deadline) && (job.Waits || !state.enabled(job.SubscriptionID)) {
			jobs = append(jobs, job)
		}
	}
	sort.Slice(jobs, func(i, j int) bool {
		if len(jobs[i].Sealed) != len(jobs[j].Sealed) {
			return len(jobs[i].Sealed) > len(jobs[j].Sealed)
		}
		return jobs[i].ID < jobs[j].ID
	})
	return jobs
}

// putAside moves the bodies of these events out of the snapshot. As in wait the
// body is written first. What does not succeed stays where it is, and the worker
// tries it again.
func (s *Service) putAside(ctx context.Context, org string, jobs []Job) {
	store, ok := s.bodies()
	if !ok || len(jobs) == 0 {
		return
	}
	moved, until := map[string]string{}, time.Now().Add(asideFor)
	for _, job := range jobs {
		if time.Now().After(until) || store.PutBody(ctx, org, job.ID, job.Sealed, job.Deadline.Add(sealGrace).Sub(s.now())) != nil {
			break
		}
		moved[job.ID] = job.Sealed
	}
	if len(moved) == 0 {
		return
	}
	var gone []string
	err := s.Update(ctx, org, func(state *State) error {
		gone = nil
		changed := false
		for id, sealed := range moved {
			job, ok := state.Jobs[id]
			if !ok {
				// Another worker may have ended it meanwhile, and kept it.
				if !state.holds(id) {
					gone = append(gone, id)
				}
			} else if job.Sealed == sealed {
				job.BodyBytes, job.Sealed, changed = len(sealed), "", true
				state.Jobs[id] = job
			}
		}
		if !changed {
			return unchanged
		}
		return nil
	})
	if err == nil {
		s.forgetBodies(ctx, org, gone...)
	}
}

// boundAside gives up the oldest events of switched-off triggers when there are
// more than may be kept, and returns their ids. One that is being sent stays.
func (state *State) boundAside(now time.Time) []string {
	var off []Job
	var all load
	for _, job := range state.Jobs {
		if state.enabled(job.SubscriptionID) {
			continue
		}
		all.add(job)
		if job.Lease == "" || !now.Before(job.LeaseUntil) {
			off = append(off, job)
		}
	}
	if all.events <= maxKeptEvents && all.bytes <= maxKeptBytes {
		return nil
	}
	sort.Slice(off, func(i, j int) bool {
		if !off[i].StartedAt.Equal(off[j].StartedAt) {
			return off[i].StartedAt.Before(off[j].StartedAt)
		}
		return off[i].ID < off[j].ID
	})
	var gone []string
	for _, job := range off {
		if all.events <= maxKeptEvents && all.bytes <= maxKeptBytes {
			break
		}
		all.events, all.bytes = all.events-1, all.bytes-job.bodyBytes()
		state.giveUp(job, now)
		gone = append(gone, job.ID)
	}
	return gone
}

// giveUp ends an event without another attempt, with the reason of its last one.
func (state *State) giveUp(job Job, now time.Time) {
	reason := job.LastError
	if reason == "" {
		reason = "delivery_expired"
	}
	state.finish(job, Delivery{Status: "failed", Error: reason}, now)
}

// endExpired ends the events whose time is over, all at once: one after another
// they would keep the worker from the events that can still be sent. One that is
// being sent stays. It returns their ids.
func (state *State) endExpired(now time.Time) []string {
	var over []Job
	for _, job := range state.Jobs {
		if !now.Before(job.Deadline) && (job.Lease == "" || !now.Before(job.LeaseUntil)) {
			over = append(over, job)
		}
	}
	sort.Slice(over, func(i, j int) bool {
		if !over[i].Deadline.Equal(over[j].Deadline) {
			return over[i].Deadline.Before(over[j].Deadline)
		}
		return over[i].ID < over[j].ID
	})
	var gone []string
	for _, job := range over {
		state.finish(job, Delivery{Status: "failed", Error: "delivery_expired"}, now)
		gone = append(gone, job.ID)
	}
	return gone
}

// load is how much of a limit some events use.
type load struct{ events, bytes int }

func (l *load) add(job Job) { l.events, l.bytes = l.events+1, l.bytes+job.bodyBytes() }
func (l load) fits(size, events, bytes int) bool {
	return l.events < events && l.bytes+size <= bytes
}

// enabled reports whether the events of the trigger are sent.
func (state *State) enabled(subscription string) bool {
	r, ok := state.Subscriptions[subscription]
	return !ok || r.DTO.Enabled
}

// hasRoom reports whether the trigger can take one more new event of this size.
// The events that wait do not count but for the limit of all that is kept: an
// event for a receiver that works must not be refused because others wait. Those
// of switched-off triggers do not count at all.
func (state *State) hasRoom(subscription string, size int) bool {
	var own, fresh, all load
	for _, job := range state.Jobs {
		if job.SubscriptionID == subscription {
			own.add(job)
		}
		if !state.enabled(job.SubscriptionID) {
			continue
		}
		all.add(job)
		if !job.Waits {
			fresh.add(job)
		}
	}
	return own.events == 0 || fresh.events < maxNewEvents && all.fits(size, maxKeptEvents, maxKeptBytes)
}

// queued counts the events of the triggers that are switched on.
func (state *State) queued() int {
	count := 0
	for _, job := range state.Jobs {
		if state.enabled(job.SubscriptionID) {
			count++
		}
	}
	return count
}

// hasPlace reports whether this event may wait beside those that do.
func (state *State) hasPlace(event Job) bool {
	var own, shared load
	for _, job := range state.Jobs {
		if !job.Waits {
			continue
		}
		if job.SubscriptionID == event.SubscriptionID {
			own.add(job)
		}
		if state.enabled(job.SubscriptionID) {
			shared.add(job)
		}
	}
	size := event.bodyBytes()
	return own.events == 0 || own.fits(size, ownWaitingEvents, ownWaitingBytes) &&
		shared.fits(size, maxWaitingEvents-firstWaitingEvents, maxWaitingBytes)
}

// endQuickAttempts lets the events wait that are not new any more although
// their quick attempts are not over, because the receiver or the worker is slow.
// It gives up those without a place and returns their ids, and reports whether
// there was any late event.
func (state *State) endQuickAttempts(now time.Time) (gone []string, ended bool) {
	var late []Job
	for _, job := range state.Jobs {
		if !job.Waits && job.Lease == "" && now.Sub(job.StartedAt) >= newFor && state.enabled(job.SubscriptionID) {
			late = append(late, job)
		}
	}
	sort.Slice(late, func(i, j int) bool { return late[i].StartedAt.Before(late[j].StartedAt) })
	for _, job := range late {
		if job.Waits = state.hasPlace(job); job.Waits {
			state.Jobs[job.ID] = job
			continue
		}
		state.giveUp(job, now)
		gone = append(gone, job.ID)
	}
	return gone, len(late) > 0
}

// bringForward makes the events of the trigger due that wait, because its
// receiver has taken one. It does so once for each of their later times: an
// event that always fails is not sent after every other one.
func (state *State) bringForward(subscription string, now time.Time) {
	for id, job := range state.Jobs {
		if job.SubscriptionID == subscription && job.Waits && job.DueAt.After(now) && !job.DueAt.Equal(job.BroughtForward) {
			job.BroughtForward, job.DueAt = job.DueAt, now
			state.Jobs[id] = job
		}
	}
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
// because too many waited. Their senders may have sent them again.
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
	// GivenUpAt is when it is given up if no attempt succeeds. An event that finds
	// no place to wait is given up after its quick attempts.
	GivenUpAt time.Time `json:"givenUpAt"`
	// SentAgain is there when somebody had the event sent once more.
	SentAgain *SentAgain `json:"sentAgain,omitempty"`
}

// waiting lists the newest events of a subscription that wait, and counts all.
func (state *State) waiting(subscription string) ([]WaitingDelivery, int) {
	rows := []WaitingDelivery{}
	for _, job := range state.Jobs {
		if job.SubscriptionID == subscription {
			rows = append(rows, WaitingDelivery{ID: job.ID, ReceivedAt: job.StartedAt, Attempts: job.Attempts, Error: job.LastError, NextAttemptAt: job.DueAt, GivenUpAt: job.Deadline, SentAgain: job.SentAgain})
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
