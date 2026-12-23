package logspool

import (
	"context"
	"encoding/json"
	"time"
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
	// Unsure returns up to n batches that the webhook may have although they
	// wait, but for those that skip names: the ones marked so (Batch.Unsure),
	// and those that a gateway may have been sending when it was killed. It
	// sends the oldest first, so these are the oldest one that was never sent
	// and all before it.
	Unsure(ctx context.Context, n int, skip func(id string) bool) ([]Stored, error)
	Stats(ctx context.Context) (Stats, error)
	// Waiting names the batches that wait to be delivered, each as it is now:
	// one that was delivered in part gets another name. Snapshot is the spend
	// of the undelivered batches, in periods of Period, for the budget seed. It
	// does not read the batches again that last has, an earlier Snapshot or nil.
	Waiting(ctx context.Context) ([]string, error)
	Snapshot(ctx context.Context, last *Raw, keys ...[]byte) (*Raw, error)
	Period() string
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

// Keep renews the lease until release is called, which gives it up.
func Keep(l Lease) (release func()) {
	stop, done := make(chan struct{}), make(chan struct{})
	go func() {
		defer close(done)
		renew := time.NewTicker(LeaseTTL / 3)
		defer renew.Stop()
		for {
			select {
			case <-stop:
				return
			case <-renew.C:
				l.Renew(context.Background())
			}
		}
	}()
	return func() {
		close(stop)
		<-done
		l.Release(context.Background())
	}
}
