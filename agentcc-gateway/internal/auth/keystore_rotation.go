package auth

import (
	"time"
)

// Secret rotation (TH-14033). The control plane can replace a synced key's
// secret in place: the key keeps its ID, settings, spend and usage, and only
// its hash changes. The secret it replaced may keep working for a grace
// period. During that period both hashes resolve to the same *APIKey, so the
// key's last-used time, credit balance and rate limits stay shared.
//
// byHash keeps exactly one entry per key (its current hash), so every
// existing invariant over byHash holds. The previous hash lives in
// byPrevHash, which is only an index: an entry counts only while its key is
// still the canonical key for its ID and still names that hash as its
// previous one, and only until the grace expiry on this process's clock. A
// stale entry is therefore harmless, and prunePrevLocked drops them.

// Secret slot names written to a request's auth_key_slot metadata, so Request
// Logs show which secret authenticated it.
const (
	SecretSlotCurrent  = "current"
	SecretSlotPrevious = "previous"
)

// clock reads the store's clock; a store built as a literal has none.
func (ks *KeyStore) clock() time.Time {
	if ks.now != nil {
		return ks.now()
	}
	return time.Now()
}

// previousActiveAt reports whether k's previous secret still authenticates at now.
func (k *APIKey) previousActiveAt(now time.Time) bool {
	return k.PrevKeyHash != "" && k.PrevKeyHash != k.KeyHash &&
		k.PrevExpiresAt != nil && now.Before(*k.PrevExpiresAt)
}

// lookupLocked resolves a credential hash to its key: the key whose current
// hash it is, or else the key whose unexpired previous secret it is. The
// caller holds ks.mu (read or write).
func (ks *KeyStore) lookupLocked(hash string) *APIKey {
	if key := ks.byHash[hash]; key != nil {
		return key
	}
	key := ks.byPrevHash[hash]
	if key == nil || key.PrevKeyHash != hash || ks.byID[key.ID] != key ||
		ks.byHash[key.KeyHash] != key || !key.previousActiveAt(ks.clock()) {
		return nil
	}
	return key
}

// indexPrevLocked records key's previous secret, if it holds one. The caller
// holds ks.mu for writing.
func (ks *KeyStore) indexPrevLocked(key *APIKey) {
	if key == nil || key.PrevKeyHash == "" || key.PrevKeyHash == key.KeyHash {
		return
	}
	if ks.byPrevHash == nil {
		ks.byPrevHash = make(map[string]*APIKey)
	}
	ks.byPrevHash[key.PrevKeyHash] = key
}

// prunePrevLocked drops previous-secret entries that no longer count: the key
// was replaced, rotated again, or its grace period ended. The caller holds
// ks.mu for writing.
func (ks *KeyStore) prunePrevLocked() {
	now := ks.clock()
	for hash, key := range ks.byPrevHash {
		if key.PrevKeyHash != hash || ks.byID[key.ID] != key || !key.previousActiveAt(now) {
			delete(ks.byPrevHash, hash)
		}
	}
}

// applyPreviousSecret copies a synced key's previous secret onto key.
func applyPreviousSecret(key *APIKey, sk SyncedKey) {
	if sk.PrevExpiresAt == nil {
		return
	}
	expires := *sk.PrevExpiresAt
	key.PrevExpiresAt = &expires
	if sk.PrevKeyHash != "" && sk.PrevKeyHash != sk.KeyHash {
		key.PrevKeyHash = sk.PrevKeyHash
	}
}

// isRotationNotice reports whether sk is an explicit rotation of existing:
// either it carries previous_key_expires_at (grace or ended grace) or it names
// existing's current hash as its replaced previous_key_hash.
func isRotationNotice(existing *APIKey, sk SyncedKey) bool {
	if existing == nil {
		return false
	}
	return sk.PrevExpiresAt != nil || (sk.PrevKeyHash != "" && sk.PrevKeyHash == existing.KeyHash)
}

