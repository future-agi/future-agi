package accountpool

import (
	"context"
	"encoding/json"
	"errors"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync/atomic"
	"testing"
	"time"
)

// newReauthClearFixture builds a Manager over an in-memory store whose OAuth
// token endpoint is tokenSrv, and stores one OAuth account per id, each
// flagged reauth_required with a refresh token for that endpoint.
func newReauthClearFixture(t *testing.T, tokenSrv *httptest.Server, ids ...string) (*Manager, Caller) {
	t.Helper()
	vault, err := NewVault("0123456789abcdef0123456789abcdef")
	if err != nil {
		t.Fatalf("NewVault: %v", err)
	}
	store, err := NewFileStore("")
	if err != nil {
		t.Fatalf("NewFileStore: %v", err)
	}
	mgr, err := NewManager(vault, store, NewOAuthManager(tokenSrv.Client()), nil)
	if err != nil {
		t.Fatalf("NewManager: %v", err)
	}
	caller := Caller{WorkspaceID: "ws-reauth-clear", UserID: "u-1", IsAdmin: true}
	exp := time.Now().Add(-time.Minute)
	for _, id := range ids {
		ct, err := vault.Encrypt(caller.WorkspaceID, id, CredentialMaterial{
			AccessToken:  "old-access-" + id,
			RefreshToken: "refresh-" + id,
			ExpiresAt:    &exp,
			ClientID:     "client-1",
			TokenURL:     tokenSrv.URL + "/token",
		})
		if err != nil {
			t.Fatalf("Encrypt: %v", err)
		}
		if err := store.Put(&Account{
			ID:          id,
			WorkspaceID: caller.WorkspaceID,
			OwnerUserID: caller.UserID,
			Provider:    "openai",
			Label:       id,
			AuthType:    AuthTypeOAuth2,
			Scope:       ScopeWorkspacePool,
			Models:      []string{"gpt-4o-mini"},
			Priority:    1,
			Weight:      1,
			Ciphertext:  ct,
		}); err != nil {
			t.Fatalf("Put: %v", err)
		}
		mgr.MarkReauthRequired(id, true)
		view, err := mgr.GetAccount(caller, id)
		if err != nil {
			t.Fatalf("GetAccount(%s): %v", id, err)
		}
		if !view.ReauthRequired {
			t.Fatalf("%s: reauth_required = false after MarkReauthRequired(true)", id)
		}
	}
	return mgr, caller
}

// A successful OAuth refresh stores fresh tokens and clears reauth_required
// in the same write, so Select picks the account again.
func TestRefreshAccountOAuthClearsReauthRequired(t *testing.T) {
	allowInsecureLoopbackForTest.Store(true)
	defer allowInsecureLoopbackForTest.Store(false)

	var refreshes atomic.Int32
	tokenSrv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if err := r.ParseForm(); err != nil || r.Form.Get("grant_type") != "refresh_token" {
			http.Error(w, "bad request", http.StatusBadRequest)
			return
		}
		refreshes.Add(1)
		w.Header().Set("Content-Type", "application/json")
		_ = json.NewEncoder(w).Encode(map[string]any{
			"access_token":  "new-access-token",
			"refresh_token": "new-refresh-token",
			"token_type":    "Bearer",
			"expires_in":    3600,
		})
	}))
	defer tokenSrv.Close()

	mgr, caller := newReauthClearFixture(t, tokenSrv, "acct-flagged")

	if _, err := mgr.Select(context.Background(), caller, SelectRequest{Provider: "openai", Model: "gpt-4o-mini"}); err != ErrNoEligibleAccount {
		t.Fatalf("Select before refresh err = %v, want ErrNoEligibleAccount", err)
	}

	view, err := mgr.RefreshAccountOAuth(context.Background(), caller, "acct-flagged")
	if err != nil {
		t.Fatalf("RefreshAccountOAuth: %v", err)
	}
	if got := refreshes.Load(); got != 1 {
		t.Fatalf("token endpoint refreshes = %d, want 1", got)
	}
	if view.ReauthRequired || view.Status == StatusReauthRequired {
		t.Fatalf("after refresh: status = %q, reauth_required = %v; want cleared", view.Status, view.ReauthRequired)
	}
	stored, err := mgr.GetAccount(caller, "acct-flagged")
	if err != nil {
		t.Fatalf("GetAccount: %v", err)
	}
	if stored.ReauthRequired {
		t.Fatalf("stored account still reauth_required after a successful refresh")
	}

	sel, err := mgr.Select(context.Background(), caller, SelectRequest{Provider: "openai", Model: "gpt-4o-mini"})
	if err != nil {
		t.Fatalf("Select after refresh: %v", err)
	}
	if sel.Account.ID != "acct-flagged" {
		t.Fatalf("Select picked %q, want acct-flagged", sel.Account.ID)
	}
	if got := sel.Credentials.ActiveSecret(); got != "new-access-token" {
		t.Fatalf("selected credential = %q, want the refreshed access token", got)
	}
}

