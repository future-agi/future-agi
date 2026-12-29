package budget

import (
	"log/slog"
	"sync"
	"time"
)

const (
	// maxOwedHolds bounds the calls whose holds are told again: a long outage
	// ends more of them than are worth keeping.
	maxOwedHolds = 4096
	owedRetryMin = 250 * time.Millisecond
	owedRetryMax = 5 * time.Second
)

// owedHolds are the calls with a hold whose last change the shared ledger did
// not answer. The ledger may still count what the call no longer holds, which
// refuses too much and never too little. It is told again until it answers. A
// hold it is never told about, as when this gateway stops, ends there by its own
// lifetime (orgBudgetReservation.expires).
type owedHolds struct {
	mu       sync.Mutex // taken after orgBudgetReservation.mu
	waiting  map[*orgBudgetReservation]struct{}
	retrying bool
	full     bool // since waiting was last empty
}

// add keeps r while one of its holds is owed. Caller must hold r.mu.
func (o *owedHolds) add(r *orgBudgetReservation) {
	if !r.owing() {
		return
	}
	o.mu.Lock()
	defer o.mu.Unlock()
	if _, ok := o.waiting[r]; ok {
		return
	}
	if len(o.waiting) >= maxOwedHolds {
		if !o.full {
			o.full = true
			slog.Warn("budget: too many holds wait for the shared ledger; further ones count there until they expire", "waiting", len(o.waiting))
		}
		return
	}
	if o.waiting == nil {
		o.waiting = make(map[*orgBudgetReservation]struct{})
	}
	o.waiting[r] = struct{}{}
	if !o.retrying {
		o.retrying = true
		slog.Warn("budget: the shared ledger did not answer a change of a hold; it is told again until it does")
		go o.retry()
	}
}

func (r *orgBudgetReservation) owing() bool {
	for _, h := range r.holds {
		if h.owed {
			return true
		}
	}
	return false
}

func (o *owedHolds) retry() {
	for wait := owedRetryMin; ; {
		time.Sleep(wait)
		if o.settle() {
			wait = owedRetryMin
		} else {
			wait = min(wait*2, owedRetryMax)
		}
		if o.stopWhenEmpty() {
			slog.Info("budget: the shared ledger has every hold again")
			return
		}
	}
}

func (o *owedHolds) stopWhenEmpty() bool {
	o.mu.Lock()
	defer o.mu.Unlock()
	if len(o.waiting) > 0 {
		return false
	}
	o.retrying, o.full = false, false
	return true
}

// settle tells the ledger once what it is owed, and reports whether it settled
// any call. A ledger that is down costs little: its client then refuses at once.
func (o *owedHolds) settle() bool {
	o.mu.Lock()
	waiting := make([]*orgBudgetReservation, 0, len(o.waiting))
	for r := range o.waiting {
		waiting = append(waiting, r)
	}
	o.mu.Unlock()
	settled := false
	for _, r := range waiting {
		if o.settleCall(r) {
			settled = true
		}
	}
	return settled
}

func (o *owedHolds) settleCall(r *orgBudgetReservation) bool {
	r.mu.Lock()
	defer r.mu.Unlock()
	if time.Now().After(r.expires) { // the ledger has let go of its holds by itself
		for _, h := range r.holds {
			if h.owed {
				h.owed = false
				h.place(h.settled())
			}
		}
	} else if r.settleOwed() != nil {
		return false
	}
	o.mu.Lock()
	delete(o.waiting, r)
	o.mu.Unlock()
	return true
}
