package auth

import (
	"context"
	"time"
)

// ScheduledIdentity pins a job to the credential admitted at submission. The
// digest distinguishes rotations and reused sync IDs; it is not a bearer key.
// None of these fields can be supplied via JSON or serialized to a client.
type ScheduledIdentity struct {
	KeyID string `json:"-"`
	OrgID string `json:"-"`
	hash  string
}

// ScheduledIdentity returns the reference to retain after authenticating a submission.
func (k *APIKey) ScheduledIdentity() ScheduledIdentity {
	return ScheduledIdentity{KeyID: k.ID, OrgID: k.Metadata["org_id"], hash: k.KeyHash}
}

type scheduledKeyContextKey struct{}

// scheduledBinding is the key a replay was bound to and the store it came from,
// so that later checks can read the key as it is now.
type scheduledBinding struct {
	store *KeyStore
	key   *APIKey
}

// BindScheduledKey validates the private job identity against both current
// indexes. Routing and pipeline admission share this execution's key snapshot;
// a retry must bind anew. No HTTP header or request metadata can set it.
func (ks *KeyStore) BindScheduledKey(ctx context.Context, id ScheduledIdentity) (context.Context, bool) {
	ks.mu.RLock()
	defer ks.mu.RUnlock()
	key := ks.byID[id.KeyID]
	if key == nil || ks.byHash[id.hash] != key || key.ScheduledIdentity() != id || !key.IsActive() {
		return ctx, false
	}
	now := time.Now()
	key.lastUsedAt.Store(&now)
	return context.WithValue(ctx, scheduledKeyContextKey{}, &scheduledBinding{store: ks, key: key}), true
}

// ScheduledKey returns the execution-time snapshot, or nil for ordinary requests.
// Its identity (id, organization) does not change during the run; its grants
// may. A check that decides what may be sent uses CurrentScheduledKey.
func ScheduledKey(ctx context.Context) *APIKey {
	b, _ := ctx.Value(scheduledKeyContextKey{}).(*scheduledBinding)
	if b == nil {
		return nil
	}
	return b.key
}

// CurrentScheduledKey reads the bound key again from its store, as it is now.
// Updates and revocations replace the key object, so the snapshot bound at the
// start of the run never sees them. bound is false for ordinary requests. For
// a scheduled replay, key is nil when the key is gone, is no longer the bound
// identity (id, hash, organization) or is not active; nothing may then be sent.
func CurrentScheduledKey(ctx context.Context) (key *APIKey, bound bool) {
	b, _ := ctx.Value(scheduledKeyContextKey{}).(*scheduledBinding)
	if b == nil {
		return nil, false
	}
	b.store.mu.RLock()
	cur := b.store.byID[b.key.ID]
	b.store.mu.RUnlock()
	if cur == nil || cur.ScheduledIdentity() != b.key.ScheduledIdentity() || !cur.IsActive() {
		return nil, true
	}
	return cur, true
}