// A refresh the token endpoint rejects stores no tokens and keeps the flag.
func TestFailedRefreshKeepsReauthRequired(t *testing.T) {
	allowInsecureLoopbackForTest.Store(true)
	defer allowInsecureLoopbackForTest.Store(false)

	tokenSrv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
		w.Header().Set("Content-Type", "application/json")
		w.WriteHeader(http.StatusBadRequest)
		_, _ = w.Write([]byte(`{"error":"invalid_grant"}`))
	}))
	defer tokenSrv.Close()

	mgr, caller := newReauthClearFixture(t, tokenSrv, "acct-revoked")

	if _, err := mgr.RefreshAccountOAuth(context.Background(), caller, "acct-revoked"); err == nil {
		t.Fatalf("RefreshAccountOAuth succeeded against a rejecting token endpoint")
	}
	view, err := mgr.GetAccount(caller, "acct-revoked")
	if err != nil {
		t.Fatalf("GetAccount: %v", err)
	}
	if !view.ReauthRequired {
		t.Fatalf("reauth_required cleared by a failed refresh")
	}
}

// An account whose refresh token is dead does not end the request: the next
// account serves it. When there is none, the answer is that of any request
// without an eligible account, so that the workspace's fallback policy applies.
func TestSelectMovesOnFromADeadRefreshToken(t *testing.T) {
	allowInsecureLoopbackForTest.Store(true)
	defer allowInsecureLoopbackForTest.Store(false)

	tokenSrv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		_ = r.ParseForm()
		w.Header().Set("Content-Type", "application/json")
		if r.Form.Get("refresh_token") != "refresh-c-live" {
			w.WriteHeader(http.StatusBadRequest)
			_, _ = w.Write([]byte(`{"error":"invalid_grant"}`))
			return
		}
		_, _ = w.Write([]byte(`{"access_token":"new-live","refresh_token":"new-refresh","token_type":"Bearer","expires_in":3600}`))
	}))
	defer tokenSrv.Close()
	req := SelectRequest{Model: "gpt-4o-mini", Strategy: StrategyPriorityFallback, EstimatedTokens: 10}

	mgr, caller := newReauthClearFixture(t, tokenSrv, "a-dead", "b-dead", "c-live")
	for _, id := range []string{"a-dead", "b-dead", "c-live"} {
		mgr.MarkReauthRequired(id, false)
	}
	sel, err := mgr.Select(context.Background(), caller, req)
	if err != nil {
		t.Fatalf("Select: %v, want the account that still works", err)
	}
	if sel.Account.ID != "c-live" || sel.Credentials.ActiveSecret() != "new-live" {
		t.Errorf("selected %s with %q", sel.Account.ID, sel.Credentials.ActiveSecret())
	}
	if req.ExcludeIDs != nil {
		t.Errorf("the caller's request was changed: %v", req.ExcludeIDs)
	}

	mgr, caller = newReauthClearFixture(t, tokenSrv, "a-dead")
	mgr.MarkReauthRequired("a-dead", false)
	_, err = mgr.Select(context.Background(), caller, req)
	if !errors.Is(err, ErrNoEligibleAccount) || !strings.Contains(err.Error(), "invalid_grant") {
		t.Errorf("err = %v, want ErrNoEligibleAccount with the reason", err)
	}
	hold := mgr.Hold(caller, "gpt-4o-mini", func(string) bool { return true })
	if hold.Reason != HoldReauth {
		t.Errorf("hold = %+v, want a sign-in", hold)
	}
}
