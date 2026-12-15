package server

import (
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/auth"
	"github.com/futureagi/agentcc-gateway/internal/config"
)

// pythonISOFormat is the layout of Python's datetime.isoformat() for an aware
// UTC time with microseconds, which is how Simulate writes expires_at.
const pythonISOFormat = "2006-01-02T15:04:05.000000-07:00"

// sandboxKeyCreateBody is the create request Simulate sends for one sandbox
// run (futureagi/simulate/services/sandbox_ephemeral_key.py): a models-scoped,
// spend-capped key with an expiry, and no org_id or user_id. It returns the
// body and the expiry it carries.
func sandboxKeyCreateBody(t *testing.T) (string, time.Time) {
	t.Helper()
	expiry := time.Now().Add(time.Hour).UTC().Truncate(time.Microsecond)
	expiresAt := expiry.Format(pythonISOFormat)
	metadata := map[string]string{
		"scopes":           "models",
		"budget_limit_usd": "25.00",
		"budget_period":    "grant",
		"scope":            "simulate_sandbox",
		"run_id":           "attempt-synthetic-1",
		"ephemeral":        "true",
		"expires_at":       expiresAt,
		"ttl_seconds":      "3600",
		"max_spend_usd":    "25.00",
	}
	body, err := json.Marshal(map[string]any{
		"name":       "sandbox-attempt-synthetic-1",
		"owner":      "simulate-sandbox",
		"models":     []string{"openai/gpt-4o-mini"},
		"expires_at": expiresAt,
		"metadata":   metadata,
	})
	if err != nil {
		t.Fatal(err)
	}
	return string(body), expiry
}

// A gateway that loads its keys from the control plane creates only keys that
// name a person, so the sandbox key is answered 400 person_required and Simulate
// launches with its shared harness key (the default
// AGENTCC_REQUIRE_EPHEMERAL_SANDBOX_KEY=false). A standalone gateway creates it,
// with the expiry it was sent.
func TestAdminCreateSandboxKeyByDeploymentMode(t *testing.T) {
	for _, tc := range []struct {
		name         string
		controlPlane bool
		wantStatus   int
		wantCode     string
	}{
		{name: "standalone", controlPlane: false, wantStatus: http.StatusCreated},
		{name: "control-plane", controlPlane: true, wantStatus: http.StatusBadRequest, wantCode: "person_required"},
	} {
		t.Run(tc.name, func(t *testing.T) {
			ks := auth.NewKeyStore(config.AuthConfig{Enabled: true}, tc.controlPlane)
			h := NewKeyHandlers(ks, "synthetic-admin-fixture")
			body, expiry := sandboxKeyCreateBody(t)
			req := httptest.NewRequest(http.MethodPost, "/-/keys", strings.NewReader(body))
			setAdminAuth(req, "synthetic-admin-fixture")
			w := httptest.NewRecorder()
			h.CreateKey(w, req)

			if w.Code != tc.wantStatus {
				t.Fatalf("status = %d, want %d; body: %s", w.Code, tc.wantStatus, w.Body.String())
			}
			if tc.wantCode != "" {
				if got := errorCode(t, w); got != tc.wantCode {
					t.Fatalf("error code = %q, want %q", got, tc.wantCode)
				}
				if ks.Count() != 0 {
					t.Fatalf("a 400 create stored %d key(s)", ks.Count())
				}
				return
			}
			var created struct {
				Key string `json:"key"`
			}
			if err := json.Unmarshal(w.Body.Bytes(), &created); err != nil {
				t.Fatal(err)
			}
			key := ks.Authenticate(created.Key)
			if key == nil {
				t.Fatal("created sandbox key did not authenticate")
			}
			if key.ExpiresAt == nil || !key.ExpiresAt.Equal(expiry) {
				t.Fatalf("created sandbox key expiry = %v, want %v", key.ExpiresAt, expiry)
			}
		})
	}
}
