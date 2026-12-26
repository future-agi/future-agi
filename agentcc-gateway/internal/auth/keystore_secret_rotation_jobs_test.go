package auth

import (
	"context"
	"testing"
	"time"
)

// TH-14033 review: async and scheduled jobs pin the key hash recorded when
// they were submitted. A rotation with a grace period must not kill them:
// a job pinned to the previous secret runs while that secret's grace period
// runs, exactly as a live request with it would, and is refused after.

func jobPinnedTo(ks *KeyStore, raw string) ScheduledIdentity {
	key := ks.Authenticate(raw)
	if key == nil {
		return ScheduledIdentity{}
	}
	id := key.ScheduledIdentity()
	id.hash = HashKey(raw)
	return id
}

func TestSecretRotation_JobPinnedToPreviousSecretRunsDuringGrace(t *testing.T) {
	ks, clock := secretRotationStore()
	original := secretRotationKey("sk-agentcc-old")
	ks.LoadFromHashes([]SyncedKey{original})
	job := jobPinnedTo(ks, "sk-agentcc-old")
	if job.hash == "" {
		t.Fatal("submission did not authenticate")
	}

	ks.LoadFromHashes([]SyncedKey{rotated(original, "sk-agentcc-new", "sk-agentcc-old", clock.Now().Add(24*time.Hour))})

	ctx, ok := ks.BindScheduledKey(context.Background(), job)
	if !ok {
		t.Fatal("a job pinned to the previous secret was refused during its grace period")
	}
	if cur, bound := CurrentScheduledKey(ctx); !bound || cur == nil || cur.ID != "key_rotating" {
		t.Fatalf("CurrentScheduledKey = (%v, %v), want the rotated key", cur, bound)
	}
	if cur, honoured := ks.ScheduledKeyNow(ctx); cur == nil || !honoured {
		t.Fatalf("ScheduledKeyNow = (%v, %v), want the rotated key, honoured", cur, honoured)
	}

	// A job submitted with the new secret binds too.
	if _, ok := ks.BindScheduledKey(context.Background(), jobPinnedTo(ks, "sk-agentcc-new")); !ok {
		t.Fatal("a job pinned to the new secret was refused")
	}
}

func TestSecretRotation_JobPinnedToPreviousSecretFailsAfterGrace(t *testing.T) {
	ks, clock := secretRotationStore()
	original := secretRotationKey("sk-agentcc-old")
	ks.LoadFromHashes([]SyncedKey{original})
	job := jobPinnedTo(ks, "sk-agentcc-old")
	ks.LoadFromHashes([]SyncedKey{rotated(original, "sk-agentcc-new", "sk-agentcc-old", clock.Now().Add(time.Hour))})

	// Bound during the grace period, then the grace period ends mid-run.
	ctx, ok := ks.BindScheduledKey(context.Background(), job)
	if !ok {
		t.Fatal("bind during grace failed")
	}
	clock.Advance(time.Hour + time.Second)

	if cur, bound := CurrentScheduledKey(ctx); !bound || cur != nil {
		t.Fatalf("after grace CurrentScheduledKey = (%v, %v), want (nil, true)", cur, bound)
	}
	if cur, honoured := ks.ScheduledKeyNow(ctx); cur == nil || honoured {
		t.Fatalf("after grace ScheduledKeyNow = (%v, %v), want the key, not honoured", cur, honoured)
	}
	if _, ok := ks.BindScheduledKey(context.Background(), job); ok {
		t.Fatal("a job pinned to an expired previous secret was bound")
	}
	// A job pinned to the current secret is unaffected.
	if _, ok := ks.BindScheduledKey(context.Background(), jobPinnedTo(ks, "sk-agentcc-new")); !ok {
		t.Fatal("a job pinned to the current secret was refused")
	}
}

func TestSecretRotation_JobPinnedToPreviousSecretFailsAfterRevoke(t *testing.T) {
	ks, clock := secretRotationStore()
	original := secretRotationKey("sk-agentcc-old")
	ks.LoadFromHashes([]SyncedKey{original})
	job := jobPinnedTo(ks, "sk-agentcc-old")
	ks.LoadFromHashes([]SyncedKey{rotated(original, "sk-agentcc-new", "sk-agentcc-old", clock.Now().Add(24*time.Hour))})
	ctx, ok := ks.BindScheduledKey(context.Background(), job)
	if !ok {
		t.Fatal("bind during grace failed")
	}

	if !ks.Revoke("key_rotating") {
		t.Fatal("revoke failed")
	}
	if cur, bound := CurrentScheduledKey(ctx); !bound || cur != nil {
		t.Fatalf("after revoke CurrentScheduledKey = (%v, %v), want (nil, true)", cur, bound)
	}
	if _, ok := ks.BindScheduledKey(context.Background(), job); ok {
		t.Fatal("a job of a revoked key was bound")
	}
}

