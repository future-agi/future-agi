package auth

import (
	"strings"
	"time"
)

// RevokeWithIdentity captures the credential hash and revokes under the same
// lock. Returning the current slot's hash in a later Get would race a sync or
// replacement. Retries retain the identity even when already locally revoked.
func (ks *KeyStore) RevokeWithIdentity(id string) (bool, string) {
	revoked, hash, _ := ks.RevokeWithIdentities(id)
	return revoked, hash
}

// RevokeWithIdentities is RevokeWithIdentity that also returns the hash of
// the secret a rotation replaced, if the key holds one (TH-14033). Both must
// be published: a replica that has not pulled the rotation yet still knows the
// key only by its previous hash, and keeps accepting that secret otherwise.
func (ks *KeyStore) RevokeWithIdentities(id string) (bool, string, string) {
	ks.mu.Lock()
	defer ks.mu.Unlock()
	key := ks.byID[id]
	prev := ""
	if key != nil && key.PrevKeyHash != key.KeyHash {
		prev = key.PrevKeyHash
	}
	if !ks.revokeKeyLocked(key) {
		return false, "", ""
	}
	return true, key.KeyHash, prev
}

// ApplyRevocation consumes the Redis wire format. Credential events invalidate
// the exact hash, even when replicas have different configuration slot orders.
// Legacy ID-only events are transient best-effort hints for synced keys; they
// must never revoke a configuration slot. New known-key publishers use hashes.
func (ks *KeyStore) ApplyRevocation(message string) bool {
	ks.mu.Lock()
	defer ks.mu.Unlock()
	if hash, ok := strings.CutPrefix(message, "sha256:"); ok {
		key := ks.byHash[hash]
		if key == nil {
			// The hash may be the secret a rotation replaced: the revoking
			// replica had not pulled the rotation yet (TH-14033).
			if prev := ks.byPrevHash[hash]; prev != nil && prev.PrevKeyHash == hash && ks.byID[prev.ID] == prev {
				key = prev
			}
		}
		return ks.revokeKeyLocked(key)
	}
	key := ks.byID[message]
	if key != nil && key.Source == "config" {
		return false
	}
	return ks.revokeKeyLocked(key)
}

func (ks *KeyStore) revokeKeyLocked(key *APIKey) bool {
	if key == nil || (ks.controlPlane && key.Source == "config") {
		return false
	}
	ks.blockedHashes[key.KeyHash] = true
	// A revoke ends both of a rotated key's secrets (TH-14033).
	if key.PrevKeyHash != "" {
		ks.blockedHashes[key.PrevKeyHash] = true
	}
	key.Status = "revoked"
	key.UpdatedAt = ks.now()
	key.mintedAt = time.Time{}
	return true
}
