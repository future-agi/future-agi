package auth

import (
	"context"
	"errors"
	"fmt"
	"sync"
	"time"
)

// Immutable binding. Its identity also fences an authentication racing a
// rebind, so an answer from the previous authority cannot be used afterward.
type keyRevocationCheck struct {
	check func(context.Context, string, string) (bool, error)
}

// requestRevocation holds the last good answer of the revocation authority for
// one request. The gate, the inspection dispatch and the pipeline each
// authenticate the same key; without it each of them reads the shared store.
type requestRevocation struct {
	mu           sync.Mutex
	binding      *keyRevocationCheck
	id, identity string
	freshUntil   time.Time
}

type requestRevocationKey struct{}

// WithRequestRevocation returns the context of one request, in which a good
// answer of the revocation authority serves later checks of the same key until
// it goes stale. A refusal or an error is never kept.
func WithRequestRevocation(ctx context.Context) context.Context {
	return context.WithValue(ctx, requestRevocationKey{}, &requestRevocation{})
}

func (r *requestRevocation) answer(binding *keyRevocationCheck, id, identity string) (freshUntil time.Time, ok bool) {
	if r == nil {
		return time.Time{}, false
	}
	r.mu.Lock()
	defer r.mu.Unlock()
	ok = r.binding == binding && r.id == id && r.identity == identity && time.Now().Before(r.freshUntil)
	return r.freshUntil, ok
}

func (r *requestRevocation) keep(binding *keyRevocationCheck, id, identity string, freshUntil time.Time) {
	if r == nil {
		return
	}
	r.mu.Lock()
	defer r.mu.Unlock()
	r.binding, r.id, r.identity, r.freshUntil = binding, id, identity, freshUntil
}

// SetRevocationCheck installs authoritative revocation checks before serving
// multi-replica traffic. Nil never removes a binding. A store that was never
// bound retains the existing single-instance behavior; Redis-enabled startup
// must bind even if its initial Redis connection failed.
// SetRevocationCheck retains compatibility for hash-only callers.
// Production uses SetRevocationIdentityCheck to retain historical ID denial.
func (ks *KeyStore) SetRevocationCheck(check func(context.Context, string) (bool, error)) {
	if check == nil {
		return
	}
	ks.SetRevocationIdentityCheck(func(ctx context.Context, _ string, hash string) (bool, error) {
		return check(ctx, hash)
	})
}

// SetRevocationIdentityCheck atomically binds both credential identities.
// A nil check never removes an existing fail-closed authority binding.
func (ks *KeyStore) SetRevocationIdentityCheck(check func(context.Context, string, string) (bool, error)) {
	if check == nil {
		return
	}
	ks.mu.Lock()
	defer ks.mu.Unlock()
	ks.revocation = &keyRevocationCheck{check: check}
}

// SetRevocationCheckTurn makes a check wait for take before it asks the authority. The
// time limit of the check and the freshness of its answer start after that wait.
func (ks *KeyStore) SetRevocationCheckTurn(take func(context.Context) (done func(), err error)) {
	ks.mu.Lock()
	defer ks.mu.Unlock()
	ks.revocationTurn = take
}

// ask waits for a turn and asks the authority. A good answer (no error and not revoked)
// may be used until freshUntil. One that comes after that is not used: a busy gateway can
// read it late although the store is well, so ask then asks once more, in the same turn.
func (b *keyRevocationCheck) ask(ctx context.Context, take func(context.Context) (func(), error), id, identity string) (revoked bool, freshUntil time.Time, err error) {
	if take != nil {
		done, err := take(ctx)
		if err != nil {
			return false, time.Time{}, err
		}
		defer done()
	}
	revoked, freshUntil, err = b.askOnce(ctx, id, identity)
	if errors.Is(err, errLateRevocationAnswer) && ctx.Err() == nil {
		revoked, freshUntil, err = b.askOnce(ctx, id, identity)
	}
	return revoked, freshUntil, err
}

// errLateRevocationAnswer is a good answer that came after the time limit of its check.
// It is not a revocation: the caller retries (503).
var errLateRevocationAnswer = errors.New("revocation check deadline exceeded")

