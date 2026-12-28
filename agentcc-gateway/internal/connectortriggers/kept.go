package connectortriggers

import (
	"context"
	"errors"
	"slices"
	"sort"
	"sync"
	"time"
)

// A failed event can be sent once more by hand until a day after it arrived,
// as long as one that waits is sent by itself. This is for a receiver that works
// and refuses the event until somebody changes something: waiting does not help
// there, so the event fails soon, and its sender does not send it again.
const (
	keptFor = deliveryWindow
	// unboundEvery is how often the kept events are compared with their connections.
	unboundEvery = time.Minute
)

// SentAgain says who had a failed event sent once more, and when. By is the
// account that the control plane named; it means nothing to the gateway.
type SentAgain struct {
	By string    `json:"by,omitempty"`
	At time.Time `json:"at"`
}

// canKeep reports whether sending the failed event again could help. The answer
// to a test event is on the page already, and another test is one press away.
func (j Job) canKeep(receipt Delivery) bool {
	return receipt.Status == "failed" && receipt.Error != "payload_unavailable" && receipt.Error != "delivery_expired" &&
		j.Deadline.Sub(j.StartedAt) > testDeliveryWindow
}

// keptUntil is when a kept event is forgotten.
func (j Job) keptUntil() time.Time { return j.StartedAt.Add(keptFor) }

// bodyAside makes sure that the body of a job that may be kept is beside the
// snapshot, and returns the sealed body it found there. "" means that there is
// none: then the event is not kept.
func (s *Service) bodyAside(ctx context.Context, org, id string, receipt Delivery) string {
	store, ok := s.bodies()
	if !ok || receipt.Status != "failed" {
		return ""
	}
	state, err := s.Snapshot(ctx, org)
	if err != nil {
		return ""
	}
	job, ok := state.Jobs[id]
	if !ok || !job.canKeep(receipt) || !s.now().Before(job.keptUntil()) {
		return ""
	}
	if job.Sealed != "" {
		if store.PutBody(ctx, org, id, job.Sealed, job.Deadline.Add(sealGrace).Sub(s.now())) != nil {
			return ""
		}
		return job.Sealed
	}
	sealed, err := store.GetBody(ctx, org, id)
	if err != nil {
		return ""
	}
	return sealed
}

// holds reports whether the event waits, is being sent, or is kept. Only when it
// does not, nobody needs its body any more: an event that has left the jobs may
// have failed in another worker and be kept.
func (state *State) holds(id string) bool {
	_, waits := state.Jobs[id]
	_, kept := state.Kept[id]
	return waits || kept
}

// keep remembers the job of a failed event whose body is beside the snapshot.
func (state *State) keep(job Job, size int) {
	if state.Kept == nil {
		state.Kept = map[string]Job{}
	}
	job.Sealed, job.BodyBytes, job.Lease, job.LeaseUntil = "", size, "", time.Time{}
	job.Waits, job.DueAt, job.BroughtForward = false, time.Time{}, time.Time{}
	state.Kept[job.ID] = job
}

// boundKept forgets the kept events whose day is over, whose trigger is gone, or
// that have no room, the oldest first, and returns their ids. They take only what
// the events that wait leave free of the limits these have, for one trigger as
// for all: an organization holds no more than it could without them.
func (state *State) boundKept(now time.Time) []string {
	if len(state.Kept) == 0 {
		return nil
	}
	own := map[string]load{}
	var shared, all load
	for _, job := range state.Jobs {
		if job.Waits {
			o := own[job.SubscriptionID]
			o.add(job)
			own[job.SubscriptionID] = o
		}
		if state.enabled(job.SubscriptionID) {
			all.add(job)
			if job.Waits {
				shared.add(job)
			}
		}
	}
	jobs := state.keptJobs()
	slices.Reverse(jobs)
	var gone []string
	for _, job := range jobs {
		size, o := job.bodyBytes(), own[job.SubscriptionID]
		_, there := state.Subscriptions[job.SubscriptionID]
		if !there || !now.Before(job.keptUntil()) || !o.fits(size, ownWaitingEvents, ownWaitingBytes) ||
			!shared.fits(size, maxWaitingEvents-firstWaitingEvents, maxWaitingBytes) || !all.fits(size, maxKeptEvents, maxKeptBytes) {
			delete(state.Kept, job.ID)
			gone = append(gone, job.ID)
			continue
		}
		o.add(job)
		own[job.SubscriptionID] = o
		shared.add(job)
		all.add(job)
	}
	return gone
}

// keptJobs returns the kept events, the oldest first.
func (state *State) keptJobs() []Job {
	jobs := make([]Job, 0, len(state.Kept))
	for _, job := range state.Kept {
		jobs = append(jobs, job)
	}
	sort.Slice(jobs, func(i, j int) bool {
		if !jobs[i].StartedAt.Equal(jobs[j].StartedAt) {
			return jobs[i].StartedAt.Before(jobs[j].StartedAt)
		}
		return jobs[i].ID < jobs[j].ID
	})
	return jobs
}

