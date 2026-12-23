package auth

import (
	"context"
	"fmt"
	"time"
)

// Immutable binding. Its identity also fences an authentication racing a
// rebind, so an answer from the previous authority cannot be used afterward.
type keyRevocationCheck struct {
	check func(context.Context, string, string) (bool, error)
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
	binding, checkFn, id, identity := ks.revocation, ks.revocationCheck, key.ID, key.KeyHash
	ks.mu.RUnlock()

	var freshUntil time.Time
	if binding != nil {
		// The check's own timeout, not the request's: a caller's short deadline
		// says nothing about the store and must not open its circuit breaker.
		checkCtx, cancel := context.WithTimeout(context.WithoutCancel(ctx), time.Second)
		freshUntil, _ = checkCtx.Deadline()
		revoked, err := binding.check(checkCtx, id, identity)
		expired := checkCtx.Err() != nil
		cancel()
		if err != nil {
			return nil, nil, fmt.Errorf("%w: %v", ErrAuthStoreUnavailable, err)
		}
		if revoked {
			return nil, nil, nil
		}
		if expired {
			// No answer in time is not a revocation: the caller retries (503).
			return nil, nil, fmt.Errorf("%w: revocation check deadline exceeded", ErrAuthStoreUnavailable)
		}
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
	defer ks.mu.RUnlock()
	// Waiting for a local writer must not extend the authority's validity.
	if !freshUntil.IsZero() && !time.Now().Before(freshUntil) {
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