func (b *keyRevocationCheck) askOnce(ctx context.Context, id, identity string) (revoked bool, freshUntil time.Time, err error) {
	// The check's own timeout, not the request's: a caller's short deadline
	// says nothing about the store and must not open its circuit breaker.
	checkCtx, cancel := context.WithTimeout(context.WithoutCancel(ctx), time.Second)
	defer cancel()
	freshUntil, _ = checkCtx.Deadline()
	revoked, err = b.check(checkCtx, id, identity)
	if err == nil && !revoked && checkCtx.Err() != nil {
		err = errLateRevocationAnswer
	}
	return revoked, freshUntil, err
}

// activeWithRevocation checks even cached-active keys against current authority.
// Never hold the store lock over network IO: local revoke/sync must proceed.
// An expired/error result refuses with ErrAuthStoreUnavailable (retryable)
// without permanently revoking unrelated keys.
func (ks *KeyStore) activeWithRevocation(hash string, markUsed bool) (*APIKey, map[string]string) {
	key, meta, _ := ks.activeWithRevocationCtx(context.Background(), hash, markUsed)
	return key, meta
}

func (ks *KeyStore) activeWithRevocationCtx(ctx context.Context, hash string, markUsed bool) (*APIKey, map[string]string, error) {
	if ctx == nil {
		ctx = context.Background()
	}
	ks.mu.RLock()
	key := ks.lookupLocked(hash)
	if key == nil {
		ks.mu.RUnlock()
		if ks.lookupOrFetch(ctx, hash) == nil {
			return nil, nil, nil
		}
		ks.mu.RLock()
		key = ks.lookupLocked(hash)
	}
	if key == nil || !key.IsActive() || ks.configPending(key) {
		ks.mu.RUnlock()
		return nil, nil, nil
	}
	binding, take, checkFn, id, identity := ks.revocation, ks.revocationTurn, ks.revocationCheck, key.ID, key.KeyHash
	ks.mu.RUnlock()

	var freshUntil time.Time
	kept, _ := ctx.Value(requestRevocationKey{}).(*requestRevocation)
	reused := false
	if binding != nil {
		freshUntil, reused = kept.answer(binding, id, identity)
	}
	if binding != nil && !reused {
		var revoked bool
		var err error
		revoked, freshUntil, err = binding.ask(ctx, take, id, identity)
		if err != nil {
			return nil, nil, fmt.Errorf("%w: %v", ErrAuthStoreUnavailable, err)
		}
		if revoked {
			return nil, nil, nil
		}
		kept.keep(binding, id, identity, freshUntil)
	}
	if checkFn != nil {
		revoked, err := checkFn(ctx, key)
		if err != nil {
			return nil, nil, fmt.Errorf("%w: %v", ErrAuthStoreUnavailable, err)
		}
		if revoked {
			return nil, nil, nil
		}
	}

	ks.mu.RLock()
	// Waiting for a local writer must not extend the authority's validity.
	stale := !freshUntil.IsZero() && !time.Now().Before(freshUntil)
	if stale && reused {
		// The kept answer ran out during this check: ask the authority.
		ks.mu.RUnlock()
		return ks.activeWithRevocationCtx(context.WithValue(ctx, requestRevocationKey{}, nil), hash, markUsed)
	}
	defer ks.mu.RUnlock()
	if stale {
		return nil, nil, fmt.Errorf("%w: revocation answer went stale", ErrAuthStoreUnavailable)
	}
	// Re-check identity (ID + hash + active status), not pointer equality, so
	// a concurrent periodic sync that replaces map entries does not reject an
	// active key with 401.
	cur := ks.lookupLocked(hash)
	if cur == nil || ks.revocation != binding || cur.ID != id || cur.KeyHash != identity || !cur.IsActive() || ks.configPending(cur) {
		return nil, nil, nil
	}
	if markUsed {
		now := time.Now()
		cur.lastUsedAt.Store(&now)
	}
	return cur, cur.Metadata, nil
}
