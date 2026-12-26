package finalcost

import (
	"context"
	"errors"
	"log/slog"
	"math/rand/v2"
	"sync"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/billing"
	"github.com/futureagi/agentcc-gateway/internal/billing/inclusive"
)

const (
	lease         = 30 * time.Second // longer than one lookup and the store's operations
	lookupTimeout = 10 * time.Second
	confirmAfter  = 5 * time.Second // from the first cost to the lookup that confirms it
	minGap        = 2 * time.Second // between two lookups of one call
	idlePause     = time.Second

	// MaxAge is the greatest age at which a call is settled. The ledger forgets a
	// settled hold after billing.SettledMarkerTTL, and would then charge it again.
	MaxAge = billing.SettledMarkerTTL - 24*time.Hour
)

// Worker settles the calls in Store. Every replica runs one.
type Worker struct {
	Store Store
	// Lookups are the times after a call's end at which its cost is asked for. The
	// last one is the longest wait: the first lookup after it decides. With none, a
	// call that still waits is asked for once.
	Lookups []time.Duration
	// MaxLookups is how many calls are worked on at the same time.
	MaxLookups int

	// Cost asks the provider once for the cost, in upstream micros. An error that is
	// not inclusive.ErrNoCost means not yet.
	Cost func(context.Context, Record) (int64, error)
	// Keep lets what rec holds live until it is worked on again. It runs with every
	// claim; nil keeps nothing.
	Keep func(ctx context.Context, rec Record)
	// AtCost is rec's settlement at a final cost.
	AtCost func(rec Record, upstreamMicros int64) billing.Settlement
	// Settle settles rec at rec.Decided. The ledger does it once for each hold.
	Settle func(ctx context.Context, rec Record) error

	Now func() time.Time // nil is time.Now

	pace pacer
}

// Run works until ctx ends.
func (w *Worker) Run(ctx context.Context) {
	var running sync.WaitGroup
	for range w.MaxLookups {
		running.Go(func() {
			for ctx.Err() == nil {
				if w.Step(ctx) {
					continue
				}
				select {
				case <-ctx.Done():
				// Not a fixed time: a replica would then find the same call first, again
				// and again, though only another one can read it.
				case <-time.After(idlePause/2 + rand.N(idlePause)):
				}
			}
		})
	}
	running.Wait()
}

// Step works on one call that is due. It reports whether to go on with the next at once.
func (w *Worker) Step(ctx context.Context) bool {
	now := w.now()
	c, err := w.Store.Claim(ctx, now, now.Add(lease))
	if errors.Is(err, ErrNotReadable) {
		return true
	}
	if err != nil {
		slog.Warn("final cost: could not take a call that waits", "error", err)
		return false
	}
	if c == nil {
		return false
	}
	more, err := w.advance(ctx, c)
	if err != nil && !errors.Is(err, ErrLost) {
		slog.Warn("final cost: a call is tried again when its lease ends",
			"request_id", c.HoldID, "org_id", c.OrgID, "decided", c.Decided != nil, "error", err)
	}
	return more
}

// advance asks for c's cost or, when it is decided, settles c. After an error the
// next claim goes on from what was saved. more is false when the calls behind c would
// have to wait for their turn too.
func (w *Worker) advance(running context.Context, c *Claim) (more bool, err error) {
	ctx := context.WithoutCancel(running) // a gateway that stops ends what it has begun
	if w.now().Sub(c.EndedAt) > MaxAge {
		LogDropped(c.Record, "too old to be settled only once")
		return true, w.Store.End(ctx, c)
	}
	if w.Keep != nil {
		w.Keep(ctx, c.Record)
	}
	if c.Decided == nil {
		due, asked := w.ask(running, c)
		if err := w.Store.Update(ctx, c, due); err != nil || c.Decided == nil {
			return asked, err
		}
	}
	if err := w.Settle(ctx, c.Record); err != nil {
		return true, err
	}
	return true, w.Store.End(ctx, c)
}

// LogDropped logs a call that is removed without a charge, with what a person needs to
// book it.
func LogDropped(rec Record, why string) {
	charge := &rec.Fallback
	if rec.Decided != nil {
		charge = rec.Decided
	}
	slog.Error("final cost: a call is dropped and not charged", "reason", why,
		"request_id", rec.HoldID, "org_id", rec.OrgID, "not_charged_micros", charge.BilledMicros)
}

