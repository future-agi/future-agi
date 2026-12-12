package server

import (
	"context"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/auth"
	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/redisstate"
)

// unheldPublisherSpy is the Redis broadcaster as RevokeKey sees it: a credential
// publisher that can also tombstone, by ID, a key this replica does not hold.
type unheldPublisherSpy struct {
	tombstone   error
	tombstoned  []string
	credentials int
}

func (p *unheldPublisherSpy) Publish(context.Context, string) {}
func (p *unheldPublisherSpy) PublishWithError(context.Context, string) error {
	return nil
}
func (p *unheldPublisherSpy) PublishCredentialWithError(context.Context, string, string) error {
	p.credentials++
	return &redisstate.RevocationPublishError{}
}
func (p *unheldPublisherSpy) TombstoneUnheldKeyID(_ context.Context, id string) error {
	p.tombstoned = append(p.tombstoned, id)
	return p.tombstone
}

func revokeCode(t *testing.T, h *KeyHandlers, id string) (int, string) {
	t.Helper()
	req := httptest.NewRequest(http.MethodDelete, "/-/keys/"+id+"?key_id="+id, nil)
	req.Header.Set("Authorization", "Bearer synthetic-unheld-admin")
	w := httptest.NewRecorder()
	h.RevokeKey(w, req)
	var body struct {
		Error struct {
			Code string `json:"code"`
		} `json:"error"`
	}
	_ = json.Unmarshal(w.Body.Bytes(), &body)
	return w.Code, body.Error.Code
}

func TestRevokeOfAnUnheldKeyAnswersTombstonedOnlyWhenTheTombstoneWasWritten(t *testing.T) {
	const unheld = "key_0123456789abcdef01234567"
	for _, tc := range []struct {
		name        string
		tombstone   error
		code        string
		credentials int
	}{
		{"written", nil, "key_not_held_tombstoned", 0},
		{"not_written", &redisstate.RevocationPublishError{}, "revocation_not_broadcast", 1},
	} {
		t.Run(tc.name, func(t *testing.T) {
			ks := auth.NewKeyStore(config.AuthConfig{}, true)
			pub := &unheldPublisherSpy{tombstone: tc.tombstone}
			h := NewKeyHandlers(ks, "synthetic-unheld-admin")
			h.SetRevocationPublisher(pub)

			status, code := revokeCode(t, h, unheld)

			if status != http.StatusServiceUnavailable || code != tc.code {
				t.Errorf("unheld revoke answered %d %q, want 503 %q", status, code, tc.code)
			}
			if len(pub.tombstoned) != 1 || pub.tombstoned[0] != unheld {
				t.Errorf("tombstone attempts = %v, want [%s]", pub.tombstoned, unheld)
			}
			if pub.credentials != tc.credentials {
				t.Errorf("credential publishes = %d, want %d", pub.credentials, tc.credentials)
			}
		})
	}
}

func TestRevokeOfAHeldKeyNeverTombstonesByID(t *testing.T) {
	const raw = "synthetic-unheld-held"
	ks := auth.NewKeyStore(config.AuthConfig{}, true)
	meta := map[string]string{"org_id": "synthetic-org", "user_id": "01234567-89ab-4cde-8fab-0123456789ab"}
	if ks.LoadFromHashes([]auth.SyncedKey{{ID: "key_0123456789abcdef0123abcd", KeyHash: auth.HashKey(raw), Metadata: meta}}) != 1 {
		t.Fatal("held key fixture did not load")
	}
	pub := &unheldPublisherSpy{}
	h := NewKeyHandlers(ks, "synthetic-unheld-admin")
	h.SetRevocationPublisher(pub)

	// The tombstone publish fails, as when Redis is down, on the first try and
	// on a retry: the key stays held here, so the answer never says "not held".
	for attempt := 0; attempt < 2; attempt++ {
		status, code := revokeCode(t, h, "key_0123456789abcdef0123abcd")
		if status != http.StatusServiceUnavailable || code != "revocation_not_broadcast" {
			t.Errorf("held revoke attempt %d answered %d %q", attempt, status, code)
		}
	}
	if len(pub.tombstoned) != 0 {
		t.Errorf("a held key was tombstoned by ID: %v", pub.tombstoned)
	}
}
