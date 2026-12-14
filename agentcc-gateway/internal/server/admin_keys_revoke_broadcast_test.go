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
	if body["status"] != "revoked" || body["held_locally"] != false || body["code"] != "revocation_broadcast_sent" {
		t.Fatalf("expected distinct non-local revocation body, got %v", body)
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
	var errResp struct {
		Error struct {
			Type string `json:"type"`
			Code string `json:"code"`
		} `json:"error"`
	}
	if err := json.Unmarshal(rec.Body.Bytes(), &errResp); err != nil {
		t.Fatalf("decode 503 response: %v", err)
	}
	if errResp.Error.Code != "revocation_broadcast_failed" || errResp.Error.Type != "server_error" {
		t.Fatalf("expected server_error/revocation_broadcast_failed, got %+v", errResp.Error)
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
	var localBody map[string]any
	if err := json.Unmarshal(revokeRec.Body.Bytes(), &localBody); err != nil {
		t.Fatalf("decode local revoke response: %v", err)
	}
	if len(localBody) != 1 || localBody["status"] != "revoked" {
		t.Fatalf("expected plain {status:revoked} for local revoke, got %v", localBody)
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
