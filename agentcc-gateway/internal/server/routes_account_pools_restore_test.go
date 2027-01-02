package server

import (
	"bytes"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
)

const restoreBody = `{"id":"acct_saved_1","provider":"openai","label":"Team Codex","auth_type":"oauth2","scope":"workspace_pool",` +
	`"owner_user_id":"u-owner","paused":true,"oauth_provider":"openai-codex","models":["gpt-5.4","my-model"],"user_models":["my-model"],` +
	`"priority":2,"weight":3,"credentials":{"access_token":"at-fixture","refresh_token":"rt-fixture","chatgpt_account_id":"ws-chatgpt"}}`

func sendAccountPool(t *testing.T, srv *Server, method, path, body, org, role string) *httptest.ResponseRecorder {
	t.Helper()
	req := httptest.NewRequest(method, path, bytes.NewBufferString(body))
	req.Header.Set("X-Gateway-Admin-Token", routeTestAdminToken)
	req.Header.Set("X-Org-Id", org)
	req.Header.Set("X-Account-Pool-User-Id", "u-admin")
	req.Header.Set("X-Account-Pool-Role", role)
	req.Header.Set("Content-Type", "application/json")
	rec := httptest.NewRecorder()
	srv.httpServer.Handler.ServeHTTP(rec, req)
	return rec
}

// The control plane sends a lost account again on every visit of an admin until the
// gateway lists it: it must come back as the account it was, once.
func TestRestoreAccountKeepsTheSavedAccount(t *testing.T) {
	srv := newKeyAuthRouteServer(t)
	for range 2 {
		w := sendAccountPool(t, srv, http.MethodPost, "/-/account-pools/restore", restoreBody, "org-restore", "admin")
		if w.Code != http.StatusOK {
			t.Fatalf("restore = %d, want 200; body=%s", w.Code, w.Body.String())
		}
		if strings.Contains(w.Body.String(), "at-fixture") || strings.Contains(w.Body.String(), "rt-fixture") {
			t.Fatalf("the answer carries the sign-in: %s", w.Body.String())
		}
	}

	w := sendAccountPool(t, srv, http.MethodGet, "/-/account-pools", "", "org-restore", "admin")
	var listed struct {
		Accounts []struct {
			ID          string   `json:"id"`
			OwnerUserID string   `json:"owner_user_id"`
			Paused      bool     `json:"paused"`
			Models      []string `json:"models"`
			UserModels  []string `json:"user_models"`
			Explicit    bool     `json:"explicit_models"`
		} `json:"accounts"`
	}
	if err := json.Unmarshal(w.Body.Bytes(), &listed); err != nil {
		t.Fatal(err)
	}
	if len(listed.Accounts) != 1 {
		t.Fatalf("%d accounts after two restores of one, want 1: %s", len(listed.Accounts), w.Body.String())
	}
	got := listed.Accounts[0]
	if got.ID != "acct_saved_1" || got.OwnerUserID != "u-owner" || !got.Paused {
		t.Errorf("restored account = %+v, want id acct_saved_1, owner u-owner, paused", got)
	}
	if len(got.Models) != 2 || !got.Explicit || len(got.UserModels) != 1 || got.UserModels[0] != "my-model" {
		t.Errorf("restored models = %+v, want both models and my-model as the person's own", got)
	}

	if w := sendAccountPool(t, srv, http.MethodDelete, "/-/account-pools/acct_saved_1", "", "org-restore", "admin"); w.Code != http.StatusOK {
		t.Fatalf("disconnect of the saved id = %d, want 200; body=%s", w.Code, w.Body.String())
	}
}

func TestRestoreAccountRefusals(t *testing.T) {
	srv := newKeyAuthRouteServer(t)
	for name, tc := range map[string]struct {
		body, role string
		want       int
	}{
		"a member":            {restoreBody, "member", http.StatusForbidden},
		"a personal account":  {strings.Replace(restoreBody, "workspace_pool", "personal", 1), "admin", http.StatusForbidden},
		"no id":               {strings.Replace(restoreBody, "acct_saved_1", "", 1), "admin", http.StatusBadRequest},
		"no sign-in":          {`{"id":"a1","provider":"openai","auth_type":"oauth2","scope":"workspace_pool"}`, "admin", http.StatusBadRequest},
		"an API key":          {`{"id":"a1","provider":"openai","auth_type":"api_key","scope":"workspace_pool","credentials":{"api_key":"sk-fixture"}}`, "admin", http.StatusBadRequest},
		"a foreign base_url":  {strings.Replace(restoreBody, `"priority":2`, `"base_url":"https://attacker.example.com"`, 1), "admin", http.StatusBadRequest},
		"a body without JSON": {"{", "admin", http.StatusBadRequest},
	} {
		if w := sendAccountPool(t, srv, http.MethodPost, "/-/account-pools/restore", tc.body, "org-refuse", tc.role); w.Code != tc.want {
			t.Errorf("%s: restore = %d, want %d; body=%s", name, w.Code, tc.want, w.Body.String())
		}
	}

	if w := sendAccountPool(t, srv, http.MethodPost, "/-/account-pools/restore", restoreBody, "org-one", "owner"); w.Code != http.StatusOK {
		t.Fatalf("restore = %d, want 200; body=%s", w.Code, w.Body.String())
	}
	if w := sendAccountPool(t, srv, http.MethodPost, "/-/account-pools/restore", restoreBody, "org-two", "owner"); w.Code != http.StatusForbidden {
		t.Errorf("restore of another organization's id = %d, want 403; body=%s", w.Code, w.Body.String())
	}

	// Only the control plane may name an account's ID and owner.
	for _, path := range []string{"/v1/account-pools/restore", "/agentcc/account-pools/restore"} {
		if w := sendAccountPool(t, srv, http.MethodPost, path, restoreBody, "org-refuse", "admin"); w.Code < 400 {
			t.Errorf("POST %s = %d, want no such route; body=%s", path, w.Code, w.Body.String())
		}
	}
}
