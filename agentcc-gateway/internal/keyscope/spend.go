package keyscope

import (
	"crypto/rand"
	"math"
	"slices"
	"sync"
	"time"
)

// spendLevel is the level name of a key budget's counters in the shared
// budget store, apart from the org config's key budgets ("key", keyed by key
// name).
const spendLevel = "agent_key"

// SharedSpend is the shared budget counter store (redisstate.BudgetStore):
// one counter per (org, level, key, period), in USD, that every replica
// reads and adds to.
type SharedSpend interface {
	// RecordSpendOnce counts cost once for one id, also when it is sent again soon.
	RecordSpendOnce(id, org, level, key, period, model string, cost float64) (float64, bool)
	// RecordLateSpend counts cost once for a call that waited for it, also when other
	// gateways book the call too.
	RecordLateSpend(id, org, level, key, period, model string, cost float64) bool
	GetSpend(org, level, key, period string) (float64, map[string]float64, bool)
	Available() bool
}

// Spend is what each budgeted key spent in its current period. With a shared
// store every replica counts against the same counter; without one (a single
// gateway with no Redis), or while it cannot be reached, this replica's own
// count stands in for it.
type Spend struct {
	shared SharedSpend

	mu    sync.Mutex
	local map[spendKey]periodSpend
	// open is each grant's spend that the shared store did not confirm: a grant
	// never resets, so a lost charge would be lost for its whole life. Reads
	// add it, and the grant's next charge carries it to the store.
	open map[spendKey]*openSpend
}

// openSpend is spend that the shared store did not confirm.
type openSpend struct {
	// sent may be counted already, so each is sent again with its id and amount.
	sent []charge
	// waiting was never sent.
	waiting int64
	// sending is set while a call sends it, one for each key.
	sending bool
}

type charge struct {
	id     string
	micros int64
	late   bool // of a call that waited for its cost: id is the call's
}

func (o *openSpend) micros() int64 {
	if o == nil {
		return 0
	}
	sum := o.waiting
	for _, c := range o.sent {
		sum += c.micros
	}
	return sum
}

// SpentUnreadable is what Spent returns for a grant whose shared counter
// cannot be read: past any limit, so the grant fails closed.
const SpentUnreadable = math.MaxInt64

type spendKey struct{ org, key string }

type periodSpend struct {
	start  int64 // the period's start, Unix seconds
	micros int64
}

// NewSpend returns a spend store over shared, which may be nil.
func NewSpend(shared SharedSpend) *Spend {
	return &Spend{shared: shared, local: make(map[spendKey]periodSpend), open: make(map[spendKey]*openSpend)}
}

// storePeriod is the shared store's period for b: a grant's is the store's
// "total", one counter with no reset and no TTL (redisstate.budgetTTL), so
// it outlives the key, whose life the control plane bounds. A revoked or
// expired grant is refused at auth, so its counter is never read again.
func storePeriod(b Budget) string {
	if b.Period == PeriodGrant {
		return "total"
	}
	return b.Period
}

// Spent is what keyID spent in b's period that now falls in, in microdollars.
// A grant whose shared counter cannot be read reads as SpentUnreadable: its
// spend is the grant's whole life, which this replica's own count does not
// hold, so it fails closed.
//
// A resetting budget reads the larger of the shared counter and this
// replica's own count of the period (GWD2): a full store (Redis at its
// memory cap) refuses every charge but still answers reads and stays
// available, so its counter freezes while this replica's charges land only
// in its own count. With a healthy store the shared counter, which holds
// every replica's charges, is never the smaller.
func (s *Spend) Spent(orgID, keyID string, b Budget, now time.Time) int64 {
	if s.shared != nil {
		if s.shared.Available() {
			// Before the counter: a charge that is confirmed meanwhile is in both, not in none.
			s.mu.Lock()
			open := s.open[spendKey{orgID, keyID}].micros()
			s.mu.Unlock()
			if usd, _, ok := s.shared.GetSpend(orgID, spendLevel, keyID, storePeriod(b)); ok {
				micros := int64(math.Round(usd * 1_000_000))
				if !b.Resets() {
					return micros + open
				}
				return max(micros, s.localSpent(orgID, keyID, b, now))
			}
		}
		if !b.Resets() {
			return SpentUnreadable
		}
	}
	return s.localSpent(orgID, keyID, b, now)
}

// localSpent is this replica's own count of keyID's spend in b's period that
// now falls in.
func (s *Spend) localSpent(orgID, keyID string, b Budget, now time.Time) int64 {
	s.mu.Lock()
	defer s.mu.Unlock()
	if p := s.local[spendKey{orgID, keyID}]; p.start == b.PeriodStart(now).Unix() {
		return p.micros
	}
	return 0
}

