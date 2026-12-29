package credits

import (
	"context"
	"crypto/rand"
	"fmt"
	"log/slog"
	"math"
	"net/http"
	"strconv"
	"sync"
	"sync/atomic"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/auth"
	"github.com/futureagi/agentcc-gateway/internal/budget"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
)

// RedisCreditBackend is an optional interface for Redis-backed managed-key
// credit balances.
type RedisCreditBackend interface {
	DeductMicros(keyID string, amount int64) (int64, bool)
	ForceDeductMicros(keyID string, amount int64) (int64, bool)
	GetBalance(keyID string) (int64, bool)
	Available() bool
}

// RedisKeyHoldBackend is an optional extension of RedisCreditBackend that
// supports atomic cross-replica pre-flight holds and refunds on managed keys.
type RedisKeyHoldBackend interface {
	ReserveMicros(keyID string, amount int64) (int64, bool)
	AddMicros(keyID string, amount int64) (int64, bool)
}

// RedisTTLKeyHoldBackend is an optional extension of RedisCreditBackend that
// backs managed-key holds with bounded Redis TTLs and idempotent settle/release
// so pod crashes never permanently deduct customer funds. Only SeedBalance makes
// a balance: settle and release answer exists=false for one that is not there.
type RedisTTLKeyHoldBackend interface {
	SeedBalance(keyID string, micros int64) (seeded, answered bool)
	ReserveKeyHold(keyID, holdID string, amount int64, ttl time.Duration) (int64, bool)
	SettleKeyHold(keyID, holdID string, actualMicros int64) (balance int64, exists, ok bool)
	ReleaseKeyHold(keyID, holdID string) (balance int64, exists, ok bool)
}

// RedisBalanceLookupBackend is an optional extension of RedisCreditBackend
// that atomically distinguishes an absent balance key from an explicit zero.
type RedisBalanceLookupBackend interface {
	LookupBalance(keyID string) (balance int64, exists bool, err error)
}

// RedisBalanceExistenceBackend is an optional extension of RedisCreditBackend
// for backends exposing HasBalance alongside GetBalance.
type RedisBalanceExistenceBackend interface {
	HasBalance(keyID string) (exists, ok bool)
}

type pendingKeySettle struct {
	holdID       string
	actualMicros int64
	// heldMicros is the hold that the store has for it until heldUntil.
	heldMicros int64
	heldUntil  time.Time
}

// keyFlushBatch is how many queued items are sent in one go: a key's calls wait
// for its lock meanwhile.
const (
	keyFlushBatch        = 16
	maxPendingKeyQueue   = 10_000
	keyHoldBalanceAbsent = -2 // matches redisstate.KeyHoldBalanceAbsent
)

type keyHoldState struct {
	mu                 sync.Mutex
	heldMicros         int64 // sum of active pod-local holds not yet settled or released
	pendingTTLReleases []string
	pendingTTLSettles  []pendingKeySettle
	releaseQueueCapped bool
	settleQueueCapped  bool

	// owedSeed / owedSeedMicros is the balance that this gateway could not seed
	// at its start, because the store did not answer. The first answer to the
	// seed, or the first balance that the store shows, ends it: when the store
	// loses a balance later, another gateway may have charged the key, and
	// nobody knows the right amount any more.
	owedSeed       bool
	owedSeedMicros int64
	balanceLost    bool // the store has no balance, and the log says so
}

func (s *keyHoldState) enqueueRelease(keyID, holdID string) {
	if len(s.pendingTTLReleases) >= maxPendingKeyQueue {
		s.pendingTTLReleases = append(s.pendingTTLReleases[1:], holdID)
		if !s.releaseQueueCapped {
			s.releaseQueueCapped = true
			slog.Warn("prepaid key: pending release queue reached capacity; dropping oldest release (Redis TTL will reclaim)",
				"key_id", keyID, "limit", maxPendingKeyQueue)
		}
		return
	}
	s.pendingTTLReleases = append(s.pendingTTLReleases, holdID)
}

func (s *keyHoldState) enqueueSettle(keyID string, item pendingKeySettle) {
	if len(s.pendingTTLSettles) >= maxPendingKeyQueue {
		s.pendingTTLSettles = append(s.pendingTTLSettles[1:], item)
		if !s.settleQueueCapped {
			s.settleQueueCapped = true
			slog.Error("prepaid key: pending settlement queue reached capacity; dropping oldest pending charge",
				"key_id", keyID, "limit", maxPendingKeyQueue)
		}
		return
	}
	s.pendingTTLSettles = append(s.pendingTTLSettles, item)
}

func (s *keyHoldState) queued() int {
	return len(s.pendingTTLSettles) + len(s.pendingTTLReleases)
}

