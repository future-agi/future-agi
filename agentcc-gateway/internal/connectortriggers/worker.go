package connectortriggers

import (
	"context"
	"crypto/rand"
	"encoding/json"
	"errors"
	"sort"
	"sync"
	"time"
)

const defaultWorkerConcurrency = 16

type SigningKeys interface {
	SigningKey(context.Context, Binding) ([]byte, error)
}
type DeliverySender interface {
	Send(context.Context, string, string, string, []byte, []byte, time.Time) AttemptResult
}
type Worker struct {
	Service        *Service
	Keys           SigningKeys
	Sender         DeliverySender
	MaxConcurrency int

	unbound everySoOften
}

// Claim reserves an attempt before network I/O. A crashed attempt consumes its
// slot, but recovery keeps the same sealed body and receiver idempotency key.
func (w *Worker) claim(ctx context.Context, org string) (Job, bool, error) {
	var claimed Job
	var gone []string
	var aside []Job
	found := false
	if w == nil || w.Service == nil {
		return claimed, false, unavailable
	}
	err := w.Service.Update(ctx, org, func(state *State) error {
		claimed, found = Job{}, false
		now := w.Service.now()
		gone = state.endExpired(now)
		given, ended := state.endQuickAttempts(now)
		gone = append(append(gone, given...), state.boundAside(now)...)
		aside = state.aside(now)
		ids := []string{}
		for id, j := range state.Jobs {
			if r, ok := state.Subscriptions[j.SubscriptionID]; ok && !r.DTO.Enabled && now.Before(j.Deadline) {
				continue // It waits until the trigger is switched on again.
			}
			if !j.DueAt.After(now) && (j.Lease == "" || !now.Before(j.LeaseUntil)) {
				ids = append(ids, id)
			}
		}
		if len(ids) == 0 {
			if ended || len(gone) > 0 || state.keptOver(now) {
				return nil
			}
			return unchanged
		}
		sort.Slice(ids, func(i, j int) bool {
			a, b := state.Jobs[ids[i]], state.Jobs[ids[j]]
			// A new event does not queue behind those that wait for a receiver
			// which may still be away.
			if a.waits() != b.waits() {
				return b.waits()
			}
			if !a.DueAt.Equal(b.DueAt) {
				return a.DueAt.Before(b.DueAt)
			}
			if !a.StartedAt.Equal(b.StartedAt) {
				return a.StartedAt.Before(b.StartedAt)
			}
			return ids[i] < ids[j]
		})
		claimed = state.Jobs[ids[0]]
		if claimed.Org != org || claimed.ID != ids[0] {
			return unavailable
		}
		claimed.Lease, claimed.LeaseUntil = rand.Text(), now.Add(20*time.Second)
		claimed.Attempts++
		if due, ok := claimed.next(now); ok && claimed.waits() {
			// A worker that dies in this attempt has used up its slot.
			claimed.DueAt = due
		}
		state.Jobs[claimed.ID] = claimed
		found = true
		return nil
	})
	if err == nil {
		// For the events that began to wait just now. Patch does it when it switches
		// a trigger off; here it is made up for when that failed, and for an event
		// that came in at the same moment.
		w.Service.forgetBodies(ctx, org, gone...)
		w.Service.putAside(ctx, org, aside)
	}
	return claimed, found && err == nil, err
}
func (w *Worker) current(ctx context.Context, job Job) (SubscriptionRecord, error) {
	var record SubscriptionRecord
	err := w.Service.Update(ctx, job.Org, func(state *State) error {
		j, ok := state.Jobs[job.ID]
		if !ok || j.Lease != job.Lease || !w.Service.now().Before(j.LeaseUntil) {
			return &Error{409, "lease_lost"}
		}
		r, ok := state.Subscriptions[job.SubscriptionID]
		if ok && !r.DTO.Enabled {
			return &Error{409, "trigger_paused"}
		}
		// The version of the stored job: Patch may have moved it on since the claim.
		if !ok || r.Version != j.Version || r.Scope.Org != job.Org || r.Scope.Agent != job.Agent {
			return &Error{409, "binding_revoked"}
		}
		record = r
		return unchanged
	})
	return record, err
}
func sameDeliveryBinding(a, b Binding) bool { return sameConnection(a, b) && b.Active }

