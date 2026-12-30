package auth

import (
	"context"
	"maps"
	"slices"
	"strconv"
	"time"

	"github.com/google/uuid"
	"github.com/redis/go-redis/v9"
)

// ingestReservationTTL is how long an admitted request's bytes stay reserved
// when nothing settles or releases them: the collector stopped, or its usage
// was dropped. It covers a request's deadline, its rows' wait for a drain and
// the usage write. A usage write that comes later still counts its bytes.
const ingestReservationTTL = 2 * time.Minute

// ingestSlotKey is a key that belongs to a byte counter (ObserveIngestKey). Its
// hash tag is the counter's whole key. Redis Cluster hashes a key without a tag
// as a whole, so both are in the same slot and one script may use them
// together, while the counter keeps its name. An org id has no braces.
func ingestSlotKey(counterKey, name string) string { return "{" + counterKey + "}:" + name }

// ingestReservationsKey is the sorted set of the reservations against a byte
// counter.
func ingestReservationsKey(counterKey string) string { return ingestSlotKey(counterKey, "reserved") }

// reserveIngestLua is checkQuotaLua for the collector-owned byte counter
// KEYS[1], with the bytes of admitted requests that are not counted yet:
// KEYS[2] is a sorted set of "<bytes>:<id>" members scored by when they expire
// (Unix ms). A member already there is this same request, sent again by the
// client after a lost reply, and is not held against itself.
//
// ARGV: limit, amount, now (ms), expiry (ms), TTL (ms), member.
var reserveIngestLua = `
local limit = tonumber(ARGV[1])
local amount = tonumber(ARGV[2])
redis.call('ZREMRANGEBYSCORE', KEYS[2], '-inf', ARGV[3])
local used = tonumber(redis.call('GET', KEYS[1]) or '0')
local held = 0
for _, member in ipairs(redis.call('ZRANGE', KEYS[2], 0, -1)) do
  if member ~= ARGV[6] then
    held = held + (tonumber(string.match(member, '^(%d+):')) or 0)
  end
end
if (used + held + amount) > limit then return -1 end
redis.call('ZADD', KEYS[2], ARGV[4], ARGV[6])
redis.call('PEXPIRE', KEYS[2], ARGV[5])
return used
`

var reserveIngest = redis.NewScript(reserveIngestLua)

// ingestSettledTTL is how long a settlement without a claim is remembered.
// Every try of one comes within the usage write deadline.
const ingestSettledTTL = time.Minute

// settleIngestLua adds the bytes ARGV[1] to the byte counter KEYS[1] and
// removes the reservations that are over with them, ARGV[5] and later, from
// KEYS[2]. An admission check sees those bytes either reserved or counted,
// never both and never neither. KEYS[3] marks the bytes as counted and holds
// the id ARGV[4] of the settlement that did it: that one, sent again because
// its reply was lost, changes nothing, and another one for the same bytes only
// removes its reservations. The marker decides that and not the reservations:
// usage that comes after its reservation has expired still counts, and so does
// usage without one. KEYS[4], of a claimed event only, is claimReservationsKey:
// the reservations of all tries of the event end with its bytes.
//
// ARGV: bytes, counter TTL (s), marker TTL (ms), settlement id, members.
var settleIngestLua = `
local by = redis.call('GET', KEYS[3])
if by == ARGV[4] then return 0 end
if not by and tonumber(ARGV[1]) > 0 then
  redis.call('INCRBY', KEYS[1], ARGV[1])
  redis.call('SET', KEYS[3], ARGV[4], 'PX', ARGV[3])
  if redis.call('TTL', KEYS[1]) < 0 then redis.call('EXPIRE', KEYS[1], ARGV[2]) end
end
for i = 5, #ARGV do redis.call('ZREM', KEYS[2], ARGV[i]) end
if KEYS[4] then
  for _, member in ipairs(redis.call('SMEMBERS', KEYS[4])) do redis.call('ZREM', KEYS[2], member) end
  redis.call('DEL', KEYS[4])
end
return 1
`

