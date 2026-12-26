package server

import (
	"context"
	"fmt"
	"net/http"
	"net/http/httptest"
	"slices"
	"strings"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/auth"
	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/redisstate"
)

type credentialPublisherSpy struct {
	publish func(string, string) error
	legacy  int
}

func (p *credentialPublisherSpy) Publish(context.Context, string) { p.legacy++ }
func (p *credentialPublisherSpy) PublishWithError(context.Context, string) error {
	p.legacy++
	return nil
}
func (p *credentialPublisherSpy) PublishCredentialWithError(_ context.Context, id, hash string) error {
	return p.publish(id, hash)
}

func TestAdminRevokeCapturesCredentialIdentity(t *testing.T) {
	for _, known := range []bool{true, false} {
		ks := auth.NewKeyStore(config.AuthConfig{Keys: []config.AuthKeyConfig{{Key: "synthetic-admin-identity"}}}, false)
		id := "cfg_1"
		wantStatus := http.StatusOK
		if !known {
			id, wantStatus = "synthetic-unknown", http.StatusServiceUnavailable
		}
		calls := 0
		pub := &credentialPublisherSpy{publish: func(gotID, hash string) error {
			calls++
			if gotID != id {
				t.Error("publisher diagnostic ID changed")
			}
			if known {
				if hash != auth.HashKey("synthetic-admin-identity") || ks.Authenticate("synthetic-admin-identity") != nil {
					t.Error("credential publisher requires atomic identity capture and local-first revocation")
				}
				return nil
			}
			if hash != "" {
				t.Error("unknown admin ID fabricated an identity")
			}
			return &redisstate.RevocationPublishError{}
		}}
		h := NewKeyHandlers(ks, "synthetic-identity-admin")
		h.SetRevocationPublisher(pub)
		req := httptest.NewRequest(http.MethodDelete, "/-/keys/"+id+"?key_id="+id, nil)
		req.Header.Set("Authorization", "Bearer synthetic-identity-admin")
		w := httptest.NewRecorder()
		h.RevokeKey(w, req)
		if w.Code != wantStatus || calls != 1 || pub.legacy != 0 {
			t.Errorf("identity dispatch: status=%d calls=%d legacy=%d", w.Code, calls, pub.legacy)
		}
		if !known && ks.Authenticate("synthetic-admin-identity") == nil {
			t.Error("unknown ID must not disable configured credential")
		}
	}
}

type untilPublisherSpy struct {
	credentialPublisherSpy
	until map[string]time.Time
	ended []string
}

func (p *untilPublisherSpy) PublishCredentialUntil(_ context.Context, _, hash string, until time.Time) error {
	p.until[hash] = until
	return &redisstate.RevocationPublishError{}
}
func (p *untilPublisherSpy) EndSecret(hash string) { p.ended = append(p.ended, hash) }

// A revocation that Redis does not take is told for both secrets of a rotated key, with
// the time at which the key ends. A secret that a push ends is told by itself.
func TestAdminTellsEverySecretThatEnds(t *testing.T) {
	ks := auth.NewKeyStore(config.AuthConfig{Enabled: true}, true)
	pub := &untilPublisherSpy{until: map[string]time.Time{}}
	h := NewKeyHandlers(ks, "synthetic-identity-admin")
	h.SetRevocationPublisher(pub)
	call := func(method, path, body string, handle http.HandlerFunc) int {
		req := httptest.NewRequest(method, path, strings.NewReader(body))
		req.Header.Set("Authorization", "Bearer synthetic-identity-admin")
		w := httptest.NewRecorder()
		handle(w, req)
		return w.Code
	}
	first, second, third := auth.HashKey("synthetic-first"), auth.HashKey("synthetic-second"), auth.HashKey("synthetic-third")
	ends := time.Now().Add(time.Hour).UTC().Truncate(time.Second)
	push := func(hash, rest string) {
		t.Helper()
		body := fmt.Sprintf(`{"keys":[{"id":"key_rotated","name":"n","owner":"o","key_hash":%q,"key_prefix":"sk","metadata":{"org_id":"o"},"expires_at":%q%s}]}`, hash, ends.Format(time.RFC3339), rest)
		if code := call(http.MethodPost, "/-/keys/sync", body, h.ImportKeys); code != http.StatusOK {
			t.Fatalf("push: %d", code)
		}
	}
	push(first, "")
	push(second, fmt.Sprintf(`,"previous_key_expires_at":%q`, time.Now().Add(-time.Second).UTC().Format(time.RFC3339)))
	if !slices.Equal(pub.ended, []string{first}) {
		t.Fatalf("a rotation without grace ends %q", pub.ended)
	}
	push(third, fmt.Sprintf(`,"previous_key_hash":%q,"previous_key_expires_at":%q`, second, ends.Format(time.RFC3339)))
	if len(pub.ended) != 1 {
		t.Fatalf("a rotation with grace ends %q", pub.ended[1:])
	}
	if code := call(http.MethodDelete, "/-/keys/key_rotated?key_id=key_rotated", "", h.RevokeKey); code != http.StatusServiceUnavailable {
		t.Errorf("a revocation that is not passed on: %d", code)
	}
	if len(pub.until) != 2 || !pub.until[third].Equal(ends) || !pub.until[second].Equal(ends) {
		t.Errorf("told %v, want both secrets until %v", pub.until, ends)
	}
}

// TH-14033: revoking a rotated key publishes the secret the rotation replaced
// too, so a replica that has not pulled the rotation stops accepting it.
func TestAdminRevokePublishesRotatedKeysPreviousSecret(t *testing.T) {
	ks := auth.NewKeyStore(config.AuthConfig{Enabled: true}, true)
	key := auth.SyncedKey{ID: "key_rotated", KeyHash: auth.HashKey("synthetic-old-secret"),
		Metadata: map[string]string{"org_id": "synthetic-org"}}
	ks.LoadFromHashes([]auth.SyncedKey{key})
	expires := time.Now().Add(time.Hour)
	key.KeyHash, key.PrevKeyHash, key.PrevExpiresAt = auth.HashKey("synthetic-new-secret"), key.KeyHash, &expires
	if ks.LoadFromHashes([]auth.SyncedKey{key}) != 1 {
		t.Fatal("rotation push not loaded")
	}

	var published []string
	pub := &credentialPublisherSpy{publish: func(_, hash string) error {
		published = append(published, hash)
		return nil
	}}
	h := NewKeyHandlers(ks, "synthetic-identity-admin")
	h.SetRevocationPublisher(pub)
	req := httptest.NewRequest(http.MethodDelete, "/-/keys/key_rotated?key_id=key_rotated", nil)
	req.Header.Set("Authorization", "Bearer synthetic-identity-admin")
	w := httptest.NewRecorder()
	h.RevokeKey(w, req)

	want := []string{auth.HashKey("synthetic-new-secret"), auth.HashKey("synthetic-old-secret")}
	if w.Code != http.StatusOK || len(published) != 2 || published[0] != want[0] || published[1] != want[1] {
		t.Fatalf("status=%d published=%v, want 200 and both hashes", w.Code, published)
	}
	if ks.Authenticate("synthetic-old-secret") != nil || ks.Authenticate("synthetic-new-secret") != nil {
		t.Fatal("a secret of the revoked key still authenticates locally")
	}
}
