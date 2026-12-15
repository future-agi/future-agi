package accountpool

import (
	"context"
	"errors"
	"path/filepath"
	"strings"
	"testing"
	"time"
)

func TestAnthropicOAuthDisallowedAcrossCatalogFlowAndStorage(t *testing.T) {
	// 1. Official provider catalog and built-in OAuth providers must never advertise Anthropic OAuth.
	for _, entry := range OfficialProviderCatalog() {
		if strings.EqualFold(entry.ID, "anthropic-oauth") || strings.EqualFold(entry.ID, "anthropic") || strings.EqualFold(entry.OAuthProvider, "anthropic-oauth") {
			t.Fatalf("OfficialProviderCatalog must not include Anthropic OAuth: %+v", entry)
		}
	}
	for id, entry := range BuiltinOAuthProviders() {
		if strings.EqualFold(id, "anthropic-oauth") || strings.EqualFold(entry.ID, "anthropic-oauth") || strings.EqualFold(entry.TargetProvider, "anthropic") {
			t.Fatalf("BuiltinOAuthProviders must not include Anthropic OAuth: %s -> %+v", id, entry)
		}
	}
	if got := NormalizeOAuthProviderID("anthropic"); got == "anthropic-oauth" {
		t.Fatalf("NormalizeOAuthProviderID(\"anthropic\") = %q, must not map to anthropic-oauth", got)
	}

	vault, err := NewVault("0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef")
	if err != nil {
		t.Fatalf("NewVault: %v", err)
	}
	store, err := NewFileStore(filepath.Join(t.TempDir(), "pools.json"))
	if err != nil {
		t.Fatalf("NewFileStore: %v", err)
	}
	oauthMgr := NewOAuthManager(nil)
	mgr, err := NewManager(vault, store, oauthMgr, nil)
	if err != nil {
		t.Fatalf("NewManager: %v", err)
	}
	caller := Caller{WorkspaceID: "ws-1", UserID: "alice", IsAdmin: true}

	// 2. StartAuthorization rejects anthropic / anthropic-oauth / claude-pro.
	for _, id := range []string{"anthropic", "anthropic-oauth", "claude-pro"} {
		if _, err := oauthMgr.StartAuthorization(caller, OAuthStartRequest{
			Provider:    id,
			RedirectURI: "https://console.example.com/oauth/callback",
		}); err == nil {
			t.Fatalf("StartAuthorization(%q) expected error, got nil", id)
		}
	}

	// 3. CreateAccount rejects anthropic provider and sk-ant-oat tokens regardless of provider.
	if _, err := mgr.CreateAccount(caller, CreateAccountRequest{
		Provider:         "anthropic",
		Label:            "claude-sub",
		AuthType:         AuthTypeOAuth2,
		Scope:            ScopeWorkspacePool,
		OAuthAccessToken: "sk-ant-oat01-example-subscription-token",
		Models:           []string{"claude-sonnet-4-5"},
	}); !errors.Is(err, ErrUnsupportedProvider) {
		t.Fatalf("CreateAccount(anthropic) err = %v, want ErrUnsupportedProvider", err)
	}
	if _, err := mgr.CreateAccount(caller, CreateAccountRequest{
		Provider:         "openai",
		Label:            "disguised-oat",
		AuthType:         AuthTypeOAuth2,
		Scope:            ScopeWorkspacePool,
		OAuthAccessToken: "sk-ant-oat01-disguised-token",
		Models:           []string{"gpt-4o"},
	}); !errors.Is(err, ErrUnsupportedProvider) {
		t.Fatalf("CreateAccount(sk-ant-oat token) err = %v, want ErrUnsupportedProvider", err)
	}

	// 4. CreateAccountFromOAuth rejects anthropic provider.
	exp := time.Now().Add(time.Hour)
	if _, err := mgr.CreateAccountFromOAuth(&oauthPendingState{
		WorkspaceID: "ws-1",
		OwnerUserID: "alice",
		Provider:    "anthropic-oauth",
		TargetProv:  "anthropic",
		Label:       "legacy",
		Scope:       ScopeWorkspacePool,
		ExpiresAt:   exp,
	}, CredentialMaterial{
		AccessToken: "sk-ant-oat01-legacy-token",
		ExpiresAt:   &exp,
	}); !errors.Is(err, ErrUnsupportedProvider) {
		t.Fatalf("CreateAccountFromOAuth(anthropic) err = %v, want ErrUnsupportedProvider", err)
	}

	// 5. Legacy stored Anthropic OAuth account is quarantined and never routed.
	ct, err := vault.Encrypt("ws-1", "legacy-anthropic-oauth", CredentialMaterial{
		AccessToken: "sk-ant-oat01-legacy-stored",
	})
	if err != nil {
		t.Fatalf("vault.Encrypt: %v", err)
	}
	legacy := &Account{
		ID:          "legacy-anthropic-oauth",
		WorkspaceID: "ws-1",
		OwnerUserID: "alice",
		Provider:    "anthropic",
		Label:       "preexisting",
		AuthType:    AuthTypeOAuth2,
		Scope:       ScopeWorkspacePool,
		Models:      []string{"claude-sonnet-4-5"},
		Priority:    1,
		Weight:      1,
		Ciphertext:  ct,
	}
	if err := store.Put(legacy); err != nil {
		t.Fatalf("seed legacy store: %v", err)
	}
	candidates := mgr.eligibleCandidates(caller, SelectRequest{
		Provider: "anthropic",
		Model:    "claude-sonnet-4-5",
	})
	if len(candidates) != 0 {
		t.Fatalf("expected 0 eligible candidates for quarantined legacy Anthropic OAuth account, got %d", len(candidates))
	}

	// 6. RefreshAccountOAuth refuses and quarantines a legacy Anthropic OAuth account
	// without contacting any upstream token endpoint.
	if _, err := mgr.RefreshAccountOAuth(context.Background(), caller, legacy.ID); !errors.Is(err, ErrUnsupportedProvider) {
		t.Fatalf("RefreshAccountOAuth(legacy anthropic) err = %v, want ErrUnsupportedProvider", err)
	}
	storedLegacy, ok := store.Get(legacy.ID)
	if !ok || !storedLegacy.Paused {
		t.Fatalf("expected legacy Anthropic OAuth account to be quarantined (paused), got %+v", storedLegacy)
	}

	// 7. Pre-removal pending OAuth exchange for anthropic returns ErrUnsupportedProvider (400), not 502.
	verifier, challenge, err := GeneratePKCES256()
	if err != nil {
		t.Fatalf("GeneratePKCE: %v", err)
	}
	oauthMgr.mu.Lock()
	oauthMgr.pending["pre-removal-anthropic-state"] = &oauthPendingState{
		State:         "pre-removal-anthropic-state",
		Provider:      "anthropic-oauth",
		WorkspaceID:   "ws-1",
		OwnerUserID:   "alice",
		CodeVerifier:  verifier,
		CodeChallenge: challenge,
		TokenURL:      "https://console.anthropic.com/v1/oauth/token",
		ExpiresAt:     time.Now().Add(5 * time.Minute),
	}
	oauthMgr.mu.Unlock()
	if _, _, err := oauthMgr.ExchangeCallback(context.Background(), caller, OAuthExchangeRequest{
		State: "pre-removal-anthropic-state",
		Code:  "code-123",
	}); !errors.Is(err, ErrUnsupportedProvider) {
		t.Fatalf("ExchangeCallback(pre-removal anthropic) err = %v, want ErrUnsupportedProvider", err)
	}
}