// nameClaimLua makes the claim KEYS[1] name the byte counter ARGV[2] when it
// still holds ARGV[1], a value that names none. Its expiry stays.
var nameClaimLua = `
if redis.call('GET', KEYS[1]) == ARGV[1] then redis.call('SET', KEYS[1], ARGV[2], 'KEEPTTL') end
return 1
`

// claimReservationsKey is the set of the reservations against a byte counter
// that were held by tries to write the event of a claim. A try adds its own in
// the transaction that writes the event (queueClaim). A request that is sent
// again has a new reservation, and the try that gets the event written ends
// those of the tries before it with its own.
func claimReservationsKey(counterKey, claimKey string) string {
	return ingestSlotKey(counterKey, "tried:"+claimKey)
}

// IngestReservation holds an admitted request's bytes against the org's byte
// allowance until they are counted. It is settled in the step that adds the
// request's usage to counterKey, the byte counter it was admitted against
// (flushIngestCounters), released when the request is refused later or its
// usage is given up, and otherwise expires after ingestReservationTTL. A nil
// one holds nothing.
type IngestReservation struct {
	rdb        *redis.Client
	counterKey string
	member     string
}

func newIngestReservation(rdb *redis.Client, counterKey string, amount int64) *IngestReservation {
	return &IngestReservation{
		rdb:        rdb,
		counterKey: counterKey,
		member:     strconv.FormatInt(amount, 10) + ":" + uuid.NewString(),
	}
}

// reserve checks amount against limit and holds it in one step. The result is
// checkQuotaLua's: -1 when it does not fit, and then nothing is held.
func (r *IngestReservation) reserve(ctx context.Context, now time.Time, limit, amount int64) (int64, error) {
	return reserveIngest.Run(ctx, r.rdb, []string{r.counterKey, ingestReservationsKey(r.counterKey)},
		limit, amount,
		now.UnixMilli(), now.Add(ingestReservationTTL).UnixMilli(), ingestReservationTTL.Milliseconds(),
		r.member,
	).Int64()
}

// Release gives the bytes back without counting them. Releasing one that is
// settled, released or expired does nothing; if Redis does not answer, it
// expires.
func (r *IngestReservation) Release() {
	if r == nil {
		return
	}
	ctx, cancel := context.WithTimeout(context.Background(), redisRequestTimeout)
	defer cancel()
	_ = r.rdb.ZRem(ctx, ingestReservationsKey(r.counterKey), r.member).Err()
}

// ReserveIngestBytes is CheckIngestBytes that also holds payloadBytes against
// the allowance, so that requests admitted at the same time cannot pass it
// together before their usage is counted. The caller hands the reservation to
// the usage emitter with the request's usage (UsageOwner, StorageUsageRecord),
// or releases it. It is nil when the request is refused, and when the
// collector's own byte counter does not cap the org: a paid plan, no
// allowance, or a lifetime counter, which the collector does not write.
func (m *Metering) ReserveIngestBytes(ctx context.Context, orgID string, payloadBytes int64) (CheckResult, *IngestReservation) {
	if payloadBytes <= 0 {
		return CheckResult{Allowed: true, Dimension: "observe_ingest_gb"}, nil
	}
	var held *IngestReservation
	check := m.checkUsage(ctx, orgID, "observe_ingest_bytes", payloadBytes, &held)
	if !check.Allowed {
		held.Release()
		return check, nil
	}
	return check, held
}

// ingestTotals is what one flush writes: one settlement for each byte counter
// with the events that have no claim, and those of each claimed event, in the
// order of their writes.
type ingestTotals struct {
	counters map[string]*ingestSettlement
	claimed  []*ingestSettlement
}

// ingestSettlement is bytes to add to a byte counter, and the reservations
// against it that are over with them. marker is the key that remembers them as
// counted, for markerTTL. id names the settlement, so that it takes effect once
// however often it is sent. claim is nil for events without one.
type ingestSettlement struct {
	claim      *eventClaim
	counterKey string
	marker     string
	markerTTL  time.Duration
	id         string
	bytes      int64
	members    []string
}