// unbookedMicros is what the store's balance does not show yet of the queued
// charges: all of it, less the holds that the store still has.
func (s *keyHoldState) unbookedMicros() (sum int64) {
	now := time.Now()
	for _, item := range s.pendingTTLSettles {
		if now.Before(item.heldUntil) {
			sum += max(item.actualMicros-item.heldMicros, 0)
		} else {
			sum += item.actualMicros
		}
	}
	return sum
}

// noBalance notes that the store has no balance for the key: the holds of the
// queued charges are gone with it. It logs once for each loss.
func (s *keyHoldState) noBalance(keyID string, hasCreditBalance bool) {
	for i := range s.pendingTTLSettles {
		s.pendingTTLSettles[i].heldMicros = 0
	}
	if s.owedSeed || s.balanceLost {
		return
	}
	s.balanceLost = true
	if !hasCreditBalance {
		slog.Error("prepaid key: key has no credit_balance configured and no balance in Redis; its calls get 503 credit_state_unavailable until a balance is configured or topped up",
			"key_id", keyID, "queued_charges", len(s.pendingTTLSettles), "queued_micros", s.unbookedMicros())
		return
	}
	slog.Error("prepaid key: Redis has no balance for this key; its calls get 503 credit_state_unavailable until Redis is restored from a backup or a gateway is restarted. "+
		"A restart forgets earlier spend and the charges that wait in that gateway.",
		"key_id", keyID, "queued_charges", len(s.pendingTTLSettles), "queued_micros", s.unbookedMicros())
}

// setKeyBalance copies the store's balance, less the charges that it does not
// show yet, to the local key.
func (p *Plugin) setKeyBalance(key *auth.APIKey, state *keyHoldState, bal int64) int64 {
	state.owedSeed, state.owedSeedMicros, state.balanceLost = false, 0, false
	bal -= p.unrecordedMicros(key.ID) + state.unbookedMicros()
	key.SetBalanceMicros(bal)
	return bal
}

// keyHoldTTLFor is how long the Redis hold of the call under ctx lives when it is
// neither settled nor released.
func (p *Plugin) keyHoldTTLFor(ctx context.Context) time.Duration {
	if p.keyHoldTTL > 0 {
		return p.keyHoldTTL
	}
	return budget.HoldTTL(ctx, p.maxCallTime)
}

// SetMaxCallTime gives the plugin the longest that a call may run, for the holds of
// calls without a deadline; set it before the gateway serves.
func (p *Plugin) SetMaxCallTime(d time.Duration) { p.maxCallTime = d }

// SetKeyHoldTTL overrides the TTL applied to Redis managed-key holds.
func (p *Plugin) SetKeyHoldTTL(ttl time.Duration) {
	p.keyHoldTTL = ttl
}

func (p *Plugin) nextKeyHoldID(rc *models.RequestContext) string {
	if rc != nil && rc.RequestID != "" {
		return fmt.Sprintf("%s-%d", rc.RequestID, p.keyHoldSeq.Add(1))
	}
	return "kh-" + rand.Text() // no other gateway on this ledger may have it
}

func (p *Plugin) keyHoldStateFor(keyID string) *keyHoldState {
	if v, ok := p.keyHolds.Load(keyID); ok {
		return v.(*keyHoldState)
	}
	v, _ := p.keyHolds.LoadOrStore(keyID, &keyHoldState{})
	return v.(*keyHoldState)
}

// managedKey returns rc's key when it is a managed key (key_type managed)
// with its own prepaid balance, else nil.
func (p *Plugin) managedKey(rc *models.RequestContext) (*auth.APIKey, string) {
	if p.keyStore == nil || rc.Metadata["key_type"] != "managed" {
		return nil, ""
	}
	keyID := rc.Metadata["auth_key_id"]
	if keyID == "" {
		return nil, ""
	}
	return p.keyStore.Get(keyID), keyID
}

func errKeyCreditsExhausted(balanceUSD float64) *models.APIError {
	return (&models.APIError{
		Status:  http.StatusPaymentRequired,
		Type:    "insufficient_credits",
		Code:    "payment_required",
		Message: fmt.Sprintf("Insufficient credits. Current balance: $%.4f. Top up to continue.", balanceUSD),
	}).MarkLimitRefusal()
}

func errKeyCreditStateUnavailable() *models.APIError {
	return &models.APIError{
		Status:  http.StatusServiceUnavailable,
		Type:    "credit_state_unavailable",
		Code:    "service_unavailable",
		Message: "Credit balance state is temporarily unavailable. Retry shortly.",
	}
}

