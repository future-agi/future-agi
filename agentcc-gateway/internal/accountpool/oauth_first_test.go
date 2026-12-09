package accountpool

import (
	"context"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
	"time"
)

func TestOAuthFirstAPIFallbackRouting(t *testing.T) {
	vault, err := NewVault("test-master-key-oauth-first-routing-32bytes")
	if err != nil {
		t.Fatalf("NewVault: %v", err)
	}
	store, _ := NewFileStore("")
	mgr, err := NewManager(vault, store, nil, nil)
	if err != nil {
		t.Fatalf("NewManager: %v", err)
	}

	caller := Caller{WorkspaceID: "ws-oauth-first", UserID: "u-1", KeyID: "k-1", IsAdmin: true}
	exp := time.Now().Add(2 * time.Hour)

	oauthAcct, err := mgr.CreateAccount(caller, CreateAccountRequest{
		Provider:          "anthropic",
		Label:             "Anthropic OAuth #1",
		AuthType:          AuthTypeOAuth,
		Scope:             ScopeWorkspacePool,
		OAuthAccessToken:  "oa_tok_secret_12345",
		OAuthRefreshToken: "oa_ref_secret_67890",
		TokenExpiresAt:    &exp,
		OAuthScopes:       []string{"user:inference"},
		Models:            []string{"claude-sonnet-4-5"},
	})
	if err != nil {
		t.Fatalf("CreateAccount oauth: %v", err)
	}
	if oauthAcct.AuthType != AuthTypeOAuth {
		t.Fatalf("expected auth_type=oauth, got %q", oauthAcct.AuthType)
	}

	apiAcct, err := mgr.CreateAccount(caller, CreateAccountRequest{
		Provider: "anthropic",
		Label:    "Anthropic API Overflow",
		AuthType: AuthTypeAPIKey,
		Scope:    ScopeWorkspacePool,
		APIKey:   "sk-ant-api-overflow-99999",
		Models:   []string{"claude-sonnet-4-5"},
	})
	if err != nil {
		t.Fatalf("CreateAccount api_key: %v", err)
	}

	// 1. Healthy OAuth account MUST be chosen over API Key under oauth_first_api_fallback.
	sel, err := mgr.Select(context.Background(), caller, SelectRequest{
		Provider: "anthropic",
		Model:    "claude-sonnet-4-5",
		Strategy: StrategyOAuthFirstAPIFallback,
	})
	if err != nil {
		t.Fatalf("Select #1: %v", err)
	}
	if sel.Account.ID != oauthAcct.ID {
		t.Fatalf("expected OAuth account %s, got %s (%s)", oauthAcct.ID, sel.Account.ID, sel.Account.AuthType)
	}

	// 2. When OAuth account exceeds soft-cap (>=80% utilization -> headroom <=20%), overflow to API Key.
	hdr := http.Header{}
	hdr.Set("x-ratelimit-limit-requests", "100")
	hdr.Set("x-ratelimit-remaining-requests", "10") // 90% utilized, 10% headroom <= 20%
	mgr.Quota().ObserveResponse(oauthAcct.ID, http.StatusOK, hdr)

	sel2, err := mgr.Select(context.Background(), caller, SelectRequest{
		Provider: "anthropic",
		Model:    "claude-sonnet-4-5",
		Strategy: StrategyOAuthFirstAPIFallback,
	})
	if err != nil {
		t.Fatalf("Select #2: %v", err)
	}
	if sel2.Account.ID != apiAcct.ID {
		t.Fatalf("expected overflow to API Key account %s, got %s", apiAcct.ID, sel2.Account.ID)
	}

	// 3. When OAuth account is cooling down (429), overflow to API Key.
	mgr.Quota().SetCooldown(oauthAcct.ID, 30*time.Second, "rate_limited")
	sel3, err := mgr.Select(context.Background(), caller, SelectRequest{
		Provider: "anthropic",
		Model:    "claude-sonnet-4-5",
		Strategy: StrategyOAuthFirstAPIFallback,
	})
	if err != nil {
		t.Fatalf("Select #3: %v", err)
	}
	if sel3.Account.ID != apiAcct.ID {
		t.Fatalf("expected 429 overflow to API Key account %s, got %s", apiAcct.ID, sel3.Account.ID)
	}
}

