package server

import (
	"context"
	"encoding/json"
	"errors"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
)

type stubRevocationPublisher struct {
	published []string
	err       error
}

func (s *stubRevocationPublisher) Publish(_ context.Context, keyID string) error {
	s.published = append(s.published, keyID)
	return s.err
}

func TestRevokeKey_BroadcastsWhenKeyAbsentLocally(t *testing.T) {
	h := newTestHandlers("admin-secret")
	pub := &stubRevocationPublisher{}
	h.SetRevocationPublisher(pub)

	req := httptest.NewRequest(http.MethodDelete, "/-/keys/other-replica-key", nil)
	req.URL.RawQuery = "key_id=other-replica-key"
	setAdminAuth(req, "admin-secret")
	rec := httptest.NewRecorder()

	h.RevokeKey(rec, req)

	if rec.Code != http.StatusOK {
		t.Fatalf("expected status 200, got %d; body: %s", rec.Code, rec.Body.String())
	}
	var body map[string]any
	if err := json.Unmarshal(rec.Body.Bytes(), &body); err != nil {
		t.Fatalf("decode response: %v", err)
	}
	if body["status"] != "revoked" {
		t.Fatalf("expected status=revoked, got %v", body["status"])
	}
	if len(pub.published) != 1 || pub.published[0] != "other-replica-key" {
		t.Fatalf("expected broadcast for other-replica-key, got %v", pub.published)
	}
}

func TestRevokeKey_BroadcastFailureWhenKeyAbsentLocally(t *testing.T) {
	h := newTestHandlers("admin-secret")
	pub := &stubRevocationPublisher{err: errors.New("redis unavailable")}
	h.SetRevocationPublisher(pub)

	req := httptest.NewRequest(http.MethodDelete, "/-/keys/other-replica-key", nil)
	req.URL.RawQuery = "key_id=other-replica-key"
	setAdminAuth(req, "admin-secret")
	rec := httptest.NewRecorder()

	h.RevokeKey(rec, req)

	if rec.Code != http.StatusServiceUnavailable {
		t.Fatalf("expected status 503, got %d; body: %s", rec.Code, rec.Body.String())
	}
	if len(pub.published) != 1 || pub.published[0] != "other-replica-key" {
		t.Fatalf("expected broadcast attempt for other-replica-key, got %v", pub.published)
	}
}

func TestRevokeKey_LocalSuccessBroadcasts(t *testing.T) {
	h := newTestHandlers("admin-secret")
	pub := &stubRevocationPublisher{}
	h.SetRevocationPublisher(pub)

	createReq := httptest.NewRequest(http.MethodPost, "/-/keys", strings.NewReader(`{"name":"local-key","owner":"tester"}`))
	createReq.Header.Set("Content-Type", "application/json")
	setAdminAuth(createReq, "admin-secret")
	createRec := httptest.NewRecorder()
	h.CreateKey(createRec, createReq)

	var created map[string]any
	if err := json.Unmarshal(createRec.Body.Bytes(), &created); err != nil {
		t.Fatalf("decode create response: %v", err)
	}
	keyID := created["id"].(string)

	revokeReq := httptest.NewRequest(http.MethodDelete, "/-/keys/"+keyID, nil)
	revokeReq.URL.RawQuery = "key_id=" + keyID
	setAdminAuth(revokeReq, "admin-secret")
	revokeRec := httptest.NewRecorder()
	h.RevokeKey(revokeRec, revokeReq)

	if revokeRec.Code != http.StatusOK {
		t.Fatalf("expected status 200, got %d; body: %s", revokeRec.Code, revokeRec.Body.String())
	}
	if len(pub.published) != 1 || pub.published[0] != keyID {
		t.Fatalf("expected broadcast for %s, got %v", keyID, pub.published)
	}
}

func TestRevokeKey_LocalSuccessWithBroadcastFailure(t *testing.T) {
	h := newTestHandlers("admin-secret")
	pub := &stubRevocationPublisher{err: errors.New("redis unavailable")}
	h.SetRevocationPublisher(pub)

	createReq := httptest.NewRequest(http.MethodPost, "/-/keys", strings.NewReader(`{"name":"local-key-2","owner":"tester"}`))
	createReq.Header.Set("Content-Type", "application/json")
	setAdminAuth(createReq, "admin-secret")
	createRec := httptest.NewRecorder()
	h.CreateKey(createRec, createReq)

	var created map[string]any
	if err := json.Unmarshal(createRec.Body.Bytes(), &created); err != nil {
		t.Fatalf("decode create response: %v", err)
	}
	keyID := created["id"].(string)

	revokeReq := httptest.NewRequest(http.MethodDelete, "/-/keys/"+keyID, nil)
	revokeReq.URL.RawQuery = "key_id=" + keyID
	setAdminAuth(revokeReq, "admin-secret")
	revokeRec := httptest.NewRecorder()
	h.RevokeKey(revokeRec, revokeReq)

	if revokeRec.Code != http.StatusOK {
		t.Fatalf("expected status 200 when local revoke succeeded, got %d; body: %s", revokeRec.Code, revokeRec.Body.String())
	}
	if len(pub.published) != 1 || pub.published[0] != keyID {
		t.Fatalf("expected broadcast attempt for %s, got %v", keyID, pub.published)
	}
}
