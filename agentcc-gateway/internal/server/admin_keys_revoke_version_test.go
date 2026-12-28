package server

import (
	"context"
	"net/http"
	"net/http/httptest"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/auth"
	"github.com/futureagi/agentcc-gateway/internal/config"
)

type stubVersionedCredentialPublisher struct {
	published []string
}

func (s *stubVersionedCredentialPublisher) Publish(_ context.Context, keyID string) {
	s.published = append(s.published, keyID)
}

func (s *stubVersionedCredentialPublisher) PublishCredentialWithError(_ context.Context, keyID, keyHash string) error {
	s.published = append(s.published, auth.FormatRevocationMessage(keyHash, true, 0))
	return nil
}

func (s *stubVersionedCredentialPublisher) PublishCredentialVersionedWithError(_ context.Context, keyID, keyHash string, version int64) error {
	s.published = append(s.published, auth.FormatRevocationMessage(keyHash, true, version))
	return nil
}

func TestRevokeKey_VersionedBroadcastPropagatesToSecondReplica(t *testing.T) {
	raw := "sk-agentcc-e2e-revoke-ver"
	hash := auth.HashKey(raw)
	synced := []auth.SyncedKey{{
		ID:      "key_e2e_ver",
		Name:    "original",
		KeyHash: hash,
		Version: 2,
	}}

	h := newTestHandlers("admin-secret")
	h.keyStore.SyncFromHashes(synced)
	pub := &stubVersionedCredentialPublisher{}
	h.SetRevocationPublisher(pub)

	replica2 := auth.NewKeyStore(config.AuthConfig{})
	replica2.SyncFromHashes(synced)

	req := httptest.NewRequest(http.MethodDelete, "/-/keys/key_e2e_ver?key_id=key_e2e_ver&sync_version=7", nil)
	setAdminAuth(req, "admin-secret")
	rec := httptest.NewRecorder()
	h.RevokeKey(rec, req)

	if rec.Code != http.StatusOK {
		t.Fatalf("status = %d, want 200; body: %s", rec.Code, rec.Body.String())
	}
	if h.keyStore.Authenticate(raw) != nil {
		t.Fatal("revoked key still authenticates on replica 1")
	}
	wantMsg := "sha256:" + hash + "@7"
	if len(pub.published) != 1 || pub.published[0] != wantMsg {
		t.Fatalf("published = %v, want [%q]", pub.published, wantMsg)
	}

	if !replica2.ApplyRevocation(pub.published[0]) {
		t.Fatal("replica 2 ApplyRevocation returned false")
	}
	if replica2.Authenticate(raw) != nil {
		t.Fatal("revoked key still authenticates on replica 2")
	}

	staleName := "stale-rename"
	got, err := replica2.UpdateVersioned("key_e2e_ver", 6, &staleName, nil, nil, nil, nil)
	if err != nil {
		t.Fatalf("replica 2 UpdateVersioned: %v", err)
	}
	if got.Name != "original" {
		t.Fatalf("replica 2 Name = %q, want %q (stale update must be ignored)", got.Name, "original")
	}
}

func TestRevokeKey_RejectsInvalidSyncVersion(t *testing.T) {
	h := newTestHandlers("admin-secret")
	req := httptest.NewRequest(http.MethodDelete, "/-/keys/key_bad_ver?key_id=key_bad_ver&sync_version=0", nil)
	setAdminAuth(req, "admin-secret")
	rec := httptest.NewRecorder()
	h.RevokeKey(rec, req)

	if rec.Code != http.StatusBadRequest {
		t.Fatalf("status = %d, want 400; body: %s", rec.Code, rec.Body.String())
	}
	if _, code := revokeErrorBody(t, rec); code != "invalid_sync_version" {
		t.Fatalf("code = %q, want invalid_sync_version", code)
	}
}