// lookupRedisBalance reads a managed key's Redis balance while distinguishing
// an absent key (exists=false, readable=true) from an explicit zero balance
// (balance=0, exists=true, readable=true) and from a Redis outage
// (readable=false).
func (p *Plugin) lookupRedisBalance(keyID string) (balance int64, exists bool, readable bool) {
	if p.redisCredit == nil || !p.redisCredit.Available() {
		return -1, false, false
	}
	if lookup, ok := p.redisCredit.(RedisBalanceLookupBackend); ok {
		bal, ex, err := lookup.LookupBalance(keyID)
		if err != nil {
			return -1, false, false
		}
		return bal, ex, true
	}
	if checker, ok := p.redisCredit.(RedisBalanceExistenceBackend); ok {
		ex, ok := checker.HasBalance(keyID)
		if !ok {
			return -1, false, false
		}
		if !ex {
			return 0, false, true
		}
	}
	bal, ok := p.redisCredit.GetBalance(keyID)
	if !ok {
		return -1, false, false
	}
	return bal, true, true
}

// estimateKeyHoldMicros computes the pre-flight hold amount in micro-dollars for
// a managed-key request so concurrent bursts cannot drive the balance negative.
func (p *Plugin) estimateKeyHoldMicros(rc *models.RequestContext) int64 {
	prices := p.prices
	if p.ownKeyPrices != nil && rc.Metadata["billing_mode"] != models.BillingModeManaged {
		prices = p.ownKeyPrices
	}
	if prices != nil && (rc.Request != nil || rc.Model != "") {
		if est := p.estimateAt(rc, rc.Provider, modelOf(rc), prices); est.Priced && est.Micros > 0 {
			return est.Micros
		}
	}
	if rc.Billing.HoldMicros > 0 {
		return rc.Billing.HoldMicros
	}
	if raw := rc.Metadata["billing_estimate"]; raw != "" {
		if usd, err := strconv.ParseFloat(raw, 64); err == nil && usd > 0 {
			if m := models.SpendMicros(usd); m > 0 {
				return m
			}
		}
	}
	// Always hold at least 1 micro-dollar when unpriced so even a minimal
	// balance serializes concurrent requests atomically.
	return 1
}

// checkKeyBalance atomically checks a managed key's available balance and places
// a pre-flight reservation before upstream dispatch so concurrent bursts cannot
// overdraft the key. Redis is authoritative across replicas when reachable.
func (p *Plugin) checkKeyBalance(ctx context.Context, rc *models.RequestContext) pipeline.PluginResult {
	key, keyID := p.managedKey(rc)
	if key == nil {
		return pipeline.ResultContinue()
	}

	state := p.keyHoldStateFor(keyID)
	state.mu.Lock()
	defer state.mu.Unlock()

	if len(state.pendingTTLSettles) >= maxPendingKeyQueue {
		return pipeline.ResultError(errKeyCreditStateUnavailable())
	}

	holdMicros := p.estimateKeyHoldMicros(rc)

	var balanceMicros int64
	redisReadable := false
	if p.redisCredit != nil && p.redisCredit.Available() {
		p.flushUnrecordedLocked(keyID, state, keyFlushBatch)
		if redisBal, exists, readable := p.lookupRedisBalance(keyID); readable {
			if !exists {
				// Key is absent from Redis (unseeded/evicted/restarted store):
				// fail closed rather than conflating missing state with a $0
				// balance or trusting a potentially stale pod-local copy.
				state.noBalance(keyID, key.BalanceMicros() > 0)
				return pipeline.ResultError(errKeyCreditStateUnavailable())
			}
			// Charges the store refused (a full noeviction Redis) are not in
			// its balance yet: count them, so the key never spends past it.
			balanceMicros = p.setKeyBalance(key, state, redisBal)
			redisReadable = true
		}
	}
	if !redisReadable {
		balanceMicros = key.BalanceMicros()
	}

	availMicros := balanceMicros - state.heldMicros
	if availMicros <= 0 || availMicros < holdMicros {
		return pipeline.ResultError(errKeyCreditsExhausted(auth.MicrosToUSD(availMicros)))
	}

	var holdID string
	// Prefer TTL-tracked Redis holds so pod crashes cannot permanently deduct
	// customer funds; fall back to legacy ReserveMicros or local hold.
	if redisReadable {
		if ttlHolder, ok := p.redisCredit.(RedisTTLKeyHoldBackend); ok {
			// Kept also when no answer comes: Redis may have taken the hold.
			holdID = p.nextKeyHoldID(rc)
			ttl := p.keyHoldTTLFor(ctx)
			rc.Billing.KeyHoldUntil = time.Now().Add(ttl)
			if newBal, ok := ttlHolder.ReserveKeyHold(keyID, holdID, holdMicros, ttl); ok {
				if newBal == keyHoldBalanceAbsent {
					state.noBalance(keyID, key.BalanceMicros() > 0)
					return pipeline.ResultError(errKeyCreditStateUnavailable())
				}
				if newBal < 0 {
					return pipeline.ResultError(errKeyCreditsExhausted(auth.MicrosToUSD(availMicros)))
				}
				p.setKeyBalance(key, state, newBal)
				rc.Billing.KeyHoldKeyID = keyID
				rc.Billing.KeyHoldID = holdID
				rc.Billing.KeyHoldMicros = holdMicros
				rc.Billing.KeyHoldInRedis = true
				rc.AddFinalizer(func() { p.releaseKeyHold(rc) })
				return pipeline.ResultContinue()
			}
		} else if holder, ok := p.redisCredit.(RedisKeyHoldBackend); ok {
			if newBal, ok := holder.ReserveMicros(keyID, holdMicros); ok {
				if newBal < 0 {
					return pipeline.ResultError(errKeyCreditsExhausted(auth.MicrosToUSD(availMicros)))
				}
				key.SetBalanceMicros(newBal)
				rc.Billing.KeyHoldKeyID = keyID
				rc.Billing.KeyHoldID = ""
				rc.Billing.KeyHoldMicros = holdMicros
				rc.Billing.KeyHoldInRedis = true
				rc.AddFinalizer(func() { p.releaseKeyHold(rc) })
				return pipeline.ResultContinue()
			}
		}
	}

	state.heldMicros += holdMicros
	rc.Billing.KeyHoldKeyID = keyID
	rc.Billing.KeyHoldID = holdID
	rc.Billing.KeyHoldMicros = holdMicros
	rc.Billing.KeyHoldInRedis = false
	rc.AddFinalizer(func() { p.releaseKeyHold(rc) })
	return pipeline.ResultContinue()
}