// ask asks for c's cost once, when it is the turn of c. It decides c, or returns
// when c is due again.
//
// A cost is final when the provider tells the same one twice in a row. That is our
// caution: OpenRouter does not say whether a cost can change at first. A lookup
// without an answer says nothing about the cost and does not count. A cost of 0 is
// one that the provider does not know yet.
func (w *Worker) ask(ctx context.Context, c *Claim) (due time.Time, asked bool) {
	w.pace.paused(c.Provider, w.now(), c.PausedUntil)
	for {
		turn := w.now()
		wait, ok := w.pace.turn(c.Provider, turn)
		if !ok {
			return w.refused(c, wait), false
		}
		if wait == 0 {
			break
		}
		select {
		case <-ctx.Done():
			return w.now(), false
		case <-time.After(wait):
		}
		if !w.pace.slowedSince(c.Provider, turn) {
			break
		}
	}
	lookup, cancel := context.WithTimeout(ctx, lookupTimeout)
	micros, err := w.Cost(lookup, c.Record)
	cancel()
	now := w.now()
	if err != nil && ctx.Err() != nil {
		return now, true // the gateway stops: another replica asks
	}
	var tooMany inclusive.TooManyLookupsError
	if errors.As(err, &tooMany) {
		until := w.pace.refused(c.Provider, now, tooMany.RetryAfter)
		if err := w.Store.Pause(ctx, c.Provider, until); err != nil {
			slog.Warn("final cost: the other replicas do not know that the provider asks for fewer lookups", "error", err)
		}
		return w.refused(c, max(tooMany.RetryAfter, backOff)), true
	}
	before := c.LastMicros
	if err == nil {
		c.LastMicros = micros
	}
	switch {
	case err == nil && micros > 0 && micros == before:
		final := w.AtCost(c.Record, micros)
		c.Decided = &final
	case err == nil && micros > 0 && before == 0:
		return now.Add(confirmAfter), true // also after the last lookup, once
	case errors.Is(err, inclusive.ErrNoCost), now.Sub(c.EndedAt) >= w.longestWait():
		w.decideFallback(c, err)
	default:
		return next(w.Lookups, c.EndedAt, now), true
	}
	return now.Add(lease), true
}

// refused puts c back for wait, because the provider does not look at the moment. So
// this is not c's last lookup, but c does not wait for another one for ever.
func (w *Worker) refused(c *Claim, wait time.Duration) (due time.Time) {
	now := w.now()
	if now.Sub(c.EndedAt) >= w.longestWait() {
		if c.RefusedFrom.IsZero() {
			c.RefusedFrom = now
		}
		if now.Sub(c.RefusedFrom) >= w.longestWait() {
			w.decideFallback(c, inclusive.TooManyLookupsError{})
			return now.Add(lease)
		}
	}
	return now.Add(min(wait, time.Minute))
}

func (w *Worker) now() time.Time {
	if w.Now == nil {
		return time.Now()
	}
	return w.Now()
}

func (w *Worker) decideFallback(c *Claim, err error) {
	slog.Info("final cost: none; the call is charged its fallback", "request_id", c.HoldID, "org_id", c.OrgID,
		"provider", c.Provider, "fallback_micros", c.Fallback.BilledMicros, "error", err)
	c.Decided = &c.Fallback
}

func (w *Worker) longestWait() time.Duration {
	if len(w.Lookups) == 0 {
		return 0
	}
	return w.Lookups[len(w.Lookups)-1]
}

// next is the first lookup time after now of a call that ended at ended.
func next(lookups []time.Duration, ended, now time.Time) time.Time {
	soonest := now.Add(minGap)
	for _, after := range lookups {
		if at := ended.Add(after); at.After(soonest) {
			return at
		}
	}
	return soonest
}

// LatestNext is the latest time of the lookup after one that starts at now, however
// long that one takes. ended is the end of the call.
func LatestNext(lookups []time.Duration, ended, now time.Time) time.Time {
	return next(lookups, ended, now.Add(lease))
}
