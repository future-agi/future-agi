package redisstate

import (
	"context"
	"errors"
	"log/slog"
	"sync"
	"time"

	"github.com/redis/go-redis/v9"
)

// A change of a key that Redis did not take is owed to the other gateways. It is kept
// here and written as soon as Redis takes commands again, also while the circuit breaker
// still rests. The answer to the change stays what it was: not passed on.
const (
	// owedEvery is the time between two tries to pass the changes on. A try can overlap
	// the ones before it, which may wait for an answer that never comes.
	owedEvery = 50 * time.Millisecond
	// owedRefused is that time after a server has answered that it does not take them:
	// a replica, one that is full, or one that does not let this user write.
	owedRefused = time.Second
	// owedMost is how many changes are kept. A gateway without Redis for long also gets
	// its keys from the control plane.
	owedMost = 10000
)

// owedChange is one entry for a set of revoked identities, and the message that tells the
// other gateways of it, "" for none.
type owedChange struct{ set, member, message string }

type owedChanges struct {
	mu      sync.Mutex
	until   map[owedChange]time.Time // when the key ends by itself; zero for never
	order   []owedChange             // oldest first
	passing bool
}

// owe keeps changes until Redis has them, or until the key would have ended.
func (b *KeyRevocationBroadcaster) owe(until time.Time, changes ...owedChange) {
	if b == nil || b.client == nil {
		return
	}
	lone := b.client.poolOwner().lone
	if lone == nil {
		return
	}
	o := &b.owed
	o.mu.Lock()
	defer o.mu.Unlock()
	if o.until == nil {
		o.until = map[owedChange]time.Time{}
	}
	for _, change := range changes {
		if _, known := o.until[change]; !known {
			if len(o.order) >= owedMost {
				slog.Warn("too many key changes wait for redis; one is not kept", "waiting", len(o.order))
				continue
			}
			o.order = append(o.order, change)
		}
		o.until[change] = until
	}
	if !o.passing && len(o.order) > 0 {
		o.passing = lone.run(b.passOn)
	}
}

// left drops the changes that are done, and those whose key has ended, and returns the
// rest. When there is none, the next owe begins to pass on anew.
func (o *owedChanges) left(done []owedChange) []owedChange {
	o.mu.Lock()
	defer o.mu.Unlock()
	for _, change := range done {
		delete(o.until, change)
	}
	now, order := time.Now(), o.order[:0]
	for _, change := range o.order {
		until, waits := o.until[change]
		if waits && !until.IsZero() && now.After(until) {
			delete(o.until, change)
			waits = false
		}
		if waits {
			order = append(order, change)
		}
	}
	o.order = order
	o.passing = len(order) > 0
	return append([]owedChange(nil), order...)
}

// passOn writes the changes that are owed, over connections of its own.
func (b *KeyRevocationBroadcaster) passOn() {
	lone := b.client.poolOwner().lone
	tick := time.NewTicker(owedEvery)
	defer tick.Stop()
	var tries sync.WaitGroup
	defer tries.Wait()
	written, refused := make(chan []owedChange), make(chan struct{})
	ctx, cancel := context.WithCancel(lone.ctx)
	defer cancel()
	for waiting := b.owed.left(nil); len(waiting) > 0; {
		changes := waiting
		tries.Go(func() {
			var answer redis.Error
			err := lone.on(ctx, func(ctx context.Context, rdb *redis.Client) error { return writeOwed(ctx, rdb, changes) })
			switch {
			case err == nil:
				select {
				case written <- changes:
				case <-ctx.Done():
				}
			case errors.As(err, &answer) && !redis.IsLoadingError(err) && !redis.HasErrorPrefix(err, "BUSY "):
				select {
				case refused <- struct{}{}:
				case <-ctx.Done():
				}
			}
		})
		select {
		case <-ctx.Done():
			return
		case done := <-written:
			waiting = b.owed.left(done)
			tick.Reset(owedEvery)
		case <-refused:
			tick.Reset(owedRefused)
			select {
			case <-ctx.Done():
				return
			case <-tick.C:
			}
			waiting = b.owed.left(nil)
			tick.Reset(owedEvery)
		case <-tick.C:
			waiting = b.owed.left(nil)
		}
	}
}

func writeOwed(ctx context.Context, rdb *redis.Client, changes []owedChange) error {
	_, err := rdb.Pipelined(ctx, func(p redis.Pipeliner) error {
		for _, change := range changes { // no expiry, as when it is written at once
			p.SAdd(ctx, change.set, change.member)
		}
		for _, change := range changes {
			if change.message != "" {
				p.Publish(ctx, keyRevocationChannel, change.message)
			}
		}
		return nil
	})
	return err
}

// EndSecret makes every gateway refuse the secret with this hash, which a rotation or
// the end of its grace period took from the key. The key goes on with its new secret, so
// no message revokes it. It does not wait for Redis.
func (b *KeyRevocationBroadcaster) EndSecret(keyHash string) {
	if validRevocationHash(keyHash) {
		b.owe(time.Time{}, owedChange{set: keyRevocationTombstones, member: keyHash})
	}
}