// Record adds micros to keyID's spend in b's period.
func (s *Spend) Record(orgID, keyID string, b Budget, micros int64, now time.Time) {
	if micros <= 0 {
		return
	}
	k := spendKey{orgID, keyID}
	if s.shared != nil {
		if b.Resets() {
			s.send(k, b, charge{id: rand.Text(), micros: micros})
		} else {
			s.recordGrant(k, b, micros)
		}
	}
	s.recordLocal(k, b, micros, now)
}

// RecordLate is Record for the call id, which waited for its cost. With again another
// gateway, or this one before, may have counted it: then only the shared store gets it,
// which counts it once. It reports false when the budget may miss it.
func (s *Spend) RecordLate(id string, again bool, orgID, keyID string, b Budget, micros int64, now time.Time) bool {
	if micros <= 0 {
		return true
	}
	k, c := spendKey{orgID, keyID}, charge{id, micros, true}
	if !again {
		s.recordLocal(k, b, micros, now)
	}
	if s.shared == nil {
		return false
	}
	sent := s.send(k, b, c)
	if b.Resets() {
		return sent
	}
	s.mu.Lock()
	defer s.mu.Unlock()
	if sent {
		// The store has it now. While a call sends what is open, that call takes it out.
		if o := s.open[k]; o != nil && !o.sending {
			o.sent = slices.DeleteFunc(o.sent, func(x charge) bool { return x == c })
			if o.micros() == 0 {
				delete(s.open, k)
			}
		}
		return true
	}
	if s.open[k] == nil {
		s.open[k] = &openSpend{}
	}
	if !slices.Contains(s.open[k].sent, c) {
		s.open[k].sent = append(s.open[k].sent, c)
	}
	return true // the grant's next call sends it, and Spent has it until then
}

// recordLocal adds micros to this gateway's own count.
func (s *Spend) recordLocal(k spendKey, b Budget, micros int64, now time.Time) {
	start := b.PeriodStart(now).Unix()
	s.mu.Lock()
	defer s.mu.Unlock()
	p := s.local[k]
	if p.start != start { // a new period starts at zero
		p = periodSpend{start: start}
	}
	p.micros += micros
	s.local[k] = p
}

// send adds c to the shared store and reports whether the store confirmed it.
func (s *Spend) send(k spendKey, b Budget, c charge) bool {
	usd := float64(c.micros) / 1_000_000
	if c.late {
		return s.shared.RecordLateSpend(c.id, k.org, spendLevel, k.key, storePeriod(b), "", usd)
	}
	_, ok := s.shared.RecordSpendOnce(c.id, k.org, spendLevel, k.key, storePeriod(b), "", usd)
	return ok
}

// sendOpenFor is how long one call sends what other calls left open.
const sendOpenFor = 100 * time.Millisecond

// recordGrant sends micros at once when nothing is open. Else it leaves micros with what is
// open, and sends that when no other call does. What it does not send in sendOpenFor stays
// for the grant's next call, and Spent of this gateway counts it until then. A charge that
// is sent again after its id has left the store can count twice: over, never under, the
// grant's cap. That goes for the charge of a call that waited for its cost, too.
func (s *Spend) recordGrant(k spendKey, b Budget, micros int64) {
	s.mu.Lock()
	defer s.mu.Unlock()
	if s.open[k] == nil {
		c := charge{id: rand.Text(), micros: micros}
		if s.sendUnlocked(k, b, c) {
			return
		}
		if s.open[k] == nil {
			s.open[k] = &openSpend{}
		}
		s.open[k].sent = append(s.open[k].sent, c)
		return
	}
	o := s.open[k]
	o.waiting += micros
	if o.sending {
		return
	}
	o.sending = true
	defer func() { o.sending = false }()
	for start := time.Now(); ; {
		if len(o.sent) == 0 {
			if o.waiting == 0 {
				delete(s.open, k)
				return
			}
			o.sent, o.waiting = []charge{{id: rand.Text(), micros: o.waiting}}, 0
		}
		if !s.sendUnlocked(k, b, o.sent[0]) {
			return
		}
		o.sent = o.sent[1:]
		if o.micros() > 0 && time.Since(start) > sendOpenFor {
			return
		}
	}
}

// sendUnlocked is send for a caller that holds the lock, without the lock.
func (s *Spend) sendUnlocked(k spendKey, b Budget, c charge) bool {
	s.mu.Unlock()
	defer s.mu.Lock()
	return s.send(k, b, c)
}

// UnreachableSpend is the shared store of a replica whose configured store
// is not connected: never available, so a grant fails closed and a resetting
// budget counts on this replica.
type UnreachableSpend struct{}

func (UnreachableSpend) RecordSpendOnce(_, _, _, _, _, _ string, _ float64) (float64, bool) {
	return -1, false
}
func (UnreachableSpend) RecordLateSpend(_, _, _, _, _, _ string, _ float64) bool { return false }
func (UnreachableSpend) GetSpend(_, _, _, _ string) (float64, map[string]float64, bool) {
	return 0, nil, false
}
func (UnreachableSpend) Available() bool { return false }
