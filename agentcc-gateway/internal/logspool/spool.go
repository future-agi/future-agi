package logspool

import (
	"context"
	"encoding/json"
)

// Spool keeps the batches the webhook could not take: Store in Redis, which
// every replica shares, and DirStore in a folder of one gateway.
type Spool interface {
	// Put spools a sealed batch, evicting the oldest ones when there is no
	// room. It returns how many batches and log records it evicted, also with
	// an error.
	Put(ctx context.Context, b *Batch) (evictedBatches, evictedRecords int, err error)
	// Acquire takes the drain lease, or returns nil when another holds it.
	Acquire(ctx context.Context) (Lease, error)
	Oldest(ctx context.Context, n int) ([]Stored, error)
	Stats(ctx context.Context) (Stats, error)
	// Snapshot is the spend of the undelivered batches, for the budget seed.
	Snapshot(ctx context.Context, keys ...[]byte) (*Raw, error)
	// KeepRefused puts log entries aside that the webhook refuses one by one,
	// for the operator to look at. It returns where they are, "" when the
	// spool has no place for them.
	KeepRefused(ctx context.Context, entries []json.RawMessage) (folder string, err error)
}

// Lease is a held drain lease. Every removal needs one.
type Lease interface {
	Renew(ctx context.Context) bool
	Release(ctx context.Context)
	Delivered(ctx context.Context, id string) error
	Remove(ctx context.Context, id string) error
	Evict(ctx context.Context, id string) error
	Drop(ctx context.Context, id string) error
	Update(ctx context.Context, b *Batch) error
}