func TestSecretRotation_JobPinnedTwoRotationsBackFails(t *testing.T) {
	ks, clock := secretRotationStore()
	original := secretRotationKey("sk-agentcc-v1")
	ks.LoadFromHashes([]SyncedKey{original})
	job := jobPinnedTo(ks, "sk-agentcc-v1")
	ks.LoadFromHashes([]SyncedKey{rotated(original, "sk-agentcc-v2", "sk-agentcc-v1", clock.Now().Add(24*time.Hour))})
	// Rotating again ends v1 at once: only the most recent secret is previous.
	ks.LoadFromHashes([]SyncedKey{rotated(original, "sk-agentcc-v3", "sk-agentcc-v2", clock.Now().Add(24*time.Hour))})

	if _, ok := ks.BindScheduledKey(context.Background(), job); ok {
		t.Fatal("a job pinned to a secret two rotations back was bound")
	}
}

// A late push from two rotations back must not bring the older secret back.
func TestSecretRotation_PushFromTwoRotationsBackIgnored(t *testing.T) {
	ks, clock := secretRotationStore()
	original := secretRotationKey("sk-agentcc-v1")
	ks.LoadFromHashes([]SyncedKey{original})
	first := rotated(original, "sk-agentcc-v2", "sk-agentcc-v1", clock.Now().Add(24*time.Hour))
	ks.LoadFromHashes([]SyncedKey{first})
	ks.LoadFromHashes([]SyncedKey{rotated(original, "sk-agentcc-v3", "sk-agentcc-v2", clock.Now().Add(24*time.Hour))})

	// The push of the first rotation arrives late.
	if loaded := ks.LoadFromHashes([]SyncedKey{first}); loaded != 0 {
		t.Fatalf("late push loaded %d, want 0", loaded)
	}
	mustAuth(t, ks, "sk-agentcc-v3", "current secret after a late push")
	mustAuth(t, ks, "sk-agentcc-v2", "previous secret after a late push")
	mustReject(t, ks, "sk-agentcc-v1", "secret two rotations back after a late push")
}

// Revoking right after a rotation tombstones both secrets, and a replica that
// has rotated resolves a revocation of the previous hash to the key.
func TestSecretRotation_RevocationCoversPreviousSecret(t *testing.T) {
	ks, clock := secretRotationStore()
	original := secretRotationKey("sk-agentcc-old")
	ks.LoadFromHashes([]SyncedKey{original})
	ks.LoadFromHashes([]SyncedKey{rotated(original, "sk-agentcc-new", "sk-agentcc-old", clock.Now().Add(24*time.Hour))})

	ok, cur, prev := ks.RevokeWithIdentities("key_rotating")
	if !ok || cur != HashKey("sk-agentcc-new") || prev != HashKey("sk-agentcc-old") {
		t.Fatalf("RevokeWithIdentities = (%v, %q, %q), want both hashes", ok, cur, prev)
	}

	// Another replica that rotated receives the hash published by a replica
	// that had not pulled the rotation yet: the previous one.
	other, otherClock := secretRotationStore()
	otherClock.t = clock.Now()
	other.LoadFromHashes([]SyncedKey{original})
	other.LoadFromHashes([]SyncedKey{rotated(original, "sk-agentcc-new", "sk-agentcc-old", clock.Now().Add(24*time.Hour))})
	if !other.ApplyRevocation("sha256:" + HashKey("sk-agentcc-old")) {
		t.Fatal("a revocation of the previous hash did not resolve to the rotated key")
	}
	mustReject(t, other, "sk-agentcc-new", "current secret after revoke by previous hash")
	mustReject(t, other, "sk-agentcc-old", "previous secret after revoke by previous hash")

	// A replica that has not pulled the rotation receives the previous hash
	// as well, and stops accepting the old secret.
	lagging, _ := secretRotationStore()
	lagging.LoadFromHashes([]SyncedKey{original})
	if !lagging.ApplyRevocation("sha256:" + prev) {
		t.Fatal("a lagging replica did not apply the revocation of the previous hash")
	}
	mustReject(t, lagging, "sk-agentcc-old", "old secret on a lagging replica after revoke")
}
