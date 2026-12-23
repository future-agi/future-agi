package batch

import (
	"errors"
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
// A batch that the store cannot take runs all the same, in memory only, as on
// a gateway without a store.
func (p *Processor) admitToDisk(b *Batch) error {
	if !p.beginWork() {
		return fmt.Errorf("%w: the gateway is stopping", ErrStateUnavailable)
	}
	if err := p.createShared(b); err != nil {
		p.work.Done()
		p.keepInMemory(b, err)
		return nil
	}
	b.finished = make(chan struct{})
	return nil
}

// keepInMemory makes memory the only place that has b, for as long as a
// gateway without a store keeps a batch by default.
func (p *Processor) keepInMemory(b *Batch, reason error) {
	slog.Warn("a batch is in memory only: a restart loses it", "batch_id", b.ID, "error", reason)
	b.mu.Lock()
	defer b.mu.Unlock()
	b.unstored = true
	if b.CompletedAt != nil {
		b.endsAt(*b.CompletedAt, p.retention)
	}
}

// settle writes b's final record and ends this replica's lease on it; false
// when the store did not take it. A DiskStore that did not is not asked again:
// memory keeps that batch.
func (p *Processor) settle(b *Batch) bool {
	err := p.publish(b, nil, true)
	if err == nil {
		return true
	}
	if p.disk != nil {
		p.keepInMemory(b, err)
		return true
	}
	slog.Warn("batch final state not stored", "batch_id", b.ID, "error", err)
	return false
}

// onDisk reports whether the store still has b once its copy in memory goes.
// What the store has of a batch that did not fit goes with that copy.
func (p *Processor) onDisk(b *Batch) bool {
	if p.disk == nil {
		return false
	}
	b.mu.Lock()
	defer b.mu.Unlock()
	if b.unstored {
		p.disk.Remove(b.ID)
	}
	return !b.unstored
}

// storedOrAdmitted answers a submit under an idempotency key from the store
// when it has the batch of that key, and otherwise admits b. It leaves a batch
// that is in memory to submit. keyedMu is held.
func (p *Processor) storedOrAdmitted(b *Batch) (*Batch, error) {
	if _, inMemory := p.batches.Load(b.ID); inMemory {
		return nil, nil
	}
	if p.disk.Expired(b.ID) {
		return nil, ErrIdempotencyKeyExpired
	}
	stored, err := p.GetFor(b.ID, b.OrgID)
	switch {
	case errors.Is(err, ErrNotFound):
		return nil, p.admit(b)
	case err != nil:
		return nil, err
	case stored.requestHash != b.requestHash:
		return nil, ErrIdempotencyKeyReused
	}
	return stored, nil
}