// releaseKeyHold idempotently releases an unsettled managed-key pre-flight hold
// on cancel, error, panic, cache hit, or zero-cost completion.
func (p *Plugin) releaseKeyHold(rc *models.RequestContext) {
	if rc == nil || rc.Billing.KeyHoldMicros <= 0 || rc.Billing.KeyHoldKeyID == "" {
		return
	}
	keyID := rc.Billing.KeyHoldKeyID
	state := p.keyHoldStateFor(keyID)
	state.mu.Lock()
	defer state.mu.Unlock()

	holdMicros := rc.Billing.KeyHoldMicros
	if holdMicros <= 0 {
		return
	}
	holdID := rc.Billing.KeyHoldID
	inRedis := rc.Billing.KeyHoldInRedis
	rc.Billing.KeyHoldMicros = 0
	rc.Billing.KeyHoldKeyID = ""
	rc.Billing.KeyHoldID = ""
	rc.Billing.KeyHoldInRedis = false

	if !inRedis {
		state.heldMicros = max(state.heldMicros-holdMicros, 0)
	}
	if holdID != "" {
		if ttlHolder, ok := p.redisCredit.(RedisTTLKeyHoldBackend); ok {
			newBal, exists, ok := ttlHolder.ReleaseKeyHold(keyID, holdID)
			if exists {
				if key := p.keyStore.Get(keyID); key != nil {
					p.setKeyBalance(key, state, newBal)
				}
				return
			}
			if ok {
				k := p.keyStore.Get(keyID)
				state.noBalance(keyID, k != nil && k.BalanceMicros() > 0)
			} else {
				// Queue idempotent TTL hold release for retry once Redis recovers
				// (and TTL guarantees automatic reclamation even if this pod dies).
				state.enqueueRelease(keyID, holdID)
			}
			if key := p.keyStore.Get(keyID); key != nil && inRedis {
				key.AddMicros(holdMicros)
			}
			return
		}
	}
	if inRedis {
		if holder, ok := p.redisCredit.(RedisKeyHoldBackend); ok && p.redisCredit.Available() {
			if newBal, ok := holder.AddMicros(keyID, holdMicros); ok {
				if key := p.keyStore.Get(keyID); key != nil {
					key.SetBalanceMicros(newBal)
				}
				return
			}
		}
		// Redis unreachable or refused write: record negative unrecorded delta
		// (pending refund) so flushUnrecordedLocked replays AddMicros and
		// checkKeyBalance never clobbers the customer's refunded balance.
		p.addUnrecorded(keyID, -holdMicros)
		if key := p.keyStore.Get(keyID); key != nil {
			key.AddMicros(holdMicros)
		}
	}
}

