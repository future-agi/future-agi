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
// was dropped. It covers a request's deadline and the usage write. A usage
// write that comes later still counts its bytes.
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

// ingestSettledTTL is how long a settlement is remembered. Every try of one
// comes within the usage write deadline.
const ingestSettledTTL = time.Minute

// settleIngestLua adds the bytes ARGV[1] to the byte counter KEYS[1] and
// removes the reservations that are over with them, ARGV[4] and later, from
// KEYS[2]. An admission check sees those bytes either reserved or counted,
// never both and never neither. KEYS[3] marks the settlement as done: the same
// one, sent again because its reply was lost, changes nothing. The marker
// decides that and not the reservations: usage that comes after its reservation
// has expired still counts, and so does usage without one.
//
// ARGV: bytes, counter TTL (s), marker TTL (ms), members.
var settleIngestLua = `
if redis.call('EXISTS', KEYS[3]) == 1 then return 0 end
redis.call('INCRBY', KEYS[1], ARGV[1])
redis.call('SET', KEYS[3], '1', 'PX', ARGV[3])
if redis.call('TTL', KEYS[1]) < 0 then redis.call('EXPIRE', KEYS[1], ARGV[2]) end
for i = 4, #ARGV do redis.call('ZREM', KEYS[2], ARGV[i]) end
return 1
`

// IngestReservation holds an admitted request's bytes against the org's byte
// allowance until they are counted. It is settled in the step that adds the
// request's usage to counterKey, the byte counter it was admitted against
// (flushIngestCounters), released when the request is refused later, and
// otherwise expires after ingestReservationTTL, as when its usage is given up.
// A nil one holds nothing.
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
// the usage emitter with the request's usage (UsageOwner), or releases it. It
// is nil when the request is refused, and when the collector's own byte counter
// does not cap the org: a paid plan, no allowance, or a lifetime counter, which
// the collector does not write.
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

// ingestTotals is what one flush writes: one settlement for each byte counter.
type ingestTotals struct {
	counters map[string]*ingestSettlement
}

// ingestSettlement is bytes to add to a byte counter, and the reservations
// against it that are over with them. marker is the key that remembers the
// settlement as done, so that it takes effect once however often it is sent.
type ingestSettlement struct {
	counterKey string
	marker     string
	bytes      int64
	members    []string
}

// of returns the settlement of a byte counter.
func (t *ingestTotals) of(counterKey string) *ingestSettlement {
	s := t.counters[counterKey]
	if s == nil {
		if t.counters == nil {
			t.counters = make(map[string]*ingestSettlement)
		}
		s = &ingestSettlement{
			counterKey: counterKey,
			marker:     ingestSlotKey(counterKey, "settled:"+uuid.NewString()),
		}
		t.counters[counterKey] = s
	}
	return s
}

// add counts c's bytes, if any, and settles its reservation, which is held
// against the same byte counter (newIngestBytesDelta).
func (t *ingestTotals) add(c *ingestBytesDelta) {
	if c == nil || c.bytes <= 0 {
		return
	}
	s := t.of(c.key)
	s.bytes += c.bytes
	if c.reservation != nil {
		s.members = append(s.members, c.reservation.member)
	}
}

// settlements are all of them, in no particular order.
func (t *ingestTotals) settlements() []*ingestSettlement {
	return slices.Collect(maps.Values(t.counters))
}

// queue queues the settlement on pipe. The script goes with it: a pipeline
// cannot send it again after a NOSCRIPT answer.
func (s *ingestSettlement) queue(ctx context.Context, pipe redis.Pipeliner) {
	args := []any{s.bytes, int64(observeIngestCounterTTL / time.Second), ingestSettledTTL.Milliseconds()}
	for _, member := range s.members {
		args = append(args, member)
	}
	pipe.Eval(ctx, settleIngestLua, []string{s.counterKey, ingestReservationsKey(s.counterKey), s.marker}, args...)
}
