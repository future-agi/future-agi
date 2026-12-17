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
	keyscope "github.com/futureagi/agentcc-gateway/internal/keyscope"
)

// pythonISOFormat is the layout of Python's datetime.isoformat() for an aware
// UTC time with microseconds, which is how Simulate writes expires_at.
const pythonISOFormat = "2006-01-02T15:04:05.000000-07:00"

// sandboxKeyCreateBody is the create request Simulate sends for one sandbox
// run (futureagi/simulate/services/sandbox_ephemeral_key.py): a models-scoped
// key with an expiry and its spend cap (a grant budget) in metadata. A key
// minted for a run's org (bound) also names that org_id and a user_id and is
// billed platform_funded; one minted with no org names none of them.
// It returns the body and the expiry it carries.
func sandboxKeyCreateBody(t *testing.T, bound bool) (string, time.Time) {
	t.Helper()
	expiry := time.Now().Add(time.Hour).UTC().Truncate(time.Microsecond)
	expiresAt := expiry.Format(pythonISOFormat)
	metadata := map[string]string{
		"scope":            "simulate_sandbox",
		"run_id":           "attempt-synthetic-1",
		"ephemeral":        "true",
		"expires_at":       expiresAt,
		"ttl_seconds":      "3600",
		"max_spend_usd":    "25.00",
		"budget_limit_usd": "25.00",
		"budget_period":    "grant",
	}
	if bound {
		metadata["org_id"] = "org-synthetic-1"
		metadata["user_id"] = "user-synthetic-1"
		metadata["billing"] = "platform_funded"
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
// name a person: a sandbox key bound to its run's org and user is created, and
// one minted with no org is answered 400 person_required (Simulate then
// launches with its shared harness key, the default
// AGENTCC_REQUIRE_EPHEMERAL_SANDBOX_KEY=false). A standalone gateway creates
// either, with the expiry it was sent.
func TestAdminCreateSandboxKeyByDeploymentMode(t *testing.T) {
	for _, tc := range []struct {
		name         string
		controlPlane bool
		bound        bool
		wantStatus   int
		wantCode     string
	}{
		{name: "standalone", controlPlane: false, wantStatus: http.StatusCreated},
		{name: "standalone bound", controlPlane: false, bound: true, wantStatus: http.StatusCreated},
		{name: "control-plane bound", controlPlane: true, bound: true, wantStatus: http.StatusCreated},
		{name: "control-plane unbound", controlPlane: true, wantStatus: http.StatusBadRequest, wantCode: "person_required"},
	} {
		t.Run(tc.name, func(t *testing.T) {
			ks := auth.NewKeyStore(config.AuthConfig{Enabled: true}, tc.controlPlane)
			h := NewKeyHandlers(ks, "synthetic-admin-fixture")
			body, expiry := sandboxKeyCreateBody(t, tc.bound)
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

// The sandbox key's metadata parses as a valid grant budget of its spend cap,
// and GET /-/keys/{id} reports that budget.
func TestSandboxKeyCarriesItsSpendCapAsAGrantBudget(t *testing.T) {
	body, _ := sandboxKeyCreateBody(t, true)
	var sent struct {
		Metadata map[string]string `json:"metadata"`
	}
	if err := json.Unmarshal([]byte(body), &sent); err != nil {
		t.Fatal(err)
	}
	b, ok := keyscope.ParseBudget(sent.Metadata)
	if !ok || !b.Valid() || b.Period != keyscope.PeriodGrant || b.LimitMicros != 25_000_000 {
		t.Fatalf("ParseBudget = %+v ok=%v, want a valid 25.00 grant", b, ok)
	}

	h := newTestHandlers("admin-secret")
	h.SetKeyScopeSpend(keyscope.NewSpend(nil))
	id := createKeyFor(t, h, body)
	budget, ok := getKeyBudget(t, h, id)
	if !ok {
		t.Fatal("sandbox key has no budget in GET /-/keys/{id}")
	}
	if budget["state"] != "ok" || budget["period"] != "grant" || budget["limit_usd"] != 25.0 || budget["spent_usd"] != 0.0 {
		t.Fatalf("budget = %v, want ok grant 25 spent 0", budget)
	}
}