// chargeKey reconciles a managed key's pre-flight hold against actual spend.
// A cache hit made no upstream call, releases any hold, and is never charged.
func (p *Plugin) chargeKey(rc *models.RequestContext) pipeline.PluginResult {
	key, keyID := p.managedKey(rc)
	if key == nil {
		return pipeline.ResultContinue()
	}
	if rc.Flags.CacheHit {
		p.releaseKeyHold(rc)
		return pipeline.ResultContinue()
	}
	costUSD, err := strconv.ParseFloat(rc.Metadata["cost"], 64)
	if err != nil || costUSD <= 0 {
		p.releaseKeyHold(rc)
		return pipeline.ResultContinue()
	}
	// credits_used reports what is deducted, not the raw cost: a cost below
	// half a micro-dollar is deducted as one micro-dollar, and a huge cost
	// saturates at models.MaxSpendMicros.
	micros := models.SpendMicros(costUSD)

	state := p.keyHoldStateFor(keyID)
	state.mu.Lock()
	defer state.mu.Unlock()

	// Consume any pre-flight hold atomically alongside the settlement deduction.
	holdMicros := rc.Billing.KeyHoldMicros
	holdID := rc.Billing.KeyHoldID
	inRedis := rc.Billing.KeyHoldInRedis
	rc.Billing.KeyHoldMicros = 0
	rc.Billing.KeyHoldKeyID = ""
	rc.Billing.KeyHoldID = ""
	rc.Billing.KeyHoldInRedis = false

	if !inRedis && holdMicros > 0 {
		state.heldMicros = max(state.heldMicros-holdMicros, 0)
	}

	// The store books a hold id once, also when it has no hold for it. So a
	// charge whose answer was lost, or that was sent twice, counts once.
	if ttlHolder, ok := p.redisCredit.(RedisTTLKeyHoldBackend); ok {
		if holdID == "" {
			holdID = p.nextKeyHoldID(rc)
		}
		remaining := 0.0
		if bal, exists, ok := ttlHolder.SettleKeyHold(keyID, holdID, micros); exists {
			remaining = auth.MicrosToUSD(p.setKeyBalance(key, state, bal))
		} else {
			if !inRedis {
				holdMicros = 0 // it may not be there: count the whole charge
			}
			state.enqueueSettle(keyID, pendingKeySettle{
				holdID: holdID, actualMicros: micros,
				heldMicros: holdMicros, heldUntil: rc.Billing.KeyHoldUntil})
			if ok {
				state.noBalance(keyID, key.BalanceMicros() > 0)
			}
			if micros >= holdMicros {
				remaining = key.DeductMicros(micros - holdMicros)
			} else {
				remaining = key.AddMicros(holdMicros - micros)
			}
		}
		rc.Metadata["credits_used"] = fmt.Sprintf("%.6f", auth.MicrosToUSD(micros))
		rc.Metadata["credits_remaining"] = fmt.Sprintf("%.6f", remaining)
		return pipeline.ResultContinue()
	}

	if inRedis && holdMicros > 0 {
		delta := micros - holdMicros
		var finalBal int64
		reconciled := false
		if p.redisCredit != nil && p.redisCredit.Available() {
			switch {
			case delta == 0:
				if bal, exists, readable := p.lookupRedisBalance(keyID); readable && exists {
					finalBal, reconciled = bal, true
				}
			case delta > 0:
				if bal, ok := p.redisCredit.ForceDeductMicros(keyID, delta); ok {
					finalBal, reconciled = bal, true
				}
			case delta < 0:
				if holder, ok := p.redisCredit.(RedisKeyHoldBackend); ok {
					if bal, ok := holder.AddMicros(keyID, -delta); ok {
						finalBal, reconciled = bal, true
					}
				}
			}
		}
		if reconciled {
			key.SetBalanceMicros(finalBal)
			rc.Metadata["credits_used"] = fmt.Sprintf("%.6f", auth.MicrosToUSD(micros))
			rc.Metadata["credits_remaining"] = fmt.Sprintf("%.6f", auth.MicrosToUSD(finalBal))
			return pipeline.ResultContinue()
		}
		// Redis write failed on reconciliation delta: track signed delta so
		// neither debits (>0) nor unused-hold refunds (<0) are silently lost.
		if delta > 0 {
			p.addUnrecorded(keyID, delta)
			newBalUSD := key.DeductMicros(delta)
			rc.Metadata["credits_used"] = fmt.Sprintf("%.6f", auth.MicrosToUSD(micros))
			rc.Metadata["credits_remaining"] = fmt.Sprintf("%.6f", newBalUSD)
		} else if delta < 0 {
			p.addUnrecorded(keyID, delta)
			newBalUSD := key.AddMicros(-delta)
			rc.Metadata["credits_used"] = fmt.Sprintf("%.6f", auth.MicrosToUSD(micros))
			rc.Metadata["credits_remaining"] = fmt.Sprintf("%.6f", newBalUSD)
		} else {
			rc.Metadata["credits_used"] = fmt.Sprintf("%.6f", auth.MicrosToUSD(micros))
			rc.Metadata["credits_remaining"] = fmt.Sprintf("%.6f", auth.MicrosToUSD(key.BalanceMicros()))
		}
		return pipeline.ResultContinue()
	}

	// Write-through: unconditionally deduct from Redis (shared), then sync
	// local. ForceDeductMicros is used because the request already completed:
	// spend is recorded even if the balance dropped to zero since the check.
	if p.redisCredit != nil && p.redisCredit.Available() {
		if redisBal, ok := p.redisCredit.ForceDeductMicros(keyID, micros); ok {
			key.SetBalanceMicros(redisBal)
			rc.Metadata["credits_used"] = fmt.Sprintf("%.6f", auth.MicrosToUSD(micros))
			rc.Metadata["credits_remaining"] = fmt.Sprintf("%.6f", auth.MicrosToUSD(redisBal))
			return pipeline.ResultContinue()
		}
	}

	// Fallback: local-only deduction. With a store that refused the write,
	// the charge is kept until the store takes it (flushUnrecorded).
	if p.redisCredit != nil {
		p.addUnrecorded(keyID, micros)
	}
	newBalance := key.DeductMicros(micros)
	rc.Metadata["credits_used"] = fmt.Sprintf("%.6f", auth.MicrosToUSD(micros))
	rc.Metadata["credits_remaining"] = fmt.Sprintf("%.6f", newBalance)
	return pipeline.ResultContinue()
}

