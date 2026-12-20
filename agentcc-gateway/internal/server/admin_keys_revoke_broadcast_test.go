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

// stubErrorRevocationPublisher records each broadcast and reports err from
// PublishWithError, as the Redis broadcaster does.
type stubErrorRevocationPublisher struct {
	published []string
	err       error
}

func (s *stubErrorRevocationPublisher) Publish(ctx context.Context, keyID string) {
	_ = s.PublishWithError(ctx, keyID)
}

func (s *stubErrorRevocationPublisher) PublishWithError(_ context.Context, keyID string) error {
	s.published = append(s.published, keyID)
	return s.err
}

// stubLogOnlyRevocationPublisher implements only the log-only interface.
type stubLogOnlyRevocationPublisher struct {
	published []string
}

func (s *stubLogOnlyRevocationPublisher) Publish(_ context.Context, keyID string) {
	s.published = append(s.published, keyID)
}

func revokeForBroadcastTest(h *KeyHandlers, keyID string) *httptest.ResponseRecorder {
	req := httptest.NewRequest(http.MethodDelete, "/-/keys/"+keyID, nil)
	req.URL.RawQuery = "key_id=" + keyID
	setAdminAuth(req, "admin-secret")
	rec := httptest.NewRecorder()
	h.RevokeKey(rec, req)
	return rec
}

func revokeErrorBody(t *testing.T, rec *httptest.ResponseRecorder) (string, string) {
	t.Helper()
	var errResp struct {
		Error struct {
			Type string `json:"type"`
			Code string `json:"code"`
		} `json:"error"`
	}
	if err := json.Unmarshal(rec.Body.Bytes(), &errResp); err != nil {
		t.Fatalf("decode error response: %v; body: %s", err, rec.Body.String())
	}
	return errResp.Error.Type, errResp.Error.Code
}

// A replica that does not hold the key still broadcasts its revocation, but
// never answers 200: a sent message does not prove any replica revoked it.
func TestRevokeBroadcast_NotHeldHereBroadcastsAndIsNeverConfirmed(t *testing.T) {
	h := newTestHandlers("admin-secret")
	pub := &stubErrorRevocationPublisher{}
	h.SetRevocationPublisher(pub)

	rec := revokeForBroadcastTest(h, "key_0123456789abcdef01234567")

	if rec.Code != http.StatusNotFound {
		t.Fatalf("status %d, want 404; body: %s", rec.Code, rec.Body.String())
	}
	if _, code := revokeErrorBody(t, rec); code != "key_not_found" {
		t.Fatalf("code %q, want key_not_found", code)
	}
	if len(pub.published) != 1 || pub.published[0] != "key_0123456789abcdef01234567" {
		t.Fatalf("published %v, want one broadcast of the key id", pub.published)
	}
}

func TestRevokeBroadcast_NotHeldHereBroadcastFailureIsRetryable503(t *testing.T) {
	h := newTestHandlers("admin-secret")
	pub := &stubErrorRevocationPublisher{err: errors.New("dial tcp 10.0.0.7:6379: connection refused")}
	h.SetRevocationPublisher(pub)

	rec := revokeForBroadcastTest(h, "key_0123456789abcdef01234567")

	if rec.Code != http.StatusServiceUnavailable {
		t.Fatalf("status %d, want 503; body: %s", rec.Code, rec.Body.String())
	}
	if typ, code := revokeErrorBody(t, rec); typ != "server_error" || code != "revocation_not_broadcast" {
		t.Fatalf("got %s/%s, want server_error/revocation_not_broadcast", typ, code)
	}
	if body := rec.Body.String(); strings.Contains(body, "10.0.0.7") || strings.Contains(body, "connection refused") {
		t.Fatalf("503 body exposes transport details: %s", body)
	}
	if len(pub.published) != 1 {
		t.Fatalf("published %v, want one attempt", pub.published)
	}
}

func TestRevokeBroadcast_HeldHereRevokesAndBroadcasts(t *testing.T) {
	h := newTestHandlers("admin-secret")
	pub := &stubErrorRevocationPublisher{}
	h.SetRevocationPublisher(pub)
	created, raw := h.keyStore.Create("local-key", "", nil, nil, nil)

	rec := revokeForBroadcastTest(h, created.ID)

	if rec.Code != http.StatusOK {
		t.Fatalf("status %d, want 200; body: %s", rec.Code, rec.Body.String())
	}
	var body map[string]any
	if err := json.Unmarshal(rec.Body.Bytes(), &body); err != nil {
		t.Fatalf("decode response: %v", err)
	}
	if len(body) != 1 || body["status"] != "revoked" {
		t.Fatalf("body %v, want exactly {status: revoked}", body)
	}
	if len(pub.published) != 1 || pub.published[0] != created.ID {
		t.Fatalf("published %v, want [%s]", pub.published, created.ID)
	}
	if h.keyStore.Authenticate(raw) != nil {
		t.Fatal("revoked key still authenticates on the replica that held it")
	}
}

// A replica that held the key revokes it at once, but a failed broadcast is
// not reported as a confirmed delete: the other replicas may still hold it.
func TestRevokeBroadcast_HeldHereBroadcastFailureIsRetryable503(t *testing.T) {
	h := newTestHandlers("admin-secret")
	pub := &stubErrorRevocationPublisher{err: errors.New("redis unavailable")}
	h.SetRevocationPublisher(pub)
	created, raw := h.keyStore.Create("local-key-2", "", nil, nil, nil)

	rec := revokeForBroadcastTest(h, created.ID)

	if rec.Code != http.StatusServiceUnavailable {
		t.Fatalf("status %d, want 503; body: %s", rec.Code, rec.Body.String())
	}
	if typ, code := revokeErrorBody(t, rec); typ != "server_error" || code != "revocation_not_broadcast" {
		t.Fatalf("got %s/%s, want server_error/revocation_not_broadcast", typ, code)
	}
	if h.keyStore.Authenticate(raw) != nil {
		t.Fatal("key still authenticates on the replica that held it after a failed broadcast")
	}
}

func TestRevokeBroadcast_LogOnlyPublisherNotHeldHereIs404(t *testing.T) {
	h := newTestHandlers("admin-secret")
	pub := &stubLogOnlyRevocationPublisher{}
	h.SetRevocationPublisher(pub)

	rec := revokeForBroadcastTest(h, "key_0123456789abcdef01234567")

	if rec.Code != http.StatusNotFound {
		t.Fatalf("status %d, want 404; body: %s", rec.Code, rec.Body.String())
	}
	if len(pub.published) != 1 {
		t.Fatalf("published %v, want one broadcast", pub.published)
	}
}

func TestRevokeBroadcast_SingleInstanceNotHeldIs404(t *testing.T) {
	h := newTestHandlers("admin-secret")

	rec := revokeForBroadcastTest(h, "key_0123456789abcdef01234567")

	if rec.Code != http.StatusNotFound {
		t.Fatalf("status %d, want 404; body: %s", rec.Code, rec.Body.String())
	}
	if _, code := revokeErrorBody(t, rec); code != "key_not_found" {
		t.Fatalf("code %q, want key_not_found", code)
	}
}
