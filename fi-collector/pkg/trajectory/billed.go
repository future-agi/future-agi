package trajectory

import (
	"context"
	"strconv"
	"time"
)

// Billed claims.
//
// A storage-mode usage event is keyed by its trace id, so a later export
// chunk of the same trace (or an identical re-poll) carries the same
// event_id and the usage consumer keeps only the first. The items such a
// duplicate event writes were never billed, so they must not be credited to
// a later request. The collector therefore claims each single-trace event_id
// in Redis in the same MULTI/EXEC as its XADD:
//
//	traj:billed:v1:{gen}   HASH event_id -> "1"   (gen = floor(unix / 24h))
//
// The claim is first when no generation g, g-1 or g-2 holds the event_id.
// A request whose claim is not first records its items as unbilled
// (ItemCommit.Unbilled: nothing is recorded), so the next request that sends
// them writes and bills them again. Each key expires at (gen+3)*24h + 1h, so
// a duplicate is recognized for at least 48h, the longest reuse age
// (SeenMaxReuseAge). Claims are written only while the seen store may write
// Redis (SeenStore.ClaimsWritable), so they share the seen store's memory
// budget; without it the items are recorded as unbilled.

const (
	billedKeyPrefix = "traj:billed:v1:"
	billedGenLength = 24 * time.Hour
	billedReadGens  = 3
)

// BilledClaimKeys returns the claim keys at now: the key written, the keys
// read (the write key and the two before it) and the write key's expiry.
func BilledClaimKeys(now time.Time) (write string, reads []string, expireAt time.Time) {
	g := now.Unix() / int64(billedGenLength/time.Second)
	write = billedKeyPrefix + strconv.FormatInt(g, 10)
	for back := int64(1); back < billedReadGens; back++ {
		reads = append(reads, billedKeyPrefix+strconv.FormatInt(g-back, 10))
	}
	expireAt = time.Unix((g+billedReadGens)*int64(billedGenLength/time.Second), 0).Add(seenKeySlack)
	return write, reads, expireAt
}

// ClaimsWritable reports whether billed claims may be written now: the store
// shares Redis across pods and Redis memory is under the store's budget.
func (s *SeenStore) ClaimsWritable(ctx context.Context) bool {
	if s == nil || s.rdb == nil {
		return false
	}
	return s.redisWritable(ctx)
}

// Now is the store clock.
func (s *SeenStore) Now() time.Time {
	if s == nil {
		return time.Now()
	}
	return s.now()
}