// unrecorded holds, per managed key, the micro-dollars charged while the
// Redis store refused the deduct (OME-1159: a noeviction Redis at its memory
// cap refuses writes while reads still answer).
func (p *Plugin) unrecordedMicros(keyID string) int64 {
	if v, ok := p.unrecorded.Load(keyID); ok {
		return v.(*atomic.Int64).Load()
	}
	return 0
}

func (p *Plugin) addUnrecorded(keyID string, micros int64) {
	v, _ := p.unrecorded.LoadOrStore(keyID, new(atomic.Int64))
	v.(*atomic.Int64).Add(micros)
}

// flushUnrecorded writes a key's unrecorded charges/refunds and pending TTL
// hold settlements/releases to the store once it takes writes again. Uses
// atomic Swap(0) under per-key serialization so concurrent callers can never
// double-deduct or double-refund.
func (p *Plugin) flushUnrecorded(keyID string) {
	state := p.keyHoldStateFor(keyID)
	state.mu.Lock()
	defer state.mu.Unlock()
	p.flushUnrecordedLocked(keyID, state, math.MaxInt)
}

// SeedKeyBalances gives the store the balance of each managed key that has none
// there: never over a balance that another replica or real traffic already set.
// A seed without an answer is sent again at the key's next check or by the
// replay, before the charges that wait.
func (p *Plugin) SeedKeyBalances() {
	store, ok := p.redisCredit.(RedisTTLKeyHoldBackend)
	if !ok {
		return
	}
	seeded, owed := 0, 0
	for _, key := range p.keyStore.List() {
		micros := key.BalanceMicros()
		if !key.IsManaged() || micros < 0 {
			continue
		}
		set, answered := store.SeedBalance(key.ID, micros)
		if set {
			seeded++
		}
		if !answered {
			owed++
			state := p.keyHoldStateFor(key.ID)
			state.mu.Lock()
			state.owedSeed = true
			state.owedSeedMicros = micros
			state.mu.Unlock()
			slog.Warn("prepaid key: Redis did not answer at the start; key will be seeded when Redis answers",
				"key_id", key.ID, "configured_balance_usd", auth.MicrosToUSD(micros))
		}
	}
	if seeded > 0 {
		slog.Info("seeded credit balances into redis", "count", seeded)
	}
	if owed > 0 {
		slog.Warn("prepaid keys: Redis did not answer at the start; each key without a balance there gets its credit_balance when Redis answers", "count", owed)
	}
}

