package auth

import (
	"strconv"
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
// the secret a rotation replaced, if the key holds one. Both must
// be published: a replica that has not pulled the rotation yet still knows the
// key only by its previous hash, and keeps accepting that secret otherwise.
func (ks *KeyStore) RevokeWithIdentities(id string) (bool, string, string) {
	return ks.RevokeVersionedWithIdentities(id, 0)
}

// RevokeVersioned marks a key as revoked and records its sync version so older
// versioned updates or sync lists cannot outrank the revocation.
func (ks *KeyStore) RevokeVersioned(id string, version int64) bool {
	revoked, _, _ := ks.RevokeVersionedWithIdentities(id, version)
	return revoked
}

// RevokeVersionedWithIdentities is RevokeWithIdentities that also records a
// positive sync version for the revoked key.
func (ks *KeyStore) RevokeVersionedWithIdentities(id string, version int64) (bool, string, string) {
	ks.mu.Lock()
	defer ks.mu.Unlock()
	key := ks.byID[id]
	prev := ""
	if key != nil && key.PrevKeyHash != key.KeyHash {
		prev = key.PrevKeyHash
	}
	if !ks.revokeKeyVersionedLocked(key, version) {
		return false, "", ""
	}
	return true, key.KeyHash, prev
}

// FormatRevocationMessage encodes a Redis revocation broadcast payload with an
// optional positive sync version suffix ("@<version>").
func FormatRevocationMessage(target string, isHash bool, version int64) string {
	msg := target
	if isHash {
		msg = "sha256:" + target
	}
	if version > 0 {
		msg += "@" + strconv.FormatInt(version, 10)
	}
	return msg
}

func splitRevocationVersion(message string) (string, int64) {
	idx := strings.LastIndexByte(message, '@')
	if idx <= 0 || idx == len(message)-1 {
		return message, 0
	}
	rawVersion := message[idx+1:]
	for i := 0; i < len(rawVersion); i++ {
		if rawVersion[i] < '0' || rawVersion[i] > '9' {
			return message, 0
		}
	}
	version, err := strconv.ParseInt(rawVersion, 10, 64)
	if err != nil || version <= 0 {
		return message, 0
	}
	return message[:idx], version
}

// ApplyRevocation consumes the Redis wire format. Credential events invalidate
// the exact hash, even when replicas have different configuration slot orders.
// An optional "@<version>" suffix records the key's sync version on revoke.
// Legacy ID-only events are transient best-effort hints for synced keys; they
// must never revoke a configuration slot. New known-key publishers use hashes.
func (ks *KeyStore) ApplyRevocation(message string) bool {
	target, version := splitRevocationVersion(message)
	ks.mu.Lock()
	defer ks.mu.Unlock()
	if hash, ok := strings.CutPrefix(target, "sha256:"); ok {
		key := ks.byHash[hash]
		if key == nil {
			// The hash may be the secret a rotation replaced: the revoking
			// replica had not pulled the rotation yet.
			if prev := ks.byPrevHash[hash]; prev != nil && prev.PrevKeyHash == hash && ks.byID[prev.ID] == prev {
				key = prev
			}
		}
		return ks.revokeKeyVersionedLocked(key, version)
	}
	key := ks.byID[target]
	if key == nil && version > 0 {
		if exact := ks.byID[message]; exact != nil {
			key = exact
			version = 0
		}
	}
	if key != nil && key.Source == "config" {
		return false
	}
	return ks.revokeKeyVersionedLocked(key, version)
}

func (ks *KeyStore) revokeKeyLocked(key *APIKey) bool {
	return ks.revokeKeyVersionedLocked(key, 0)
}

func (ks *KeyStore) revokeKeyVersionedLocked(key *APIKey, version int64) bool {
	if key == nil || (ks.controlPlane && key.Source == "config") {
		return false
	}
	ks.blockedHashes[key.KeyHash] = true
	// A revoke ends both of a rotated key's secrets.
	if key.PrevKeyHash != "" {
		ks.blockedHashes[key.PrevKeyHash] = true
	}
	if version > 0 && key.Source != "config" {
		if ks.versions == nil {
			ks.versions = make(map[string]int64)
		}
		// Fail-closed: revocation always takes effect even if version is older
		// than ks.versions[key.ID], while advancing the high-water mark so
		// stale versioned updates cannot outrank the revocation.
		if version > ks.versions[key.ID] {
			ks.versions[key.ID] = version
		}
	}
	key.Status = "revoked"
	key.UpdatedAt = ks.now()
	key.mintedAt = time.Time{}
	return true
}
