package batch

import (
	"fmt"
	"log/slog"
	"time"
)

// WithDiskStore keeps every batch in store as well, for a gateway without
// Redis: after a restart a finished batch still reads as it did, and one that
// was running reads as failed (OwnerLost) with the results it had.
func WithDiskStore(store *DiskStore) Option {
	return func(p *Processor) {
		p.shared, p.disk, p.owner = store, store, randomOwner()
		p.lease = 365 * 24 * time.Hour // nobody else can take a batch
		p.drained = make(chan struct{})
	}
}

// OnDisk reports whether the processor keeps its batches in a DiskStore.
func (p *Processor) OnDisk() bool { return p != nil && p.disk != nil }

// admitToDisk stores b, which then counts as work until its end is stored too.
// b can be stopped before anybody can see it in the store: a cancel that comes
// during this write is written after it. A batch that the store cannot take
// runs all the same, in memory only, as on a gateway without a store.
func (p *Processor) admitToDisk(b *Batch) error {
	if !p.beginWork() {
		return fmt.Errorf("%w: the gateway is stopping", ErrStateUnavailable)
	}
	b.finished = make(chan struct{})
	b.publishMu.Lock()
	defer b.publishMu.Unlock()
	p.batches.Store(b.ID, b)
	if p.refuses(b.OrgID) {
		p.batches.Delete(b.ID)
		p.work.Done()
		return errOrgRemoved
	}
	if err := p.createShared(b); err != nil {
		p.keepInMemory(b, err)
	}
	return nil
}

// keepInMemory makes memory the only place that has b, for as long as a
// gateway without a store keeps a batch by default. The part of b that is on
// the disk goes at once: after a restart it would read as a batch that was cut
// off, whatever a client had read before. b.publishMu is held.
func (p *Processor) keepInMemory(b *Batch, reason error) {
	slog.Warn("a batch is in memory only: a restart loses it", "batch_id", b.ID, "error", reason)
	b.finalStored = true
	// One step for a listing, which reads the store first and then waits for b.
	b.mu.Lock()
	defer b.mu.Unlock()
	p.disk.Remove(b.ID)
	b.unstored = true
	if b.CompletedAt != nil {
		b.endsAt(*b.CompletedAt, p.retention)
	}
	b.written.Broadcast()
}

// settle writes b's final record and ends this replica's lease on it; false
// when the store did not take it. A store that has b is what reads it from then
// on, so memory lets go of it.
func (p *Processor) settle(b *Batch) bool {
	if err := p.publish(b, nil, true); err != nil {
		slog.Warn("batch final state not stored", "batch_id", b.ID, "error", err)
		return false
	}
	if p.disk != nil {
		// A submit under b's key finds b in memory first, and must still find it there.
		defer p.lockKeyed(b.ID)()
	}
	if p.disk == nil || p.onDisk(b) {
		p.batches.CompareAndDelete(b.ID, b)
	}
	return true
}

// onDisk reports whether the store still has b once its copy in memory goes.
func (p *Processor) onDisk(b *Batch) bool {
	b.mu.Lock()
	defer b.mu.Unlock()
	return p.disk != nil && !b.unstored
}

// lockKeyed waits until nothing else is done under the idempotency key that
// made batchID: two submits at once would run the batch twice, and one that
// meets the batch as it expires must read it or its end.
func (p *Processor) lockKeyed(batchID string) (unlock func()) {
	done := make(chan struct{})
	for {
		other, busy := p.keyed.LoadOrStore(batchID, done)
		if !busy {
			return func() {
				p.keyed.Delete(batchID)
				close(done)
			}
		}
		<-other.(chan struct{})
	}
}

// storedOrAdmitted answers a submit under an idempotency key from the store
// when it has the batch of that key, without its results, and otherwise admits
// b. It leaves a batch that is in memory to submit. b's id is locked.
func (p *Processor) storedOrAdmitted(b *Batch) (*Batch, error) {
	if _, inMemory := p.batches.Load(b.ID); inMemory {
		return nil, nil
	}
	record, found, expired := p.disk.Record(b.ID)
	switch {
	case !found:
		return nil, p.admit(b)
	case expired:
		return nil, ErrIdempotencyKeyExpired
	}
	stored, err := sharedView(record, b.OrgID)
	switch {
	case err != nil:
		return nil, err
	case stored.requestHash != b.requestHash:
		return nil, ErrIdempotencyKeyReused
	}
	return stored, nil
}
