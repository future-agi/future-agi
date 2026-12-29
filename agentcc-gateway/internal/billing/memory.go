package billing

import (
	"context"
	"fmt"
	"sort"
	"strings"
	"sync"
	"time"
)

// MemoryLedger is a Ledger held in this process's memory, with the Redis
// ledger's semantics. Only a gateway with managed.require_redis=false uses
// it, which is for tests: every replica would otherwise keep its own balance
// (decision 6).
type MemoryLedger struct {
	mu                  sync.Mutex
	now                 func() time.Time
	overdraftMicros     int64
	orgs                map[string]*memOrg
	outboxOrgs          map[string]bool
	needsPush           map[string]bool
	catalogueQuarantine map[string]bool
}

type memOrg struct {
	acct       Account
	holds      map[string]int64
	holdExp    map[string]time.Time
	settled    map[string]time.Time // hold id → when the marker expires
	late       map[string]string    // hold id → the LateID of its settlement
	outbox     []map[string]string
	owned      map[string]*OwnedRequest
	quarantine map[string]bool
	uncovered  string // the hold id of the last uncovered call, which may have ended

	uncoveredUntil time.Time // ends its place when the hold has no expiry
	waiting        string    // the hold id of the last call that gave the place back (KeepWaiting)
	waitingNext    string    // the hold id of a call that waits too and still has the place
}

// NewMemoryLedger returns an empty in-memory ledger.
func NewMemoryLedger() *MemoryLedger {
	return &MemoryLedger{
		now:                 time.Now,
		catalogueQuarantine: map[string]bool{},
		orgs:                map[string]*memOrg{},
		outboxOrgs:          map[string]bool{},
		needsPush:           map[string]bool{},
	}
}

// SetMaxOverdraftMicros lets RESERVE take a balance down to -micros
// (managed.max_overdraft_usd). Call it before use.
func (l *MemoryLedger) SetMaxOverdraftMicros(micros int64) {
	l.mu.Lock()
	defer l.mu.Unlock()
	l.overdraftMicros = max(micros, 0)
}

// Kind is KindMemory.
func (l *MemoryLedger) Kind() string { return KindMemory }

func (l *MemoryLedger) org(id string) *memOrg {
	o := l.orgs[id]
	if o == nil {
		o = &memOrg{holds: map[string]int64{}, holdExp: map[string]time.Time{}, settled: map[string]time.Time{}, late: map[string]string{}, owned: map[string]*OwnedRequest{}, quarantine: map[string]bool{}}
		l.orgs[id] = o
	}
	return o
}

// Reserve implements Ledger.
func (l *MemoryLedger) Reserve(_ context.Context, org, holdID string, micros int64, ttl time.Duration, mode ReserveMode) (ReserveResult, error) {
	l.mu.Lock()
	defer l.mu.Unlock()
	o := l.org(org)
	if o.owned[holdID] != nil {
		return ReserveResult{}, ErrOwnership
	}
	now := l.now()
	if until, ok := o.settled[holdID]; ok && until.After(now) {
		return ReserveResult{}, fmt.Errorf("%w: hold already ended", ErrUnavailable)
	}
	if !o.acct.Exists {
		return ReserveResult{Status: ReserveNoAccount}, nil
	}
	o.sweep(now)
	micros = max(micros, 0)
	mode, uncovered := mode.Split()
	if _, held := o.holds[holdID]; held && mode != ReserveAdd {
		return ReserveResult{Status: ReserveOK, Account: o.acct}, nil
	}
	status := decideReserve(o.acct, micros, l.overdraftMicros)
	if status == ReserveOK && uncovered {
		if o.uncovered != holdID && o.uncoveredRuns(now) {
			return ReserveResult{Status: ReserveOneAtATime, Account: o.acct}, nil
		}
		o.uncovered, o.uncoveredUntil = holdID, now.Add(ttl)
	}
	if status == ReserveOK {
		o.holds[holdID] += micros
		o.holdExp[holdID] = now.Add(ttl)
		o.acct.HeldMicros += micros
	}
	return ReserveResult{Status: status, Account: o.acct}, nil
}

// uncoveredRuns reports whether the last uncovered call still holds. A dispatched
// owned hold has no expiry, so the place ends with the uncovered hold before it.
func (o *memOrg) uncoveredRuns(now time.Time) bool {
	_, held := o.holds[o.uncovered]
	until, expires := o.holdExp[o.uncovered]
	if !expires {
		until = o.uncoveredUntil
	}
	return held && until.After(now)
}

