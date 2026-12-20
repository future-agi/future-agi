package server

import (
	"strconv"
	"sync/atomic"
)

var eligibilityIdempotencySeq atomic.Int64

// eligibilityIdempotencyKey is a fresh Idempotency-Key for an eligibility test's
// service chat: the internal-service path requires one per managed call (G-3).
func eligibilityIdempotencyKey() string {
	return "elig-test-" + strconv.FormatInt(eligibilityIdempotencySeq.Add(1), 10)
}