func TestOAuthClientConfigAndManualRefreshHTTP(t *testing.T) {
	allowInsecureLoopbackForTest.Store(true)
	t.Cleanup(func() { allowInsecureLoopbackForTest.Store(false) })

	// Mock upstream OAuth token server
	tokenSrv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "application/json")
		_ = json.NewEncoder(w).Encode(map[string]any{
			"access_token":  "oa_refreshed_tok_new_8888",
			"refresh_token": "oa_refreshed_ref_new_9999",
			"token_type":    "Bearer",
			"expires_in":    7200,
		})
	}))
	defer tokenSrv.Close()

	vault, _ := NewVault("test-master-key-oauth-client-config-32bytes")
	store, _ := NewFileStore("")
	oauthMgr := NewOAuthManager(tokenSrv.Client())
	oauthMgr.RegisterProvider(OAuthProviderSpec{
		ID:             "anthropic-oauth",
		DisplayName:    "Anthropic OAuth2",
		TargetProvider: "anthropic",
		AuthURL:        tokenSrv.URL + "/authorize",
		TokenURL:       tokenSrv.URL + "/token",
		DefaultScopes:  []string{"user:inference"},
		SupportsPKCE:   true,
	})
	mgr, _ := NewManager(vault, store, oauthMgr, nil)

	caller := Caller{WorkspaceID: "ws-cfg", UserID: "u-admin", KeyID: "k-1", IsAdmin: true}
	handler := NewHTTPHandler(mgr, func(r *http.Request) (Caller, error) {
		if r.Header.Get("Authorization") == "Bearer valid-key" {
			return caller, nil
		}
		return Caller{}, ErrUnauthenticated
	})

	// 1. Unauthenticated client-config POST/GET must fail closed with 401 (GAP-05).
	recUnauth := httptest.NewRecorder()
	handler.SaveOAuthClientConfig(recUnauth, httptest.NewRequest(http.MethodPost, "/v1/account-pools/oauth/client-config", strings.NewReader(`{"provider":"anthropic","client_id":"cid-1"}`)))
	if recUnauth.Code != http.StatusUnauthorized {
		t.Fatalf("expected 401 on unauth SaveOAuthClientConfig, got %d", recUnauth.Code)
	}

	// 2. Save workspace OAuth client config with client_secret; verify secret is NEVER leaked in response or GET.
	saveReq := httptest.NewRequest(http.MethodPost, "/v1/account-pools/oauth/client-config", strings.NewReader(`{"provider":"anthropic","client_id":"cid-anthropic-123","client_secret":"super-secret-value-xyz"}`))
	saveReq.Header.Set("Authorization", "Bearer valid-key")
	recSave := httptest.NewRecorder()
	handler.SaveOAuthClientConfig(recSave, saveReq)
	if recSave.Code != http.StatusOK {
		t.Fatalf("SaveOAuthClientConfig failed: %d %s", recSave.Code, recSave.Body.String())
	}
	if strings.Contains(recSave.Body.String(), "super-secret-value-xyz") {
		t.Fatalf("client_secret leaked in POST response!")
	}

	listReq := httptest.NewRequest(http.MethodGet, "/v1/account-pools/oauth/client-config", nil)
	listReq.Header.Set("Authorization", "Bearer valid-key")
	recList := httptest.NewRecorder()
	handler.ListOAuthClientConfigs(recList, listReq)
	if recList.Code != http.StatusOK {
		t.Fatalf("ListOAuthClientConfigs failed: %d", recList.Code)
	}
	if strings.Contains(recList.Body.String(), "super-secret-value-xyz") {
		t.Fatalf("client_secret leaked in GET response!")
	}
	if !strings.Contains(recList.Body.String(), "cid-anthropic-123") {
		t.Fatalf("expected client_id in GET response, got: %s", recList.Body.String())
	}

	// 3. StartOAuth should automatically inherit workspace client_id!
	startReq := httptest.NewRequest(http.MethodPost, "/v1/account-pools/oauth/start", strings.NewReader(`{"provider":"anthropic","redirect_uri":"http://127.0.0.1:4300/agentcc/account-pools/oauth/callback"}`))
	startReq.Header.Set("Authorization", "Bearer valid-key")
	recStart := httptest.NewRecorder()
	handler.StartOAuth(recStart, startReq)
	if recStart.Code != http.StatusOK {
		t.Fatalf("StartOAuth failed: %d %s", recStart.Code, recStart.Body.String())
	}
	if !strings.Contains(recStart.Body.String(), "cid-anthropic-123") {
		t.Fatalf("expected StartOAuth URL to include workspace client_id, got: %s", recStart.Body.String())
	}

	// 4. Create OAuth account with token_url pointing to mock server and invoke POST /{id}/oauth/refresh.
	acct, err := mgr.CreateAccount(caller, CreateAccountRequest{
		Provider:          "anthropic",
		Label:             "Anthropic CLI OAuth",
		AuthType:          AuthTypeOAuth,
		Scope:             ScopeWorkspacePool,
		OAuthAccessToken:  "oa_old_tok_1111",
		OAuthRefreshToken: "oa_old_ref_2222",
	})
	if err != nil {
		t.Fatalf("CreateAccount: %v", err)
	}
	// Inject mock token URL into encrypted credentials so refresh hits tokenSrv
	stored, _ := store.Get(acct.ID)
	mat, _ := vault.Decrypt(caller.WorkspaceID, acct.ID, stored.Ciphertext)
	mat.TokenURL = tokenSrv.URL + "/token"
	stored.Ciphertext, _ = vault.Encrypt(caller.WorkspaceID, acct.ID, mat)
	_ = store.Put(stored)

	refreshReq := httptest.NewRequest(http.MethodPost, "/v1/account-pools/"+acct.ID+"/oauth/refresh", nil)
	refreshReq.Header.Set("Authorization", "Bearer valid-key")
	recRef := httptest.NewRecorder()
	handler.RefreshOAuth(recRef, refreshReq)
	if recRef.Code != http.StatusOK {
		t.Fatalf("RefreshOAuth failed: %d %s", recRef.Code, recRef.Body.String())
	}
	if strings.Contains(recRef.Body.String(), "oa_refreshed_tok_new_8888") {
		t.Fatalf("access_token leaked in refresh response!")
	}
	var refreshedView AccountView
	if err := json.Unmarshal(recRef.Body.Bytes(), &refreshedView); err != nil {
		t.Fatalf("unmarshal refresh view: %v", err)
	}
	if refreshedView.TokenExpiresAt == nil {
		t.Fatalf("expected token_expires_at to be populated after refresh")
	}
}
