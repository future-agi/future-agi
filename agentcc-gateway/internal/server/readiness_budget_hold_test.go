package server

// OME-1159: while the start-up spend seed holds the blocking budgets, /readyz
// stays 200 (calls with no blocking budget are still served; every replica of
// one control plane would drop out together) but names the hold and its
// reason, and so does the admin /-/health. Liveness is untouched. An admin
// POST /-/admin/budgets/reseed runs the seed at once, under the admin token.

import (
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/auth"
	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
	"github.com/futureagi/agentcc-gateway/internal/providers"
)

const budgetHoldAdminToken = "synthetic-admin-token-for-tests"

func budgetHoldServer(t *testing.T) *Server {
	t.Helper()
	cfg := config.DefaultConfig()
	cfg.Admin.Token = budgetHoldAdminToken
	registry, err := providers.NewRegistry(cfg)
	if err != nil {
		t.Fatal(err)
	}
	srv := New(cfg, "", registry, pipeline.NewEngine(), auth.NewKeyStore(cfg.Auth), nil, nil, nil, testModelDBPtr(), nil, nil)
	readyEpoch733(srv)
	srv.ready.Store(true)
	return srv
}

func holdServe(srv *Server, method, path, token string) *httptest.ResponseRecorder {
	w := httptest.NewRecorder()
	r := httptest.NewRequest(method, path, nil)
	if token != "" {
		r.Header.Set("Authorization", "Bearer "+token)
	}
	srv.httpServer.Handler.ServeHTTP(w, r)
	return w
}

func TestReadyzNamesTheBudgetSeedHoldAndStaysReady(t *testing.T) {
	srv := budgetHoldServer(t)
	held, reason := true, "summary timeout"
	srv.SetBudgetSeedHold(func() (bool, string) { return held, reason })

	w := holdServe(srv, http.MethodGet, "/readyz", "")
	if w.Code != http.StatusOK {
		t.Fatalf("/readyz while budgets are held = %d, want 200 (calls with no blocking budget still serve)", w.Code)
	}
	var body map[string]any
	if err := json.Unmarshal(w.Body.Bytes(), &body); err != nil {
		t.Fatalf("/readyz body %q: %v", w.Body.String(), err)
	}
	if body["status"] != "ready" || body["budgets"] != "budgets held: spend seed failing: summary timeout" {
		t.Fatalf("/readyz body %v, want status ready and budgets \"budgets held: spend seed failing: summary timeout\"", body)
	}
	for _, path := range []string{"/livez", "/healthz"} {
		if lw := holdServe(srv, http.MethodGet, path, ""); lw.Code != http.StatusOK || strings.Contains(lw.Body.String(), "budgets") {
			t.Errorf("%s while budgets are held = %d %s, want 200 unchanged", path, lw.Code, lw.Body.String())
		}
	}
	hw := holdServe(srv, http.MethodGet, "/-/health", budgetHoldAdminToken)
	var health map[string]any
	if err := json.Unmarshal(hw.Body.Bytes(), &health); err != nil || hw.Code != http.StatusOK {
		t.Fatalf("/-/health = %d %q", hw.Code, hw.Body.String())
	}
	if health["budgets_held"] != true || health["budgets"] != "budgets held: spend seed failing: summary timeout" {
		t.Errorf("/-/health %v, want budgets_held true and the held reason", health)
	}

	reason = ""
	if got := holdServe(srv, http.MethodGet, "/readyz", "").Body.String(); !strings.Contains(got, `"budgets":"budgets held: spend seed pending"`) {
		t.Errorf("/readyz before the first failure %s, want the pending hold named", got)
	}

	held = false
	body = nil
	rw := holdServe(srv, http.MethodGet, "/readyz", "")
	if rw.Code != http.StatusOK || json.Unmarshal(rw.Body.Bytes(), &body) != nil {
		t.Fatalf("/readyz once the seed succeeded = %d %q", rw.Code, rw.Body.String())
	}
	if _, hasBudgets := body["budgets"]; body["status"] != "ready" || hasBudgets {
		t.Errorf("/readyz once the seed succeeded %v, want status ready without budgets", body)
	}
	hw = holdServe(srv, http.MethodGet, "/-/health", budgetHoldAdminToken)
	health = nil
	json.Unmarshal(hw.Body.Bytes(), &health)
	if health["budgets_held"] != false {
		t.Errorf("/-/health once seeded %v, want budgets_held false", health)
	}
}

func TestAdminReseedRunsTheSpendSeedUnderTheAdminToken(t *testing.T) {
	srv := budgetHoldServer(t)
	if w := holdServe(srv, http.MethodPost, "/-/admin/budgets/reseed", budgetHoldAdminToken); w.Code != http.StatusNotFound {
		t.Fatalf("re-seed on a gateway that does not seed = %d %s, want 404", w.Code, w.Body.String())
	}
	calls := 0
	held := true
	srv.SetSpendReseed(func() bool { calls++; return held })

	for _, token := range []string{"", "wrong-token"} {
		if w := holdServe(srv, http.MethodPost, "/-/admin/budgets/reseed", token); w.Code != http.StatusUnauthorized {
			t.Errorf("re-seed with token %q = %d, want 401", token, w.Code)
		}
	}
	if calls != 0 {
		t.Fatalf("an unauthenticated re-seed ran the seed (%d calls)", calls)
	}
	w := holdServe(srv, http.MethodPost, "/-/admin/budgets/reseed", budgetHoldAdminToken)
	if w.Code != http.StatusAccepted || calls != 1 || !strings.Contains(w.Body.String(), `"reseed_started"`) {
		t.Fatalf("re-seed while held = %d %s after %d calls, want 202 reseed_started", w.Code, w.Body.String(), calls)
	}
	held = false
	w = holdServe(srv, http.MethodPost, "/-/admin/budgets/reseed", budgetHoldAdminToken)
	if w.Code != http.StatusOK || !strings.Contains(w.Body.String(), `"not_held"`) {
		t.Fatalf("re-seed with nothing held = %d %s, want 200 not_held", w.Code, w.Body.String())
	}
}