// flushUnrecordedLocked sends an owed seed and at most limit queued items.
func (p *Plugin) flushUnrecordedLocked(keyID string, state *keyHoldState, limit int) {
	if p.redisCredit == nil || !p.redisCredit.Available() {
		return
	}
	if ttlHolder, ok := p.redisCredit.(RedisTTLKeyHoldBackend); ok && state != nil {
		if state.owedSeed {
			micros := state.owedSeedMicros
			seeded, answered := ttlHolder.SeedBalance(keyID, micros)
			if !answered {
				return
			}
			state.owedSeed, state.owedSeedMicros = false, 0
			if seeded {
				slog.Warn("prepaid key: Redis had no balance for this key when it answered again; the key starts at its credit_balance, without earlier spend",
					"key_id", keyID, "balance_usd", auth.MicrosToUSD(micros))
			}
		}
		// Stop at the first refusal: a check waits for this, and a store that
		// refuses one write refuses the next.
		for ; len(state.pendingTTLReleases) > 0; limit-- {
			if limit == 0 {
				return
			}
			// Without a balance there is nothing to give the hold back to.
			if _, _, ok := ttlHolder.ReleaseKeyHold(keyID, state.pendingTTLReleases[0]); !ok {
				return
			}
			state.pendingTTLReleases = state.pendingTTLReleases[1:]
		}
		for ; len(state.pendingTTLSettles) > 0; limit-- {
			if limit == 0 {
				return
			}
			item := state.pendingTTLSettles[0]
			_, exists, ok := ttlHolder.SettleKeyHold(keyID, item.holdID, item.actualMicros)
			if !ok {
				return
			}
			if !exists {
				k := p.keyStore.Get(keyID)
				state.noBalance(keyID, k != nil && k.BalanceMicros() > 0) // the charge waits for one
				return
			}
			state.balanceLost = false
			state.pendingTTLSettles = state.pendingTTLSettles[1:]
		}
		state.pendingTTLReleases, state.pendingTTLSettles = nil, nil // free the arrays
		state.releaseQueueCapped, state.settleQueueCapped = false, false
	}
	v, ok := p.unrecorded.Load(keyID)
	if !ok {
		return
	}
	pending := v.(*atomic.Int64)
	amount := pending.Swap(0)
	if amount == 0 {
		return
	}
	if amount > 0 {
		if _, ok := p.redisCredit.ForceDeductMicros(keyID, amount); !ok {
			// Store still refusing writes: restore pending amount so nothing is lost.
			pending.Add(amount)
		}
		return
	}
	// amount < 0: pending unused-hold refund owed back to the customer in Redis.
	if holder, ok := p.redisCredit.(RedisKeyHoldBackend); ok {
		if _, ok := holder.AddMicros(keyID, -amount); !ok {
			pending.Add(amount)
		}
		return
	}
	pending.Add(amount)
}

// startKeyReplay sends queued charges and releases again every keyReplayEvery
// until ctx or stopKeyReplay ends it. The store remembers a booked hold id for
// an hour, so a queued charge must not wait for the key's next call.
func (p *Plugin) startKeyReplay(ctx context.Context) {
	p.keyReplayMu.Lock()
	defer p.keyReplayMu.Unlock()
	if p.keyReplayDone != nil || p.redisCredit == nil {
		return
	}
	ctx, p.keyReplayCancel = context.WithCancel(ctx)
	done := make(chan struct{})
	p.keyReplayDone = done
	go func() {
		defer close(done)
		tick := time.NewTicker(p.keyReplayEvery)
		defer tick.Stop()
		for {
			select {
			case <-ctx.Done():
				return
			case <-tick.C:
				p.replayQueuedKeys(ctx)
			}
		}
	}()
}

// stopKeyReplay ends the replay and waits for the batch it is at, or for ctx.
func (p *Plugin) stopKeyReplay(ctx context.Context) {
	p.keyReplayMu.Lock()
	defer p.keyReplayMu.Unlock()
	if p.keyReplayDone == nil {
		return
	}
	p.keyReplayCancel()
	select {
	case <-p.keyReplayDone:
	case <-ctx.Done():
	}
	p.keyReplayDone = nil
}

// replayQueuedKeys flushes the keys that have something queued or are owed a
// seed, each under its own lock, which it gives back after each batch. It logs
// how many items the store still did not take. Charges that wait for a lost
// balance have their own log line.
func (p *Plugin) replayQueuedKeys(ctx context.Context) {
	waiting := 0
	p.keyHolds.Range(func(k, v any) bool {
		keyID, state := k.(string), v.(*keyHoldState)
		for more := true; more; {
			if ctx.Err() != nil {
				return false
			}
			state.mu.Lock()
			before := state.queued()
			if before > 0 || state.owedSeed || p.unrecordedMicros(keyID) != 0 {
				p.flushUnrecordedLocked(keyID, state, keyFlushBatch)
			}
			left, lost := state.queued(), state.balanceLost
			state.mu.Unlock()
			if more = left > 0 && left < before; !more && !lost {
				waiting += left
			}
		}
		return true
	})
	if waiting > 0 {
		slog.Warn("prepaid keys: Redis does not take charges and releases; they wait in memory", "waiting", waiting)
	}
}