// dropKept forgets the older half of the kept events, for a snapshot that has no
// room, and returns their ids. New work goes before what somebody may send again.
func (state *State) dropKept() []string {
	jobs := state.keptJobs()
	var gone []string
	for _, job := range jobs[:(len(jobs)+1)/2] {
		delete(state.Kept, job.ID)
		gone = append(gone, job.ID)
	}
	return gone
}

// keptOver reports whether the day of a kept event is over.
func (state *State) keptOver(now time.Time) bool {
	for _, job := range state.Kept {
		if !now.Before(job.keptUntil()) {
			return true
		}
	}
	return false
}

// SendAgain has a failed event sent once more, under its own delivery id: a
// receiver that did take it says so, and does not start a second run. If the
// receiver is away now, the event waits like any other until its day is over.
func (s *Service) SendAgain(ctx context.Context, scope Scope, id, delivery, by string) error {
	if !validID(delivery) || (by != "" && !validID(by)) {
		return &Error{400, "invalid_body"}
	}
	r, err := s.record(ctx, scope, id)
	if err != nil {
		return err
	}
	if !r.DTO.Enabled {
		return &Error{409, "trigger_disabled"}
	}
	b, events, err := s.binding(ctx, scope, r.DTO.ConnectorID, r.DTO.Event, id)
	if errors.Is(err, switchedOff) {
		return &Error{409, "connector_not_connected"} // The event stays kept.
	}
	if err != nil {
		return err
	}
	if _, err := subscriptionFilter(nil, events, r.DTO.Event); err != nil {
		return err
	}
	if !sameDeliveryBinding(r.Binding, b) {
		return &Error{409, "binding_changed"}
	}
	return s.Update(ctx, scope.Org, func(state *State) error {
		current, ok := state.Subscriptions[id]
		if !ok || !owns(current, scope) {
			return notFound
		}
		if !current.DTO.Enabled || current.Version != r.Version {
			return &Error{409, "trigger_conflict"}
		}
		if job, ok := state.Jobs[delivery]; ok && job.SubscriptionID == id {
			return unchanged // It is being sent, or waits: a second press changes nothing.
		}
		now := s.now()
		job, ok := state.Kept[delivery]
		if !ok || job.SubscriptionID != id || !now.Before(job.keptUntil()) {
			return &Error{409, "delivery_not_kept"}
		}
		if job.Version != current.Version {
			return &Error{409, "binding_changed"}
		}
		delete(state.Kept, delivery)
		job.Waits, job.DueAt, job.Again = true, now, job.Again+1
		job.SentAgain = &SentAgain{By: by, At: now.Truncate(time.Millisecond)}
		state.Jobs[delivery] = job
		state.Receipts[id] = slices.DeleteFunc(state.Receipts[id], func(row Delivery) bool { return row.ID == delivery })
		return nil
	})
}

// dropUnbound forgets the kept events of triggers whose connection is gone or is
// another one now: they could not be sent again, and nobody would come for them.
// One that is switched off or has to be signed in again keeps its events: it can
// be back within their day. While it cannot be read nothing is forgotten either.
func (s *Service) dropUnbound(ctx context.Context, org string) error {
	state, err := s.Snapshot(ctx, org)
	if err != nil {
		return err
	}
	unbound := map[string]uint64{}
	for _, job := range state.Kept {
		r, ok := state.Subscriptions[job.SubscriptionID]
		if _, seen := unbound[job.SubscriptionID]; seen || !ok {
			continue
		}
		b, _, err := s.binding(ctx, r.Scope, r.DTO.ConnectorID, r.DTO.Event, r.DTO.ID)
		var e *Error
		switch {
		case errors.Is(err, switchedOff):
		case errors.As(err, &e) && e.Status == 404, (err == nil || e != nil && e.Status == 409) && !sameConnection(r.Binding, b):
			unbound[job.SubscriptionID] = r.Version
		}
	}
	if len(unbound) == 0 {
		return nil
	}
	var gone []string
	err = s.Update(ctx, org, func(state *State) error {
		gone = nil
		for id, job := range state.Kept {
			if version, ok := unbound[job.SubscriptionID]; ok && state.Subscriptions[job.SubscriptionID].Version == version {
				delete(state.Kept, id)
				gone = append(gone, id)
			}
		}
		if len(gone) == 0 {
			return unchanged
		}
		return nil
	})
	if err == nil {
		s.forgetBodies(ctx, org, gone...)
	}
	return err
}

// everySoOften lets one call for each organization through in every period.
type everySoOften struct {
	mu   sync.Mutex
	last map[string]time.Time
}

func (e *everySoOften) due(org string, now time.Time, period time.Duration) bool {
	e.mu.Lock()
	defer e.mu.Unlock()
	if last, ok := e.last[org]; ok && now.Sub(last) < period && !now.Before(last) {
		return false
	}
	if e.last == nil {
		e.last = map[string]time.Time{}
	}
	e.last[org] = now
	return true
}
