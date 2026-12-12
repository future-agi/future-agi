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
		// A held key publishes its credential identity. An ID this replica does not
		// hold has no identity: it is sent by id only, and the answer says so.
		wantCalls, wantLegacy := 1, 0
		if !known {
			wantCalls, wantLegacy = 0, 1
		}
		if w.Code != wantStatus || calls != wantCalls || pub.legacy != wantLegacy {
			t.Errorf("identity dispatch: status=%d calls=%d legacy=%d", w.Code, calls, pub.legacy)
		}
		if !known {
			var body struct {
				Error struct {
					Code string `json:"code"`
				} `json:"error"`
			}
			if json.Unmarshal(w.Body.Bytes(), &body) != nil || body.Error.Code != "key_not_held_id_broadcast" {
				t.Errorf("unheld ID answered code %q, want key_not_held_id_broadcast", body.Error.Code)
			}
		}
		if !known && ks.Authenticate("synthetic-admin-identity") == nil {
			t.Error("unknown ID must not disable configured credential")
		}
	}
}