// of returns the settlement of a byte counter for events without a claim.
func (t *ingestTotals) of(counterKey string) *ingestSettlement {
	s := t.counters[counterKey]
	if s == nil {
		if t.counters == nil {
			t.counters = make(map[string]*ingestSettlement)
		}
		id := uuid.NewString()
		s = &ingestSettlement{
			counterKey: counterKey,
			marker:     ingestSlotKey(counterKey, "settled:"+id),
			markerTTL:  ingestSettledTTL,
			id:         id,
		}
		t.counters[counterKey] = s
	}
	return s
}

// add counts c's bytes, if any, and settles its reservation.
func (t *ingestTotals) add(c *ingestBytesDelta) {
	if c == nil || c.bytes <= 0 {
		return
	}
	t.of(c.key).bytes += c.bytes
	t.settle(c)
}

// addWritten counts the bytes c of an event that Redis has written. Those of a
// claimed event are counted once for its claim, whoever holds that: the claim
// can be left from a try whose XADD failed or whose answer was lost, and only
// the marker, set with the bytes, tells that they are counted. They go to the
// counter that the claim names, where the marker is, also when the event is
// sent again in another month. A claim that names no counter does not tell
// whether they are counted; without a marker they are taken as not counted, and
// go to c's own counter.
func (t *ingestTotals) addWritten(claim *eventClaim, c *ingestBytesDelta) {
	if claim == nil {
		t.add(c)
		return
	}
	if c == nil || c.bytes <= 0 {
		t.settle(c)
		return
	}
	counterKey := claim.counterKey()
	if counterKey == "" {
		counterKey = c.key
	}
	s := newClaimSettlement(claim, counterKey)
	s.bytes = c.bytes
	t.claimed = append(t.claimed, s)
	if c.key != counterKey {
		// The bytes belong to another month than c's reservation, and than
		// those of other tries in c's month.
		s = newClaimSettlement(claim, c.key)
		t.claimed = append(t.claimed, s)
	}
	if c.reservation != nil {
		s.members = []string{c.reservation.member}
	}
}

// newClaimSettlement ends the reservations against a byte counter that the
// tries of claim's event held. It has no bytes.
func newClaimSettlement(claim *eventClaim, counterKey string) *ingestSettlement {
	return &ingestSettlement{
		claim:      claim,
		counterKey: counterKey,
		marker:     ingestSlotKey(counterKey, "counted:"+claim.key),
		markerTTL:  claim.ttl,
		id:         uuid.NewString(),
	}
}

// settle ends c's reservation without counting its bytes: usage of no bytes, or
// usage that is given up.
func (t *ingestTotals) settle(c *ingestBytesDelta) {
	if c == nil || c.reservation == nil {
		return
	}
	s := t.of(c.reservation.counterKey)
	s.members = append(s.members, c.reservation.member)
}

// settlements are all of them, those of claimed events in their order.
func (t *ingestTotals) settlements() []*ingestSettlement {
	return slices.AppendSeq(slices.Clone(t.claimed), maps.Values(t.counters))
}

// queue queues the settlement on pipe. The script goes with it: a pipeline
// cannot send it again after a NOSCRIPT answer. A claim that names no counter
// then names the one that got the bytes: later tries find the marker there.
func (s *ingestSettlement) queue(ctx context.Context, pipe redis.Pipeliner) {
	args := []any{s.bytes, int64(observeIngestCounterTTL / time.Second), s.markerTTL.Milliseconds(), s.id}
	for _, member := range s.members {
		args = append(args, member)
	}
	keys := []string{s.counterKey, ingestReservationsKey(s.counterKey), s.marker}
	if s.claim != nil {
		keys = append(keys, claimReservationsKey(s.counterKey, s.claim.key))
	}
	pipe.Eval(ctx, settleIngestLua, keys, args...)
	if s.claim != nil && s.claim.held.Err() == nil && s.claim.counterKey() == "" {
		pipe.Eval(ctx, nameClaimLua, []string{s.claim.key}, s.claim.held.Val(), s.counterKey)
	}
}
