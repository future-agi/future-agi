package accountpool

import (
	"context"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"testing"
)

func TestUpdateAccountNullOrBlankScopePreservesStoredScope(t *testing.T) {
	vault, err := NewVault("0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef")
	if err != nil {
		t.Fatalf("NewVault: %v", err)
	}
	mgr := NewManager(NewMemoryStore(), vault, NewQuotaTracker(), nil)
	admin := Caller{WorkspaceID: "ws-scope", UserID: "admin-1", IsAdmin: true}

	created, err := mgr.CreateAccount(admin, CreateAccountRequest{
		Provider: "openai",
		Label:    "Shared Pool Key",
		AuthType: AuthTypeAPIKey,
		Scope:    ScopeWorkspacePool,
		Models:   []string{"gpt-4o"},
		Credentials: CredentialMaterial{
			APIKey: "sk-test-scope-preserve-1234",
		},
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
	empty := ""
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
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "application/json")
		_ = json.NewEncoder(w).Encode(map[string]any{
			"data": []map[string]any{
				{"id": "gpt-4o"},
			},
		})
	}))
	defer srv.Close()

	mgr := NewManager(NewMemoryStore(), vault, NewQuotaTracker(), nil)
	mgr.allowLoopbackModelsProbe = true
	admin := Caller{WorkspaceID: "ws-reauth", UserID: "admin-1", IsAdmin: true}

	created, err := mgr.CreateAccount(admin, CreateAccountRequest{
		Provider: "openai",
		Label:    "OAuth Account",
		AuthType: AuthTypeOAuthCodex,
		Scope:    ScopeWorkspacePool,
		BaseURL:  srv.URL,
		Credentials: CredentialMaterial{
			AccessToken: "tok-valid-access-1234",
		},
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
