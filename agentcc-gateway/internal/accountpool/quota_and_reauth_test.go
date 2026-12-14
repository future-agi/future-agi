package accountpool

import (
	"context"
	"path/filepath"
	"testing"
	"time"
)

func newTestVault(t *testing.T) *Vault {
	t.Helper()
	v, err := NewVault("0123456789abcdef0123456789abcdef")
	if err != nil {
		t.Fatalf("NewVaultFromRawKey: %v", err)
	}
	return v
}

func TestQuotaCapsSurviveRestartAndShareAcrossReplicas(t *testing.T) {
	storePath := filepath.Join(t.TempDir(), "pools.json")
	vault := newTestVault(t)

	store1, err := NewFileStore(storePath)
	if err != nil {
		t.Fatalf("NewFileStore: %v", err)
	}
	mgr1, err := NewManager(vault, store1, nil, nil)
	if err != nil {
		t.Fatalf("NewManager 1: %v", err)
	}

	caller := Caller{WorkspaceID: "ws-1", UserID: "admin-1", IsAdmin: true}
	exp := time.Now().Add(2 * time.Hour)
	ct, err := vault.Encrypt("ws-1", "acct-cap", CredentialMaterial{AccessToken: "tok-1", ExpiresAt: &exp})
	if err != nil {
		t.Fatalf("Encrypt: %v", err)
	}
	acct := &Account{
		ID:            "acct-cap",
		WorkspaceID:   "ws-1",
		OwnerUserID:   "admin-1",
		Provider:      "google",
		Label:         "Team Gemini",
		AuthType:      AuthTypeOAuth2,
		Scope:         ScopeWorkspacePool,
		Models:        []string{"gemini-2.5-flash"},
		DailyTokenCap: 1000,
		MonthlyUSDCap: 5.0,
		Ciphertext:    ct,
	}
	if err := store1.Put(acct); err != nil {
		t.Fatalf("store1.Put: %v", err)
	}

	// Replica 1 records 600 tokens ($2.00) -> still below cap.
	mgr1.Quota().RecordUsage("acct-cap", 600, 2.0)
	if mgr1.Quota().IsCapped(acct) {
		t.Fatalf("expected account not capped at 600/1000 tokens")
	}

	// Simulate restart: brand-new FileStore & Manager reading the same file.
	store2, err := NewFileStore(storePath)
	if err != nil {
		t.Fatalf("NewFileStore 2: %v", err)
	}
	mgr2, err := NewManager(vault, store2, nil, nil)
	if err != nil {
		t.Fatalf("NewManager 2: %v", err)
	}
	snap := mgr2.Quota().Snapshot(acct)
	if snap.DailyTokensUsed != 600 {
		t.Fatalf("after restart DailyTokensUsed = %d, want 600", snap.DailyTokensUsed)
	}
	if snap.MonthlyUSDUsed != 2.0 {
		t.Fatalf("after restart MonthlyUSDUsed = %v, want 2.0", snap.MonthlyUSDUsed)
	}

	// Replica 2 records another 500 tokens -> exceeds 1000 daily token cap!
	mgr2.Quota().RecordUsage("acct-cap", 500, 0.5)
	if !mgr2.Quota().IsCapped(acct) {
		t.Fatalf("expected account capped at 1100/1000 tokens")
	}
	_, err = mgr2.Select(context.Background(), caller, SelectRequest{Provider: "google", Model: "gemini-2.5-flash"})
	if err != ErrNoEligibleAccount {
		t.Fatalf("Select on capped account err = %v, want ErrNoEligibleAccount", err)
	}
}

func TestReauthRequiredSkipsInSelectAndClearsOnRecovery(t *testing.T) {
	vault := newTestVault(t)
	store, _ := NewFileStore("")
	mgr, err := NewManager(vault, store, nil, nil)
	if err != nil {
		t.Fatalf("NewManager: %v", err)
	}
	caller := Caller{WorkspaceID: "ws-reauth", UserID: "u-1", IsAdmin: true}
	exp := time.Now().Add(2 * time.Hour)

	for _, id := range []string{"acct-bad", "acct-good"} {
		ct, err := vault.Encrypt("ws-reauth", id, CredentialMaterial{AccessToken: "tok-" + id, ExpiresAt: &exp})
		if err != nil {
			t.Fatalf("Encrypt: %v", err)
		}
		if err := store.Put(&Account{
			ID:          id,
			WorkspaceID: "ws-reauth",
			OwnerUserID: "u-1",
			Provider:    "openai",
			Label:       id,
			AuthType:    AuthTypeOAuth2,
			Scope:       ScopeWorkspacePool,
			Models:      []string{"gpt-4o-mini"},
			Priority:    1,
			Ciphertext:  ct,
		}); err != nil {
			t.Fatalf("Put: %v", err)
		}
	}

	// Mark acct-bad as reauth_required (simulating upstream 401).
	mgr.MarkReauthRequired("acct-bad", true)
	view, err := mgr.GetAccount(caller, "acct-bad")
	if err != nil {
		t.Fatalf("Get: %v", err)
	}
	if view.Status != StatusReauthRequired || !view.ReauthRequired {
		t.Fatalf("status = %q, reauth_required = %v; want reauth_required/true", view.Status, view.ReauthRequired)
	}

	// Select must skip acct-bad and choose acct-good.
	sel, err := mgr.Select(context.Background(), caller, SelectRequest{Provider: "openai", Model: "gpt-4o-mini"})
	if err != nil {
		t.Fatalf("Select: %v", err)
	}
	if sel.Account.ID != "acct-good" {
		t.Fatalf("Select picked %q, want acct-good", sel.Account.ID)
	}

	// Clearing reauth_required (on reconnect/refresh) makes acct-bad active again.
	mgr.MarkReauthRequired("acct-bad", false)
	view, err = mgr.GetAccount(caller, "acct-bad")
	if err != nil {
		t.Fatalf("Get after clear: %v", err)
	}
	if view.Status != StatusActive || view.ReauthRequired {
		t.Fatalf("status after clear = %q, reauth_required = %v; want active/false", view.Status, view.ReauthRequired)
	}
}

func TestNormalizeScopeAcceptsWorkspaceAlias(t *testing.T) {
	sc, err := NormalizeScope("workspace")
	if err != nil || sc != ScopeWorkspacePool {
		t.Fatalf("NormalizeScope(workspace) = (%q, %v), want (%q, nil)", sc, err, ScopeWorkspacePool)
	}
}
