package keyscope

import (
	"math"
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
	RecordSpend(org, level, key, period, model string, cost float64) (float64, bool)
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
	// unsent is each grant's spend the shared store failed to take: a grant
	// never resets, so a lost charge would be lost for its whole life. Reads
	// add it, and the grant's next charge carries it to the store.
	unsent map[spendKey]int64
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
	return &Spend{shared: shared, local: make(map[spendKey]periodSpend), unsent: make(map[spendKey]int64)}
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
			if usd, _, ok := s.shared.GetSpend(orgID, spendLevel, keyID, storePeriod(b)); ok {
				micros := int64(math.Round(usd * 1_000_000))
				if !b.Resets() {
					s.mu.Lock()
					micros += s.unsent[spendKey{orgID, keyID}]
					s.mu.Unlock()
					return micros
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
		send := micros
		if !b.Resets() {
			s.mu.Lock()
			send += s.unsent[k]
			delete(s.unsent, k)
			s.mu.Unlock()
		}
		// A reply lost after Redis applied the charge counts it twice: over,
		// never under, the grant's cap.
		if _, ok := s.shared.RecordSpend(orgID, spendLevel, keyID, storePeriod(b), "", float64(send)/1_000_000); !ok && !b.Resets() {
			s.mu.Lock()
			s.unsent[k] += send
			s.mu.Unlock()
		}
	}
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

// UnreachableSpend is the shared store of a replica whose configured store
// is not connected: never available, so a grant fails closed and a resetting
// budget counts on this replica.
type UnreachableSpend struct{}

func (UnreachableSpend) RecordSpend(_, _, _, _, _ string, _ float64) (float64, bool) {
	return -1, false
}
func (UnreachableSpend) GetSpend(_, _, _, _ string) (float64, map[string]float64, bool) {
	return 0, nil, false
}
func (UnreachableSpend) Available() bool { return false }
