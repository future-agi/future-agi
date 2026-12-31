package server

import (
	"encoding/json"
	"io"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
	"time"
)

// Using up a reset is the control plane's alone: it knows whether a person asks.
func TestLimitResetRoutes(t *testing.T) {
	srv := newKeyAuthRouteServer(t)
	if w := sendAccountPool(t, srv, http.MethodPost, "/-/account-pools/restore", strings.Replace(restoreBody, `"paused":true,`, "", 1), "org-reset", "admin"); w.Code != http.StatusOK {
		t.Fatalf("restore = %d; body=%s", w.Code, w.Body.String())
	}
	for _, prefix := range []string{"/-/account-pools", "/v1/account-pools", "/agentcc/account-pools"} {
		w := sendAccountPool(t, srv, http.MethodGet, prefix+"/acct_saved_1/limit-reset", "", "org-reset", "member")
		if prefix == "/-/account-pools" && (w.Code != http.StatusOK || !strings.Contains(w.Body.String(), `"state":"unknown"`)) {
			t.Errorf("GET %s = %d %s", prefix, w.Code, w.Body.String())
		}
	}
	const body = `{"redeem_request_id":"not-a-uuid"}`
	if w := sendAccountPool(t, srv, http.MethodPost, "/-/account-pools/acct_saved_1/limit-reset/consume", body, "org-reset", "admin"); w.Code != http.StatusBadRequest {
		t.Errorf("consume with a bad request ID = %d, want 400", w.Code)
	}
	const good = `{"redeem_request_id":"11111111-2222-4333-8444-555555555555"}`
	if w := sendAccountPool(t, srv, http.MethodPost, "/-/account-pools/acct_saved_1/limit-reset/consume", good, "org-reset", "member"); w.Code != http.StatusForbidden {
		t.Errorf("consume by a member on a shared account = %d, want 403", w.Code)
	}
	req := httptest.NewRequest(http.MethodPost, "/-/account-pools/acct_saved_1/limit-reset/consume", strings.NewReader(good))
	req.Header.Set("X-Org-Id", "org-reset")
	req.Header.Set("X-Account-Pool-Role", "admin")
	rec := httptest.NewRecorder()
	srv.httpServer.Handler.ServeHTTP(rec, req)
	if rec.Code != http.StatusUnauthorized && rec.Code != http.StatusForbidden && rec.Code != http.StatusNotFound {
		t.Errorf("consume without the admin token = %d", rec.Code)
	}
	for _, route := range srv.router.routes {
		if strings.Contains(route.Pattern, "limit-reset/consume") && !strings.HasPrefix(route.Pattern, "/-/") {
			t.Errorf("%s is registered outside /-/", route.Pattern)
		}
	}
}

func TestAccountRefreshInterval(t *testing.T) {
	for raw, want := range map[string]time.Duration{
		"": 45 * time.Minute, " 30m ": 30 * time.Minute, "0": 0, "0s": 0,
		"10s": 5 * time.Minute, "-1m": 45 * time.Minute, "often": 45 * time.Minute, "45": 45 * time.Minute,
	} {
		if got := accountRefreshInterval(raw); got != want {
			t.Errorf("%q gives %s, want %s", raw, got, want)
		}
	}
}

// The control plane may not have saved a new account yet, may be restarting, or may be
// too old to take models.
func TestAccountMirrorTriesAgain(t *testing.T) {
	was := accountMirrorRetries
	accountMirrorRetries = []time.Duration{time.Millisecond, time.Millisecond, time.Millisecond}
	t.Cleanup(func() { accountMirrorRetries = was })
	type reply struct {
		status int
		body   string
	}
	saved := reply{200, `{"mirrored":true}`}
	for name, tc := range map[string]struct {
		replies []reply
		saved   bool
		calls   int
	}{
		"saved":               {[]reply{saved}, true, 1},
		"not there yet":       {[]reply{{200, `{"mirrored":false}`}, {503, ``}, saved}, true, 3},
		"never there":         {[]reply{{200, `{"mirrored":false}`}}, false, 4},
		"older control plane": {[]reply{{400, `{"code":"missing_fields"}`}}, false, 1},
		"refused":             {[]reply{{401, `{}`}}, false, 1},
	} {
		t.Run(name, func(t *testing.T) {
			calls := 0
			var sent map[string]any
			cp := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				if r.URL.Path != "/agentcc/account-pools/internal/mirror/" || r.Header.Get("X-Agentcc-Admin-Token") != "cp-token" {
					t.Errorf("%s with token %q", r.URL.Path, r.Header.Get("X-Agentcc-Admin-Token"))
				}
				raw, _ := io.ReadAll(r.Body)
				_ = json.Unmarshal(raw, &sent)
				answer := tc.replies[min(calls, len(tc.replies)-1)]
				calls++
				w.WriteHeader(answer.status)
				_, _ = io.WriteString(w, answer.body)
			}))
			defer cp.Close()
			var tries []int
			got := mirrorAccountWithRetries(cp.URL, "cp-token", "org-1", "pool_1", func(try int) map[string]any {
				tries = append(tries, try)
				return map[string]any{"models": map[string]any{"discovered_models": []string{"m-1"}, "models_verified": true}}
			})
			if got != tc.saved || calls != tc.calls || len(tries) != tc.calls || tries[len(tries)-1] != tc.calls-1 {
				t.Errorf("saved %v after %d calls, want %v after %d", got, calls, tc.saved, tc.calls)
			}
			models, _ := sent["models"].(map[string]any)
			if sent["workspace_id"] != "org-1" || sent["account_id"] != "pool_1" || models["models_verified"] != true {
				t.Errorf("sent %v", sent)
			}
		})
	}
	if mirrorAccountWithRetries("http://127.0.0.1:1", "x", "org-1", "gone", func(int) map[string]any { return nil }) {
		t.Error("an account that is gone counts as saved")
	}
}
