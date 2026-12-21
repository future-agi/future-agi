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

// scheduledBinding is the key a replay was bound to, the identity the job was
// pinned to and the store it came from, so that later checks can read the key
// as it is now.
type scheduledBinding struct {
	store *KeyStore
	key   *APIKey
	id    ScheduledIdentity
}

// honoursLocked reports whether key still honours a job pinned to id: the same
// key ID and organization, and id's secret hash still authenticates as this
// key. That is its current secret, or the secret a rotation replaced while
// that secret's grace period runs (TH-14033), so a job queued before a
// rotation runs as long as a live request with the old secret would. Once the
// grace period ends, or the key is rotated again, the job's secret no longer
// resolves and the job is refused. Status is not checked here. The caller
// holds ks.mu (read or write).
func (ks *KeyStore) honoursLocked(key *APIKey, id ScheduledIdentity) bool {
	if key == nil || id.hash == "" || key.ID != id.KeyID || key.Metadata["org_id"] != id.OrgID {
		return false
	}
	return ks.lookupLocked(id.hash) == key
}

// BindScheduledKey validates the private job identity against both current
// indexes. Routing and pipeline admission share this execution's key snapshot;
// a retry must bind anew. No HTTP header or request metadata can set it.
func (ks *KeyStore) BindScheduledKey(ctx context.Context, id ScheduledIdentity) (context.Context, bool) {
	ks.mu.RLock()
	defer ks.mu.RUnlock()
	key := ks.byID[id.KeyID]
	if !ks.honoursLocked(key, id) || !key.IsActive() {
		return ctx, false
	}
	now := time.Now()
	key.lastUsedAt.Store(&now)
	snap := &APIKey{
		ID:                  key.ID,
		KeyHash:             key.KeyHash,
		KeyPrefix:           key.KeyPrefix,
		Name:                key.Name,
		Owner:               key.Owner,
		Status:              key.Status,
		KeyType:             key.KeyType,
		Source:              key.Source,
		AllowedModels:       append([]string(nil), key.AllowedModels...),
		AllowedProviders:    append([]string(nil), key.AllowedProviders...),
		AllowedIPs:          append([]string(nil), key.AllowedIPs...),
		AllowedTools:        append([]string(nil), key.AllowedTools...),
		DeniedTools:         append([]string(nil), key.DeniedTools...),
		MCPAllowedTools:     append([]string(nil), key.MCPAllowedTools...),
		MCPDeniedTools:      append([]string(nil), key.MCPDeniedTools...),
		RateLimitRPM:        key.RateLimitRPM,
		RateLimitTPM:        key.RateLimitTPM,
		MetadataEnforcement: key.MetadataEnforcement,
		CreatedAt:           key.CreatedAt,
		UpdatedAt:           key.UpdatedAt,
		ExpiresAt:           key.ExpiresAt,
	}
	snap.creditBalance.Store(key.creditBalance.Load())
	if len(key.Metadata) > 0 {
		snap.Metadata = make(map[string]string, len(key.Metadata))
		for mk, mv := range key.Metadata {
			snap.Metadata[mk] = mv
		}
	}
	return context.WithValue(ctx, scheduledKeyContextKey{}, &scheduledBinding{store: ks, key: snap, id: id}), true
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
// a scheduled replay, key is nil when the key is gone, no longer honours the
// bound identity (id, organization, and a secret that still authenticates:
// current, or previous within its grace period) or is not active; nothing may
// then be sent.
func CurrentScheduledKey(ctx context.Context) (key *APIKey, bound bool) {
	b, _ := ctx.Value(scheduledKeyContextKey{}).(*scheduledBinding)
	if b == nil {
		return nil, false
	}
	cur, ok := b.store.scheduledKey(b)
	if !ok || !cur.IsActive() {
		return nil, true
	}
	return cur, true
}

// ScheduledKeyNow reads the key a scheduled replay is bound to from ks as it
// is now. key is nil for ordinary requests, and when the key is gone or is now
// another key. honoured is false when the key no longer honours the job's
// pinned identity: another organization, or the job's secret no longer
// authenticates (rotated away and its grace period over, or rotated again).
// Status is not checked.
func (ks *KeyStore) ScheduledKeyNow(ctx context.Context) (key *APIKey, honoured bool) {
	b, _ := ctx.Value(scheduledKeyContextKey{}).(*scheduledBinding)
	if b == nil || ks == nil {
		return nil, false
	}
	return ks.scheduledKey(b)
}

func (ks *KeyStore) scheduledKey(b *scheduledBinding) (*APIKey, bool) {
	ks.mu.RLock()
	defer ks.mu.RUnlock()
	cur := ks.byID[b.key.ID]
	if cur == nil {
		return nil, false
	}
	return cur, ks.honoursLocked(cur, b.id)
}
