package accountpool

import (
	"encoding/base64"
	"sync"
	"testing"
)

// Codex calls name the ChatGPT account. A restored account has it from the saved sign-in,
// or from the token of one that was saved without it.
func TestRestoredCodexAccountKeepsItsChatGPTAccount(t *testing.T) {
	claims := base64.RawURLEncoding.EncodeToString([]byte(`{"https://api.openai.com/auth":{"chatgpt_account_id":"ws-token","chatgpt_plan_type":"team"}}`))
	for want, creds := range map[string]CredentialMaterial{
		"ws-saved": {AccessToken: "at-fixture", ChatGPTAccountID: "ws-saved"},
		"ws-token": {AccessToken: "e30." + claims + ".sig"},
	} {
		m, store := newRestoreManager(t)
		if err := m.RehydrateAccount("org-1", "u-1", RehydrateAccountPayload{
			ID: "acct_1", Provider: "openai", AuthType: AuthTypeOAuth2, Scope: ScopeWorkspacePool, OAuthProvider: "openai-codex", Credentials: creds,
		}); err != nil {
			t.Fatal(err)
		}
		if acct, ok := store.Get("acct_1"); !ok || acct.ChatGPTAccountID != want {
			t.Errorf("ChatGPT account of the restored account = %+v, want %s", acct, want)
		}
	}
}

// Two admins open the page at once: the second restore must not put the saved sign-in
// over one that the gateway has renewed since the first.
func TestRestoreLeavesAnAccountTheStoreHolds(t *testing.T) {
	m, store := newRestoreManager(t)
	admin := Caller{WorkspaceID: "org-1", UserID: "u-admin", IsAdmin: true}
	saved := RehydrateAccountPayload{
		ID: "acct_1", Provider: "xai", Label: "saved", AuthType: AuthTypeOAuth2, Scope: ScopeWorkspacePool,
		Credentials: CredentialMaterial{AccessToken: "at-fixture"},
	}
	var wg sync.WaitGroup
	for range 8 {
		wg.Add(1)
		go func() {
			defer wg.Done()
			if view, err := m.RestoreAccount(admin, "u-1", saved); err != nil || view.ID != "acct_1" {
				t.Errorf("RestoreAccount = %+v, %v", view, err)
			}
		}()
	}
	wg.Wait()
	if _, err := store.Update("acct_1", func(a *Account) error { a.Label = "renewed"; return nil }); err != nil {
		t.Fatal(err)
	}
	if view, err := m.RestoreAccount(admin, "u-1", saved); err != nil || view.Label != "renewed" {
		t.Errorf("restore of an account the store holds = %+v, %v; want it as it is", view, err)
	}
	if all := store.List("org-1"); len(all) != 1 {
		t.Errorf("%d accounts, want 1", len(all))
	}
}

func newRestoreManager(t *testing.T) (*Manager, *FileStore) {
	t.Helper()
	vault, err := NewVault("0123456789abcdefghijklmnopqrstuvwxyzABCDEF")
	if err != nil {
		t.Fatal(err)
	}
	store, err := NewFileStore("")
	if err != nil {
		t.Fatal(err)
	}
	m, err := NewManager(vault, store, NewOAuthManager(nil), NewQuotaTracker())
	if err != nil {
		t.Fatal(err)
	}
	return m, store
}