// sameConnection reports whether b is the binding a, connected or not.
func sameConnection(a, b Binding) bool {
	return a.Endpoint == b.Endpoint && a.Agent == b.Agent && a.Personal == b.Personal && a.Owner == b.Owner && a.Destination == b.Destination && a.SecretRef == b.SecretRef
}
func (w *Worker) attempt(ctx context.Context, job Job) (AttemptResult, bool) {
	r, err := w.current(ctx, job)
	if err != nil {
		var e *Error
		rejected := errors.As(err, &e) && e.Code == "binding_revoked"
		return AttemptResult{Retry: !rejected, Code: "binding_unavailable"}, rejected
	}
	b, events, err := w.Service.binding(ctx, r.Scope, r.DTO.ConnectorID, r.DTO.Event, r.DTO.ID)
	if err != nil {
		var e *Error
		rejected := errors.As(err, &e) && (e.Status == 404 || e.Status == 409)
		return AttemptResult{Retry: !rejected, Code: "binding_unavailable"}, rejected
	}
	if _, eventErr := subscriptionFilter(nil, events, r.DTO.Event); eventErr != nil || !sameDeliveryBinding(r.Binding, b) {
		return AttemptResult{Code: "binding_revoked"}, true
	}
	job, err = w.Service.sealedBody(ctx, job)
	if err != nil {
		return AttemptResult{Retry: true, Code: "delivery_unavailable"}, false
	}
	body, err := w.Service.OpenJob(job)
	if err != nil {
		return AttemptResult{Code: "payload_unavailable"}, false
	}
	if w.Keys == nil || w.Sender == nil {
		return AttemptResult{Retry: true, Code: "delivery_unavailable"}, false
	}
	key, err := w.Keys.SigningKey(ctx, b)
	if err != nil || len(key) < 32 {
		return AttemptResult{Retry: true, Code: "signing_unavailable"}, false
	}
	// Secret resolution may have blocked; refresh both the lease and live authorization.
	if _, err := w.current(ctx, job); err != nil {
		var e *Error
		rejected := errors.As(err, &e) && e.Code == "binding_revoked"
		return AttemptResult{Retry: !rejected, Code: "binding_unavailable"}, rejected
	}
	b, events, err = w.Service.binding(ctx, r.Scope, r.DTO.ConnectorID, r.DTO.Event, r.DTO.ID)
	if err != nil {
		var e *Error
		rejected := errors.As(err, &e) && (e.Status == 404 || e.Status == 409)
		return AttemptResult{Retry: !rejected, Code: "binding_unavailable"}, rejected
	}
	if _, eventErr := subscriptionFilter(nil, events, r.DTO.Event); eventErr != nil || !sameDeliveryBinding(r.Binding, b) {
		return AttemptResult{Code: "binding_revoked"}, true
	}
	// Binding resolution can also block; fence subscription and lease again.
	if _, err := w.current(ctx, job); err != nil {
		var e *Error
		rejected := errors.As(err, &e) && e.Code == "binding_revoked"
		return AttemptResult{Retry: !rejected, Code: "binding_unavailable"}, rejected
	}
	if ctx.Err() != nil || !w.Service.now().Before(job.Deadline) {
		return AttemptResult{Code: "delivery_expired"}, false
	}
	return w.Sender.Send(ctx, b.Destination, job.SubscriptionID, job.ID, body, key, w.Service.now()), false
}
func (w *Worker) Step(ctx context.Context, org string) (bool, error) {
	if ctx.Err() != nil {
		return false, ctx.Err()
	}
	job, found, err := w.claim(ctx, org)
	if err != nil || !found {
		if err == nil && w.unbound.due(org, w.Service.now(), unboundEvery) {
			boundCtx, cancel := context.WithTimeout(ctx, 10*time.Second)
			_ = w.Service.dropUnbound(boundCtx, org) // The next time does it again.
			cancel()
		}
		return false, err
	}
	result := AttemptResult{Code: "delivery_expired"}
	rejected := false
	remaining := job.Deadline.Sub(w.Service.now())
	if remaining > 0 && job.Attempts <= maxAttempts+job.Again*attemptsOfOneSlot {
		if remaining > 10*time.Second {
			remaining = 10 * time.Second
		}
		attemptCtx, cancel := context.WithTimeout(ctx, remaining)
		result, rejected = w.attempt(attemptCtx, job)
		cancel()
	}
	// Cancellation is not a receipt: leave the durable lease for recovery.
	if ctx.Err() != nil {
		return true, ctx.Err()
	}
	if result.Retry && !(result.Soon && job.waits()) {
		if due, ok := job.next(w.Service.now()); ok {
			if err := w.Service.wait(ctx, job, due, result.Code); !errors.Is(err, noPlace) {
				return true, err
			}
		}
	}
	receipt := Delivery{Status: "failed", Error: result.Code}
	if rejected {
		receipt.Status = "rejected"
	}
	if result.Delivered {
		receipt.Status, receipt.Error, receipt.RunID = "delivered", "", result.RunID
	}
	return true, w.Service.Complete(ctx, org, job.ID, job.Lease, receipt)
}