// DrainSummary reports the counts from flushing buffered managed-key credit
// state to Redis during graceful shutdown.
type DrainSummary struct {
	KeysAttempted               int
	UnrecordedFlushed           int
	UnrecordedRemaining         int
	PendingTTLReleasesFlushed   int
	PendingTTLReleasesRemaining int
	PendingTTLSettlesFlushed    int
	PendingTTLSettlesRemaining  int
	OrgSettlementsFlushed       int
	OrgSettlementsRemaining     int
	TimedOut                    bool
}

// Drain flushes buffered managed-key unrecorded deductions/refunds and pending
// TTL hold releases/settlements to the Redis credit backend, then the org
// ledger's pending settlements and voids, before process shutdown, stopping
// promptly if ctx is cancelled.
func (p *Plugin) Drain(ctx context.Context) DrainSummary {
	var summary DrainSummary
	if p == nil {
		return summary
	}
	if ctx == nil {
		ctx = context.Background()
	}
	p.stopKeyReplay(ctx) // what it sends is missing in the summary
	p.stopLateCosts(ctx)

	seen := make(map[string]struct{})
	var keys []string
	addKey := func(id string) {
		if _, ok := seen[id]; !ok {
			seen[id] = struct{}{}
			keys = append(keys, id)
		}
	}
	p.unrecorded.Range(func(k, _ any) bool {
		if id, ok := k.(string); ok {
			addKey(id)
		}
		return true
	})
	p.keyHolds.Range(func(k, _ any) bool {
		if id, ok := k.(string); ok {
			addKey(id)
		}
		return true
	})

	for i, keyID := range keys {
		if ctx != nil && ctx.Err() != nil {
			summary.TimedOut = true
			for _, remID := range keys[i:] {
				state := p.keyHoldStateFor(remID)
				state.mu.Lock()
				if p.unrecordedMicros(remID) != 0 {
					summary.UnrecordedRemaining++
				}
				summary.PendingTTLReleasesRemaining += len(state.pendingTTLReleases)
				summary.PendingTTLSettlesRemaining += len(state.pendingTTLSettles)
				state.mu.Unlock()
			}
			break
		}
		summary.KeysAttempted++
		state := p.keyHoldStateFor(keyID)
		state.mu.Lock()
		hadUnrecorded := p.unrecordedMicros(keyID) != 0
		relBefore := len(state.pendingTTLReleases)
		settleBefore := len(state.pendingTTLSettles)

		// The flush stops at a refusal, and what stays here is lost: go on
		// until three tries in a row send nothing.
		for failed := 0; failed < 3; {
			before := state.queued()
			p.flushUnrecordedLocked(keyID, state, keyFlushBatch)
			if state.queued() == 0 {
				break
			}
			if ctx.Err() != nil {
				summary.TimedOut = true
				break
			}
			if state.queued() == before {
				failed++
			} else {
				failed = 0
			}
		}

		hasUnrecordedAfter := p.unrecordedMicros(keyID) != 0
		relAfter := len(state.pendingTTLReleases)
		settleAfter := len(state.pendingTTLSettles)
		state.mu.Unlock()

		if hadUnrecorded && !hasUnrecordedAfter {
			summary.UnrecordedFlushed++
		} else if hasUnrecordedAfter {
			summary.UnrecordedRemaining++
		}
		if relBefore > relAfter {
			summary.PendingTTLReleasesFlushed += relBefore - relAfter
		}
		summary.PendingTTLReleasesRemaining += relAfter
		if settleBefore > settleAfter {
			summary.PendingTTLSettlesFlushed += settleBefore - settleAfter
		}
		summary.PendingTTLSettlesRemaining += settleAfter
	}

	if q := p.settlementQueue(); q != nil {
		before := q.PendingCount()
		if before > 0 {
			if ctx != nil && ctx.Err() != nil {
				summary.TimedOut = true
				summary.OrgSettlementsRemaining = before
			} else {
				remaining := q.Flush(ctx)
				if before > remaining {
					summary.OrgSettlementsFlushed = before - remaining
				}
				summary.OrgSettlementsRemaining = remaining
				if remaining > 0 && ctx != nil && ctx.Err() != nil {
					summary.TimedOut = true
				}
			}
		}
	}
	if summary.OrgSettlementsRemaining == 0 {
		p.voidQueue().Flush(ctx) // after every charge: these voids only end a hold early
	}
	return summary
}
