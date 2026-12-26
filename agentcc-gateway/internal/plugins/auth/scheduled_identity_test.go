package auth

import (
	"context"
	"net/http"
	"testing"
	"time"

	authpkg "github.com/futureagi/agentcc-gateway/internal/auth"
	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/models"
)

func scheduledPluginFixture(t *testing.T) (*authpkg.KeyStore, *Plugin, authpkg.SyncedKey) {
	t.Helper()
	keys := authpkg.NewKeyStore(config.AuthConfig{Enabled: true})
	sk := authpkg.SyncedKey{ID: "sync-id", KeyHash: authpkg.HashKey("synthetic-sync-key"), Metadata: map[string]string{"org_id": "org-x"}}
	keys.SyncFromHashes([]authpkg.SyncedKey{sk})
	return keys, New(keys, true), sk
}

func runScheduled(t *testing.T, p *Plugin, ctx context.Context) *models.APIError {
	t.Helper()
	rc := models.AcquireRequestContext()
	defer rc.Release()
	return p.ProcessRequest(ctx, rc).Error
}

// The periodic key sync rebuilds key objects. A job bound before the rebuild
// still runs when the replacement has the same identity.
func TestScheduledKeyReplacedByAnEqualOneStillRuns(t *testing.T) {
	keys, p, sk := scheduledPluginFixture(t)
	bound := keys.Get(sk.ID)
	ctx, ok := keys.BindScheduledKey(context.Background(), bound.ScheduledIdentity())
	if !ok {
		t.Fatal("bind failed")
	}
	keys.SyncFromHashes([]authpkg.SyncedKey{sk})
	if keys.Get(sk.ID) == bound {
		t.Fatal("the sync did not replace the key object; the test would prove nothing")
	}
	if err := runScheduled(t, p, ctx); err != nil {
		t.Fatalf("plugin refused an equal replacement key: %v", err)
	}
}

// A key that is gone or has another hash or organization is not proven to be
// the bound identity: the answer is retryable (503), not the terminal 401.
func TestScheduledKeyIdentityNotProvenIsRetryable(t *testing.T) {
	for name, replacement := range map[string][]authpkg.SyncedKey{
		"deleted": {{ID: "other", KeyHash: authpkg.HashKey("other")}},
		"rotated": {{ID: "sync-id", KeyHash: authpkg.HashKey("replacement"), Metadata: map[string]string{"org_id": "org-x"}}},
		"moved":   {{ID: "sync-id", KeyHash: authpkg.HashKey("synthetic-sync-key"), Metadata: map[string]string{"org_id": "org-y"}}},
	} {
		t.Run(name, func(t *testing.T) {
			keys, p, sk := scheduledPluginFixture(t)
			ctx, ok := keys.BindScheduledKey(context.Background(), keys.Get(sk.ID).ScheduledIdentity())
			if !ok {
				t.Fatal("bind failed")
			}
			keys.SyncFromHashes(replacement)
			err := runScheduled(t, p, ctx)
			if err == nil || err.Status != http.StatusServiceUnavailable {
				t.Fatalf("got %v, want a retryable 503", err)
			}
		})
	}
}

// Identity is proven against the current key, and its current grants apply: a
// model removed from the key after the job was bound is refused.
func TestScheduledKeyNarrowedAfterBindEnforcesCurrentGrants(t *testing.T) {
	keys, p, sk := scheduledPluginFixture(t)
	ctx, ok := keys.BindScheduledKey(context.Background(), keys.Get(sk.ID).ScheduledIdentity())
	if !ok {
		t.Fatal("bind failed")
	}
	narrowed := sk
	narrowed.Models = []string{"granted-model"}
	keys.SyncFromHashes([]authpkg.SyncedKey{narrowed})
	for model, want := range map[string]int{"granted-model": 0, "other-model": http.StatusForbidden} {
		rc := models.AcquireRequestContext()
		rc.Model = model
		err := p.ProcessRequest(ctx, rc).Error
		rc.Release()
		if (want == 0 && err != nil) || (want != 0 && (err == nil || err.Status != want)) {
			t.Errorf("model %q: got %v, want status %d", model, err, want)
		}
	}
}

func TestScheduledKeyRevokedAfterBindIsRefused(t *testing.T) {
	keys, p, sk := scheduledPluginFixture(t)
	ctx, ok := keys.BindScheduledKey(context.Background(), keys.Get(sk.ID).ScheduledIdentity())
	if !ok {
		t.Fatal("bind failed")
	}
	keys.Revoke(sk.ID)
	if err := runScheduled(t, p, ctx); err == nil || err.Status != http.StatusUnauthorized {
		t.Fatalf("got %v, want 401", err)
	}
}

// TH-14033: a key rotated with a grace period still runs a job bound to the
// secret it replaced; once that grace period is over, the job is refused.
func TestScheduledKeyRotatedDuringGraceStillRuns(t *testing.T) {
	for name, tc := range map[string]struct {
		expires time.Duration
		want    int
	}{
		"grace running": {expires: time.Hour, want: 0},
		"grace over":    {expires: -time.Second, want: http.StatusServiceUnavailable},
	} {
		t.Run(name, func(t *testing.T) {
			keys, p, sk := scheduledPluginFixture(t)
			ctx, ok := keys.BindScheduledKey(context.Background(), keys.Get(sk.ID).ScheduledIdentity())
			if !ok {
				t.Fatal("bind failed")
			}
			expires := time.Now().Add(tc.expires)
			rotated := sk
			rotated.KeyHash = authpkg.HashKey("synthetic-rotated-key")
			rotated.PrevKeyHash = sk.KeyHash
			rotated.PrevExpiresAt = &expires
			keys.SyncFromHashes([]authpkg.SyncedKey{rotated})
			err := runScheduled(t, p, ctx)
			if (tc.want == 0 && err != nil) || (tc.want != 0 && (err == nil || err.Status != tc.want)) {
				t.Fatalf("got %v, want status %d", err, tc.want)
			}
		})
	}
}
