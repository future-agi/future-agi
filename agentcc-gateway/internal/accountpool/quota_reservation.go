package accountpool

import (
	"crypto/rand"
	"encoding/hex"
	"time"
)

// DefaultQuotaReservationTTL bounds how long an unsettled reservation holds cap headroom, so a
// request that crashes or is abandoned never holds quota forever.
const DefaultQuotaReservationTTL = 10 * time.Minute

// maxReservedTokens is the most tokens one reservation holds. An estimate can be as large as the
// output limit its caller asks for, and a counter it is added to must not overflow.
const maxReservedTokens = int64(1) << 40

// QuotaReserver is implemented by shared stores (Redis) that can reserve cap headroom atomically
// across replicas. ReserveQuota returns handled=false when the store could not be reached, in which
// case the tracker falls back to its in-process (mutex-based) reservation.
type QuotaReserver interface {
	ReserveQuota(accountID, dayKey, monthKey, reservationID string, tokens int64, usd float64, tokenCap int64, usdCap float64, now time.Time, ttl time.Duration) (ok bool, handled bool)
	ReleaseQuota(accountID, reservationID string)
}

type quotaReservation struct {
	accountID string
	tokens    int64
	usd       float64
	expiresAt time.Time
	remote    bool
}

func newReservationID() string {
	var b [12]byte
	if _, err := rand.Read(b[:]); err != nil {
		return time.Now().UTC().Format("20060102T150405.000000000")
	}
	return hex.EncodeToString(b[:])
}

func (q *QuotaTracker) reservationTTL() time.Duration {
	if q.resvTTL > 0 {
		return q.resvTTL
	}
	return DefaultQuotaReservationTTL
}

// sweepExpiredReservationsLocked drops local reservations whose TTL has passed. Caller holds q.mu.
func (q *QuotaTracker) sweepExpiredReservationsLocked(now time.Time) {
	for id, r := range q.reservations {
		if now.Before(r.expiresAt) {
			continue
		}
		delete(q.reservations, id)
		if !r.remote {
			if st, ok := q.states[r.accountID]; ok {
				st.reservedTokens -= r.tokens
				st.reservedUSD -= r.usd
				if st.reservedTokens < 0 {
					st.reservedTokens = 0
				}
				if st.reservedUSD < 0 {
					st.reservedUSD = 0
				}
			}
		}
	}
}

// Reserve atomically checks acct's daily token cap and monthly USD cap against used + outstanding
// reservations and, when there is headroom, reserves the request's estimate before dispatch.
// An account is admitted while used + reserved is below each cap, so N concurrent requests can
// overshoot a cap by at most one request's estimate. A zero estimate still goes through the check,
// so an account already at its cap is refused. Accounts without caps are always admitted and get
// no reservation (""). The returned id must be passed to Settle or Release.
func (q *QuotaTracker) Reserve(acct *Account, estTokens int64, estUSD float64) (string, bool) {
	if q == nil || acct == nil || acct.ID == "" || (acct.DailyTokenCap <= 0 && acct.MonthlyUSDCap <= 0) {
		return "", true
	}
	if estTokens < 0 {
		estTokens = 0
	}
	estTokens = min(estTokens, maxReservedTokens)
	if estUSD < 0 {
		estUSD = 0
	}
	now := q.now()
	id := newReservationID()
	ttl := q.reservationTTL()

	q.mu.Lock()
	st := q.getOrCreateLocked(acct.ID, now)
	q.sweepExpiredReservationsLocked(now)
	day, month := st.dailyResetDay, st.monthlyResetMonth
	store := q.store
	q.mu.Unlock()

	if reserver, ok := store.(QuotaReserver); ok && reserver != nil {
		admitted, handled := reserver.ReserveQuota(acct.ID, day, month, id, estTokens, estUSD, acct.DailyTokenCap, acct.MonthlyUSDCap, now, ttl)
		if handled {
			if !admitted {
				return "", false
			}
			q.mu.Lock()
			q.reservations[id] = &quotaReservation{accountID: acct.ID, tokens: estTokens, usd: estUSD, expiresAt: now.Add(ttl), remote: true}
			q.mu.Unlock()
			return id, true
		}
	}

	// Local (single-process) reservation: refresh used counters from a durable store first so a
	// restart does not reset the cap, then check and reserve under one lock.
	var storedTokens int64
	var storedUSD float64
	haveStored := false
	if store != nil {
		storedTokens, storedUSD, haveStored = store.GetQuotaUsage(acct.ID, day, month)
	}
	q.mu.Lock()
	defer q.mu.Unlock()
	st = q.getOrCreateLocked(acct.ID, now)
	if haveStored && st.dailyResetDay == day {
		if storedTokens > st.dailyTokensUsed {
			st.dailyTokensUsed = storedTokens
		}
		if storedUSD > st.monthlyUSDUsed {
			st.monthlyUSDUsed = storedUSD
		}
	}
	if acct.DailyTokenCap > 0 && st.dailyTokensUsed+st.reservedTokens >= acct.DailyTokenCap {
		return "", false
	}
	if acct.MonthlyUSDCap > 0 && st.monthlyUSDUsed+st.reservedUSD >= acct.MonthlyUSDCap {
		return "", false
	}
	st.reservedTokens += estTokens
	st.reservedUSD += estUSD
	q.reservations[id] = &quotaReservation{accountID: acct.ID, tokens: estTokens, usd: estUSD, expiresAt: now.Add(ttl)}
	return id, true
}