// rotateLocked replaces existing, the key held under sk's ID by another
// hash, with sk's secret when sk is a rotation of it (it carries
// previous_key_expires_at or names existing's hash as previous_key_hash).
// The new key keeps what the store tracks about
// the old one: creation time, admin-set expiry, last use, credit balance and
// its place in the sync grace window. A config, ephemeral or delegated key
// is never replaced, a revoked key never comes back, and a push naming a
// secret this key already rotated away from (any number of rotations back)
// is an older push and is ignored.
// The caller holds ks.mu for writing. Reports whether sk was loaded.
func (ks *KeyStore) rotateLocked(existing *APIKey, sk SyncedKey) bool {
	if existing == nil || !isRotationNotice(existing, sk) || existing.Source != "sync" ||
		existing.Status == "revoked" || existing.KeyHash == sk.KeyHash {
		return false
	}
	// A push naming a secret this key has rotated away from, one rotation
	// back or more, is an older push.
	if (existing.PrevKeyHash != "" && existing.PrevKeyHash == sk.KeyHash) ||
		ks.retiredHashes[sk.KeyHash] == existing.ID {
		return false
	}
	key := syncedKeyToAPIKey(sk, existing.ID)
	if sk.CreatedAt == nil || sk.CreatedAt.IsZero() {
		key.CreatedAt = existing.CreatedAt
	}
	if existing.createdExpiresAt != nil {
		expires := *existing.createdExpiresAt
		key.createdExpiresAt = &expires
		if key.ExpiresAt == nil || expires.Before(*key.ExpiresAt) {
			key.ExpiresAt = &expires
		}
	}
	key.lastUsedAt.Store(existing.lastUsedAt.Load())
	key.creditBalance.Store(existing.creditBalance.Load())
	key.mintedAt = existing.mintedAt
	key.addedSeq = existing.addedSeq
	key.addedAt = existing.addedAt

	if ks.byHash[existing.KeyHash] == existing {
		delete(ks.byHash, existing.KeyHash)
	}
	if ks.retiredHashes == nil {
		ks.retiredHashes = make(map[string]string)
	}
	ks.retiredHashes[existing.KeyHash] = existing.ID
	ks.byHash[sk.KeyHash] = key
	ks.byID[key.ID] = key
	ks.indexPrevLocked(key)
	ks.prunePrevLocked()
	return true
}

// shortenPreviousLocked applies a push for a key already held by sk's hash:
// it may end the key's previous secret (no previous_key_hash) or bring its
// expiry forward, and never adds a previous secret or lengthens its life.
// The caller holds ks.mu for writing.
func (ks *KeyStore) shortenPreviousLocked(existing *APIKey, sk SyncedKey) {
	if existing == nil || sk.PrevExpiresAt == nil || existing.Source != "sync" ||
		existing.ID != sk.ID || existing.PrevKeyHash == "" {
		return
	}
	switch {
	case sk.PrevKeyHash == "":
		existing.PrevKeyHash = ""
		expires := *sk.PrevExpiresAt
		existing.PrevExpiresAt = &expires
	case sk.PrevKeyHash == existing.PrevKeyHash &&
		(existing.PrevExpiresAt == nil || sk.PrevExpiresAt.Before(*existing.PrevExpiresAt)):
		expires := *sk.PrevExpiresAt
		existing.PrevExpiresAt = &expires
	default:
		return
	}
	existing.UpdatedAt = ks.clock()
	ks.prunePrevLocked()
}

// applyNoticeUpdateLocked applies an in-place key update notice for a synced
// key already held under sk.KeyHash: shortening any previous secret grace,
// updating key_prefix, and updating expires_at (while still respecting any
// stricter createdExpiresAt bound). The caller holds ks.mu for writing.
func (ks *KeyStore) applyNoticeUpdateLocked(existing *APIKey, sk SyncedKey) {
	ks.shortenPreviousLocked(existing, sk)
	if existing == nil || existing.Source != "sync" || existing.ID != sk.ID ||
		existing.Status == "revoked" {
		return
	}
	changed := false
	if sk.KeyPrefix != "" && sk.KeyPrefix != existing.KeyPrefix {
		existing.KeyPrefix = sk.KeyPrefix
		changed = true
	}
	if sk.ExpiresAt != nil {
		next := *sk.ExpiresAt
		if existing.createdExpiresAt != nil && existing.createdExpiresAt.Before(next) {
			next = *existing.createdExpiresAt
		}
		if existing.ExpiresAt == nil || !existing.ExpiresAt.Equal(next) {
			existing.ExpiresAt = &next
			changed = true
		}
	}
	if changed {
		existing.UpdatedAt = ks.clock()
	}
}

// SecretSlot reports which of key's secrets rawKey is: SecretSlotCurrent,
// SecretSlotPrevious, or "" for neither. It does not authenticate.
func (ks *KeyStore) SecretSlot(key *APIKey, rawKey string) string {
	if key == nil || rawKey == "" {
		return ""
	}
	hash := HashKey(rawKey)
	ks.mu.RLock()
	defer ks.mu.RUnlock()
	cur := ks.byID[key.ID]
	if cur == nil {
		cur = key
	}
	switch hash {
	case cur.KeyHash:
		return SecretSlotCurrent
	case cur.PrevKeyHash:
		return SecretSlotPrevious
	}
	return ""
}
