package trajectory

import (
	"time"
)

// Billed claims.
//
// A single-trace usage event is keyed by its trace id and span ids (a call
// pulled from a voice provider by its trace id alone), so each export chunk of
// a trace has its own event, and the same chunk or call sent again carries the
// same event_id: the usage consumer keeps only the first. The items such a
// duplicate event writes were never billed, so they must not be credited to
// a later request. The collector therefore claims each single-trace event_id
// in Redis in the same MULTI/EXEC as its XADD, one key per event:
//
//	traj:billed:v2:{org_id}:{event_id}   STRING, SET NX EX BilledClaimTTL
//
// The value is the monthly byte counter that the event's bytes belong to, or
// "1" from a collector that does not name it; the next event written for the
// claim replaces the "1", with the same expiry. The claim does not tell that the
// bytes are counted: MULTI/EXEC keeps it when the XADD fails.
//
// The claim is first when the SET wrote the key. A request whose claim is
// not first records its items as unbilled (ItemCommit.Unbilled: nothing is
// recorded), so the next request that sends them writes and bills them
// again.
//
// A missing claim means "no earlier event" only if every single-trace event
// wrote one, so the claim is written with every such event, whatever the
// seen store's Redis budget or seen_redis setting: it is part of the billing
// write (the same transaction as the XADD), not of the seen store. Over the
// seen store's budget, or with seen_redis off, the cost stays what it was
// before claims existed: only cross-pod dedup.
//
// Each claim expires on its own, BilledClaimTTL after it was written, so
// Redis frees claims one key at a time (no large key expires at once) and a
// pod's clock never decides which key a claim lands in. The usage consumer
// keeps event_ids for good, so a chunk sent again after its claim expired is
// taken as first and its items are recorded although its event is dropped; see
// BilledClaimTTL.

const (
	// BilledKeyPrefix is the prefix of a billed claim key; "{org_id}:{event_id}"
	// follows it (or "{event_id}" when org_id is empty).
	BilledKeyPrefix = "traj:billed:v2:"
	// BilledClaimTTL is how long a claim is kept: a chunk sent again is
	// recognized when it arrives within BilledClaimTTL of the first
	// event. It is at least the longest reuse age (SeenMaxReuseAge) plus a
	// day, the shortest window the earlier per-day claim keys guaranteed.
	BilledClaimTTL = 3*24*time.Hour + seenKeySlack
)

// BilledClaimKey is the per-organisation claim key of orgID and eventID.
func BilledClaimKey(orgID, eventID string) string {
	if orgID == "" {
		return BilledKeyPrefix + eventID
	}
	return BilledKeyPrefix + orgID + ":" + eventID
}