// Release drops a reservation without recording usage (upstream error, failover, abandoned request).
// Unknown or empty ids are a no-op, so Release is safe to call more than once.
func (q *QuotaTracker) Release(reservationID string) {
	if q == nil || reservationID == "" {
		return
	}
	q.mu.Lock()
	r, ok := q.reservations[reservationID]
	if ok {
		delete(q.reservations, reservationID)
		if !r.remote {
			if st, found := q.states[r.accountID]; found {
				st.reservedTokens -= r.tokens
				st.reservedUSD -= r.usd
				if st.reservedTokens < 0 {
					st.reservedTokens = 0
				}
				if st.reservedUSD < 0 {
					st.reservedUSD = 0
				}
			}
		}
	}
	store := q.store
	q.mu.Unlock()
	if ok && r.remote {
		if reserver, isReserver := store.(QuotaReserver); isReserver && reserver != nil {
			reserver.ReleaseQuota(r.accountID, reservationID)
		}
	}
}

// ReleaseFor is Release for a reservation on accountID that another replica may have made: one this
// tracker does not know is dropped from the shared store. Without a shared store only the replica
// that made it can drop it, and it expires there after the reservation TTL.
func (q *QuotaTracker) ReleaseFor(accountID, reservationID string) {
	if q == nil || reservationID == "" {
		return
	}
	q.mu.RLock()
	_, known := q.reservations[reservationID]
	store := q.store
	q.mu.RUnlock()
	if known {
		q.Release(reservationID)
		return
	}
	if reserver, ok := store.(QuotaReserver); ok {
		reserver.ReleaseQuota(accountID, reservationID)
	}
}

// Settle records the request's actual usage against the reserved account and then releases the
// reservation. Usage is recorded before the reservation is dropped, so the account is never
// momentarily under-counted.
func (q *QuotaTracker) Settle(reservationID string, actualTokens int64, actualUSD float64) {
	if q == nil || reservationID == "" {
		return
	}
	q.mu.RLock()
	r, ok := q.reservations[reservationID]
	var accountID string
	if ok {
		accountID = r.accountID
	}
	q.mu.RUnlock()
	if !ok {
		return
	}
	q.RecordUsage(accountID, actualTokens, actualUSD)
	q.Release(reservationID)
}

// ReservationEstimate returns the tokens and USD a live reservation holds, which Settle records for
// a served request whose usage is not known. ok is false when the reservation is unknown.
func (q *QuotaTracker) ReservationEstimate(reservationID string) (tokens int64, usd float64, ok bool) {
	if q == nil || reservationID == "" {
		return 0, 0, false
	}
	q.mu.RLock()
	defer q.mu.RUnlock()
	r, ok := q.reservations[reservationID]
	if !ok {
		return 0, 0, false
	}
	return r.tokens, r.usd, true
}

// ReservationAccount returns the account a live reservation belongs to ("" when unknown).
func (q *QuotaTracker) ReservationAccount(reservationID string) string {
	if q == nil || reservationID == "" {
		return ""
	}
	q.mu.RLock()
	defer q.mu.RUnlock()
	if r, ok := q.reservations[reservationID]; ok {
		return r.accountID
	}
	return ""
}

// OpenReservations counts the reservations of accountID that were not settled or released yet,
// also those without an estimate, which hold nothing of a cap.
func (q *QuotaTracker) OpenReservations(accountID string) int {
	if q == nil {
		return 0
	}
	q.mu.RLock()
	defer q.mu.RUnlock()
	open := 0
	for _, r := range q.reservations {
		if r.accountID == accountID {
			open++
		}
	}
	return open
}
