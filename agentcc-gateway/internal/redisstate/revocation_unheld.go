package redisstate

import (
	"context"
	"regexp"

	"github.com/futureagi/agentcc-gateway/internal/auth"
	"github.com/redis/go-redis/v9"
)

// mintedKeyID matches key IDs backed by random, never-reissued identities:
// admin-created keys (auth newKeyID: "key_" + 24 lowercase hex) and hosted
// authoring meter keys ("harness_authoring_" + canonical lowercase UUID).
// Configuration slots (cfg_N) and counter IDs (key_N) can be reused by a later
// key, so they are never tombstoned by ID.
var mintedKeyID = regexp.MustCompile(`^(?:key_[0-9a-f]{24}|harness_authoring_[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})$`)

// TombstoneUnheldKeyIDVersioned records the durable raw key ID tombstone and
// broadcasts a versioned ID payload when version > 0.
func (b *KeyRevocationBroadcaster) TombstoneUnheldKeyIDVersioned(ctx context.Context, keyID string, version int64) error {
	return b.TombstoneUnheldKeyID(withRevocationVersion(ctx, version), keyID)
}

// TombstoneUnheldKeyID records the revocation of a key this replica does not
// hold, so every replica refuses it at its next credential check, then sends the
// ID on the revocation channel. The ID goes into the ID tombstone set that
// CheckCredentialRevocation reads on every admission, alongside the hash set; a
// replica that still holds the key refuses it even if it misses the message.
//
// It returns nil only when the tombstone was written. An ID that is not of the
// minted random form is never written and gets an error, as does any Redis
// failure; the caller then answers as for any revocation not broadcast.
func (b *KeyRevocationBroadcaster) TombstoneUnheldKeyID(ctx context.Context, keyID string) error {
	if !mintedKeyID.MatchString(keyID) || b == nil || b.client == nil || ctx.Err() != nil {
		return &RevocationPublishError{}
	}
	err := b.client.Do(func(rdb redis.UniversalClient) error {
		// No expiry, as for credential tombstones: a restarted reader must not
		// reopen the key.
		return rdb.SAdd(ctx, legacyKeyRevocationTombstones, keyID).Err()
	})
	if err != nil || ctx.Err() != nil {
		return credentialPublishFailure(keyID)
	}
	payload := auth.FormatRevocationMessage(keyID, false, revocationVersionFromContext(ctx))
	// Delivery is best effort; the tombstone above is what every replica reads.
	_ = b.client.Do(func(rdb redis.UniversalClient) error {
		return rdb.Publish(ctx, keyRevocationChannel, payload).Err()
	})
	return nil
}
