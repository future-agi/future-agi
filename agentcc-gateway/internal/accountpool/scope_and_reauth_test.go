package accountpool

import (
	"context"
	"io"
	"net/http"
	"path/filepath"
	"strings"
	"testing"
)

type roundTripFunc func(*http.Request) (*http.Response, error)

func (f roundTripFunc) RoundTrip(r *http.Request) (*http.Response, error) {
	return f(r)
}

func TestUpdateAccountNullOrBlankScopePreservesStoredScope(t *testing.T) {
	vault, err := NewVault("0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef")
	if err != nil {
		t.Fatalf("NewVault: %v", err)
	}
	store, err := NewFileStore(filepath.Join(t.TempDir(), "pools.json"))
	if err != nil {
		t.Fatalf("NewFileStore: %v", err)
	}
	mgr, err := NewManager(vault, store, nil, nil)
	if err != nil {
		t.Fatalf("NewManager: %v", err)
	}
	admin := Caller{WorkspaceID: "ws-scope", UserID: "admin-1", IsAdmin: true}

	created, err := mgr.CreateAccount(admin, CreateAccountRequest{
		Provider:         "openai",
		Label:            "Shared Pool Key",
		AuthType:         AuthTypeOAuth2,
		Scope:            ScopeWorkspacePool,
		Models:           []string{"gpt-4o"},
		OAuthAccessToken: "tok-scope-preserve-1234",
	})
	if err != nil {
		t.Fatalf("CreateAccount: %v", err)
	}
	if created.Scope != ScopeWorkspacePool {
		t.Fatalf("initial scope = %q, want %q", created.Scope, ScopeWorkspacePool)
	}

	// PATCH with scope: nil leaves stored scope unchanged.
	label1 := "Shared Pool Key Renamed"
	updated, err := mgr.UpdateAccount(admin, created.ID, UpdateAccountRequest{
		Label: &label1,
		Scope: nil,
	})
	if err != nil {
		t.Fatalf("UpdateAccount(nil scope): %v", err)
	}
	if updated.Scope != ScopeWorkspacePool {
		t.Fatalf("scope after nil PATCH = %q, want %q", updated.Scope, ScopeWorkspacePool)
	}

	// PATCH with scope: "" leaves stored scope unchanged.
	empty := Scope("")
	updated, err = mgr.UpdateAccount(admin, created.ID, UpdateAccountRequest{
		Scope: &empty,
	})
	if err != nil {
		t.Fatalf("UpdateAccount(empty scope): %v", err)
	}
	if updated.Scope != ScopeWorkspacePool {
		t.Fatalf("scope after empty PATCH = %q, want %q", updated.Scope, ScopeWorkspacePool)
	}
}

func TestRefreshSingleAccountClearsReauthRequired(t *testing.T) {
	vault, err := NewVault("0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef")
	if err != nil {
		t.Fatalf("NewVault: %v", err)
	}
	store, err := NewFileStore(filepath.Join(t.TempDir(), "pools.json"))
	if err != nil {
		t.Fatalf("NewFileStore: %v", err)
	}
	mgr, err := NewManager(vault, store, nil, nil)
	if err != nil {
		t.Fatalf("NewManager: %v", err)
	}
	mgr.refreshClient = &http.Client{
		Transport: roundTripFunc(func(req *http.Request) (*http.Response, error) {
			return &http.Response{
				StatusCode: http.StatusOK,
				Header:     http.Header{"Content-Type": []string{"application/json"}},
				Body:       io.NopCloser(strings.NewReader(`{"data":[{"id":"gpt-4o"}]}`)),
				Request:    req,
			}, nil
		}),
	}
	admin := Caller{WorkspaceID: "ws-reauth", UserID: "admin-1", IsAdmin: true}

	created, err := mgr.CreateAccount(admin, CreateAccountRequest{
		Provider:         "openrouter",
		Label:            "OAuth Account",
		AuthType:         AuthTypeOAuth2,
		Scope:            ScopeWorkspacePool,
		OAuthAccessToken: "tok-valid-access-1234",
	})
	if err != nil {
		t.Fatalf("CreateAccount: %v", err)
	}

	mgr.MarkReauthRequired(created.ID, true)
	acct, ok := mgr.store.Get(created.ID)
	if !ok || !acct.ReauthRequired {
		t.Fatalf("expected ReauthRequired=true after MarkReauthRequired")
	}

	outcome := mgr.refreshSingleAccount(context.Background(), acct)
	if outcome.failed || !outcome.liveSynced {
		t.Fatalf("refreshSingleAccount failed=%v liveSynced=%v err=%q", outcome.failed, outcome.liveSynced, outcome.errMsg)
	}

	refreshed, ok := mgr.store.Get(created.ID)
	if !ok {
		t.Fatalf("account missing after refreshSingleAccount")
	}
	if refreshed.ReauthRequired {
		t.Fatalf("expected ReauthRequired=false after successful refreshSingleAccount")
	}
}