// KeepWaiting implements Ledger.
func (l *MemoryLedger) KeepWaiting(_ context.Context, org, holdID string, ttl time.Duration) (bool, error) {
	l.mu.Lock()
	defer l.mu.Unlock()
	o, now := l.org(org), l.now()
	until, held := o.holdExp[holdID]
	if !held {
		return false, nil
	}
	if keep := now.Add(ttl); keep.After(until) {
		o.holdExp[holdID] = keep
	}
	if o.uncovered == holdID {
		if o.waitingNext = holdID; !o.holdExp[o.waiting].After(now) {
			o.passPlace()
		}
	}
	return true, nil
}

// passPlace gives back the place of the call that waits and still has it, if any.
func (o *memOrg) passPlace() {
	if o.waitingNext != "" && o.uncovered == o.waitingNext {
		o.uncovered, o.waiting = "", o.waitingNext
	}
	o.waitingNext = ""
}

// maxMemorySettledMarkers bounds per-org settled hold id retention in the
// in-memory ledger so long-running processes without Redis stay bounded.
const maxMemorySettledMarkers = 100_000

// sweep releases up to SweepLimit holds that expired by now, oldest first,
// and evicts expired settled hold markers.
func (o *memOrg) sweep(now time.Time) {
	var expired []string
	for id, at := range o.holdExp {
		if !at.After(now) {
			expired = append(expired, id)
		}
	}
	sort.Slice(expired, func(i, j int) bool { return o.holdExp[expired[i]].Before(o.holdExp[expired[j]]) })
	if len(expired) > SweepLimit {
		expired = expired[:SweepLimit]
	}
	for _, id := range expired {
		o.release(id)
	}
	o.sweepSettled(now, maxMemorySettledMarkers)
}

// sweepSettled drops settled markers whose TTL has passed and trims the oldest
// remaining markers when the map still exceeds limit.
func (o *memOrg) sweepSettled(now time.Time, limit int) {
	for id, at := range o.settled {
		if !at.After(now) {
			delete(o.settled, id)
			delete(o.late, id)
		}
	}
	if limit <= 0 || len(o.settled) <= limit {
		return
	}
	ids := make([]string, 0, len(o.settled))
	for id := range o.settled {
		ids = append(ids, id)
	}
	sort.Slice(ids, func(i, j int) bool { return o.settled[ids[i]].Before(o.settled[ids[j]]) })
	for _, id := range ids[:len(ids)-limit] {
		delete(o.settled, id)
		delete(o.late, id)
	}
}

// release drops holdID's hold and returns its amount.
func (o *memOrg) release(holdID string) int64 {
	amt := o.holds[holdID]
	delete(o.holds, holdID)
	delete(o.holdExp, holdID)
	o.acct.HeldMicros = max(o.acct.HeldMicros-amt, 0)
	return amt
}

// ReleaseAdd gives back up to micros from holdID's active hold without ending
// the hold. Used when a fallback hop took an extra hold via ReserveAdd and was
// then skipped before dispatch.
func (l *MemoryLedger) ReleaseAdd(_ context.Context, org, holdID string, micros int64) (Account, error) {
	l.mu.Lock()
	defer l.mu.Unlock()
	o := l.org(org)
	if !o.acct.Exists || o.owned[holdID] != nil {
		return o.acct, nil
	}
	now := l.now()
	if until, ok := o.settled[holdID]; ok && until.After(now) {
		return o.acct, nil
	}
	cur, held := o.holds[holdID]
	if !held || micros <= 0 {
		return o.acct, nil
	}
	give := min(cur, micros)
	o.holds[holdID] = cur - give
	o.acct.HeldMicros = max(o.acct.HeldMicros-give, 0)
	return o.acct, nil
}

// Settle implements Ledger.
func (l *MemoryLedger) Settle(_ context.Context, org, holdID string, rec Settlement) (SettleResult, error) {
	return l.finish(org, holdID, rec.asSpend(), rec.BilledMicros)
}

// Void implements Ledger.
func (l *MemoryLedger) Void(_ context.Context, org, holdID string, rec Settlement) (SettleResult, error) {
	return l.finish(org, holdID, rec.AsVoid(), 0)
}