// Run enumerates authoritative orgs, not process-local enqueue notifications,
// so a fresh replica discovers pending work after a restart. Shutdown cancels sends.
// Orgs are dispatched across a bounded concurrent worker pool with per-org
// in-flight isolation so a slow downstream target for one tenant can never
// head-of-line block deliveries for other tenants (DJ-105).
func (w *Worker) Run(ctx context.Context, organizations func(context.Context) ([]string, error)) {
	if organizations == nil {
		return
	}
	maxConc := w.MaxConcurrency
	if maxConc <= 0 {
		maxConc = defaultWorkerConcurrency
	}
	sem := make(chan struct{}, maxConc)
	var mu sync.Mutex
	inFlight := make(map[string]struct{})
	var wg sync.WaitGroup
	defer wg.Wait()

	// dispatch reports false only when org has no Step in flight and every
	// slot is taken: org was passed over for lack of a slot.
	dispatch := func(org string) bool {
		mu.Lock()
		if _, busy := inFlight[org]; busy {
			mu.Unlock()
			return true
		}
		select {
		case sem <- struct{}{}:
			inFlight[org] = struct{}{}
			mu.Unlock()
		default:
			mu.Unlock()
			return false
		}
		wg.Add(1)
		go func(o string) {
			defer func() {
				mu.Lock()
				delete(inFlight, o)
				mu.Unlock()
				<-sem
				wg.Done()
			}()
			_, _ = w.Step(ctx, o)
		}(org)
		return true
	}

	ticker := time.NewTicker(250 * time.Millisecond)
	defer ticker.Stop()
	// Each poll starts at the first org the previous poll passed over for lack
	// of a slot, so that org is offered the next free slot before any org that
	// was served. The start never moves past an org that got no slot: with
	// more busy orgs than slots, every org still makes progress. When no org
	// was passed over, the start rotates by one.
	startIdx := 0
	for {
		if ctx.Err() != nil {
			return
		}
		if orgs, err := organizations(ctx); err == nil && len(orgs) > 0 {
			offset := startIdx % len(orgs)
			passedOver := -1
			for i := 0; i < len(orgs); i++ {
				if ctx.Err() != nil {
					return
				}
				idx := (offset + i) % len(orgs)
				if !dispatch(orgs[idx]) && passedOver < 0 {
					passedOver = idx
				}
			}
			if passedOver >= 0 {
				startIdx = passedOver
			} else {
				startIdx = (offset + 1) % len(orgs)
			}
		}
		select {
		case <-ctx.Done():
			return
		case <-ticker.C:
		}
	}
}

// Test queues one visibly synthetic envelope for this subscription only. It
// never accepts caller-supplied payload, destination, signing key or tenant.
func (s *Service) Test(ctx context.Context, scope Scope, id string) (string, error) {
	r, err := s.record(ctx, scope, id)
	if err != nil {
		return "", err
	}
	if !r.DTO.Enabled {
		return "", &Error{409, "trigger_disabled"}
	}
	b, events, err := s.binding(ctx, scope, r.DTO.ConnectorID, r.DTO.Event, id)
	if err != nil {
		return "", err
	}
	if _, err := subscriptionFilter(nil, events, r.DTO.Event); err != nil {
		return "", err
	}
	if !sameDeliveryBinding(r.Binding, b) {
		return "", &Error{409, "binding_changed"}
	}
	if s.Codec == nil {
		return "", unavailable
	}
	jobID, at := rand.Text(), s.now()
	body, err := json.Marshal(map[string]any{"event": r.DTO.Event, "connectorId": r.DTO.ConnectorID, "occurredAt": at.Format(time.RFC3339), "data": map[string]any{"synthetic": true}})
	if err != nil {
		return "", unavailable
	}
	raw, err := json.Marshal(jobPayload{scope.Org, id, jobID, body})
	if err != nil {
		return "", unavailable
	}
	sealed, err := s.Codec.Seal(triggerStatePurpose, raw, testDeliveryWindow+sealGrace)
	if err != nil {
		return "", unavailable
	}
	err = s.Update(ctx, scope.Org, func(state *State) error {
		current, ok := state.Subscriptions[id]
		if !ok || !owns(current, scope) {
			return notFound
		}
		if !current.DTO.Enabled || current.Version != r.Version {
			return &Error{409, "trigger_conflict"}
		}
		state.Jobs[jobID] = Job{ID: jobID, SubscriptionID: id, Org: scope.Org, Agent: scope.Agent, Version: r.Version, Sealed: sealed, StartedAt: at, DueAt: at, Deadline: at.Add(testDeliveryWindow)}
		return nil
	})
	if err != nil {
		return "", err
	}
	return jobID, nil
}