// finish is SETTLE and VOID: once per hold id, release the hold, add spend
// to spent when the account exists (0 for a void), and append the record.
func (l *MemoryLedger) finish(org, holdID string, rec Settlement, spend int64) (SettleResult, error) {
	l.mu.Lock()
	defer l.mu.Unlock()
	o := l.org(org)
	now := l.now()
	if owned := o.owned[holdID]; owned != nil {
		return l.finishOwnedMemory(o, org, holdID, rec)
	}
	if until, ok := o.settled[holdID]; ok && until.After(now) {
		late := o.late[holdID]
		if late != "" && late == rec.LateID {
			return SettleResult{Applied: true, AccountMissing: !o.acct.Exists, Account: o.acct}, nil
		}
		another := strings.HasPrefix(rec.LateID, MarkLateID) && !strings.HasPrefix(late, MarkLateID)
		if late == "" || another {
			return SettleResult{Account: o.acct}, nil
		}
		return SettleResult{Account: o.acct, Late: true, LateAge: SettledMarkerTTL - until.Sub(now)}, nil
	}
	if rec.LateID != "" {
		o.late[holdID] = rec.LateID
	}
	o.release(holdID)
	if o.waiting == holdID {
		o.passPlace()
	}
	missing := !o.acct.Exists
	clamped := false
	var platformLoss int64
	if !missing {
		spend = max(spend, 0)
		if rec.Kind == KindSpend && rec.Product != "" {
			// A managed tool spend is clamped to the room left after the hold is
			// released (the redis settle script's rule): the cut is the
			// platform's loss, on the record.
			if room := max(o.acct.GrantedMicros-o.acct.SpentMicros-o.acct.HeldMicros, 0); spend > room {
				platformLoss = spend - room
				rec.PlatformLossMicros += platformLoss
				rec.BilledMicros, spend, clamped = room, room, true
			}
		}
		o.acct.SpentMicros += spend
	}
	o.outbox = append(o.outbox, rec.FieldMap())
	o.settled[holdID] = now.Add(SettledMarkerTTL)
	if len(o.settled) > maxMemorySettledMarkers {
		o.sweepSettled(now, maxMemorySettledMarkers)
	}
	l.outboxOrgs[org] = true
	return SettleResult{Applied: true, AccountMissing: missing, Clamped: clamped, PlatformLossMicros: platformLoss, Account: o.acct}, nil
}

// Grant implements Ledger.
func (l *MemoryLedger) Grant(_ context.Context, org string, push GrantPush) (GrantResult, error) {
	l.mu.Lock()
	defer l.mu.Unlock()
	o := l.org(org)
	created := !o.acct.Exists
	if created {
		// A recreated account counts the holds still in flight as held.
		var held int64
		for _, amt := range o.holds {
			held += amt
		}
		o.acct = Account{Exists: true, HeldMicros: held}
	}
	applied := created || push.Version > o.acct.GrantedVersion
	if applied {
		o.acct.GrantedMicros, o.acct.GrantedVersion = push.GrantedTotalMicros, push.Version
	}
	o.acct.SpentMicros = max(o.acct.SpentMicros, push.SettledSpendFloorMicros)
	return GrantResult{Applied: applied, Account: o.acct}, nil
}

// Account implements Ledger.
func (l *MemoryLedger) Account(_ context.Context, org string) (Account, error) {
	l.mu.Lock()
	defer l.mu.Unlock()
	if o := l.orgs[org]; o != nil {
		return o.acct, nil
	}
	return Account{}, nil
}

// OutboxPending implements Ledger: nothing drains a memory outbox, so every
// record is pending.
func (l *MemoryLedger) OutboxPending(_ context.Context, org string) (int64, error) {
	l.mu.Lock()
	defer l.mu.Unlock()
	if o := l.orgs[org]; o != nil {
		return int64(len(o.outbox)), nil
	}
	return 0, nil
}

// MarkNeedsPush implements Ledger.
func (l *MemoryLedger) MarkNeedsPush(_ context.Context, org string) error {
	l.mu.Lock()
	defer l.mu.Unlock()
	l.needsPush[org] = true
	return nil
}

// Outbox returns a copy of the org's outbox records, oldest first.
func (l *MemoryLedger) Outbox(org string) []map[string]string {
	l.mu.Lock()
	defer l.mu.Unlock()
	o := l.orgs[org]
	if o == nil {
		return nil
	}
	out := make([]map[string]string, len(o.outbox))
	copy(out, o.outbox)
	return out
}

// NeedsPush reports whether the org is in the needs-push set.
func (l *MemoryLedger) NeedsPush(org string) bool {
	l.mu.Lock()
	defer l.mu.Unlock()
	return l.needsPush[org]
}

// HasOutboxOrg reports whether the org is in the outbox discovery set.
func (l *MemoryLedger) HasOutboxOrg(org string) bool {
	l.mu.Lock()
	defer l.mu.Unlock()
	return l.outboxOrgs[org]
}

// DropAccount deletes the org's account hash, as a Redis loss would.
func (l *MemoryLedger) DropAccount(org string) {
	l.mu.Lock()
	defer l.mu.Unlock()
	if o := l.orgs[org]; o != nil {
		o.acct, o.uncovered, o.waiting, o.waitingNext = Account{}, "", "", ""
	}
}
