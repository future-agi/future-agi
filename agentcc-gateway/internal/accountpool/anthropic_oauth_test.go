package accountpool

import (
	"context"
	"encoding/base64"
	"encoding/json"
	"errors"
	"io"
	"net/http"
	"net/http/httptest"
	"net/url"
	"path/filepath"
	"strings"
	"testing"
	"time"
)

type anthropicRoundTripFunc func(*http.Request) (*http.Response, error)

func (f anthropicRoundTripFunc) RoundTrip(r *http.Request) (*http.Response, error) {
	return f(r)
}

func jsonResponse(status int, body any) *http.Response {
	raw, _ := json.Marshal(body)
	return &http.Response{
		StatusCode: status,
		Header:     http.Header{"Content-Type": {"application/json"}},
		Body:       io.NopCloser(strings.NewReader(string(raw))),
	}
}

func TestAnthropicOAuth_CatalogBuiltinAndNormalization(t *testing.T) {
	foundCatalog := false
	for _, entry := range OfficialProviderCatalog() {
		if entry.ID == "anthropic" {
			foundCatalog = true
			if entry.OAuthProvider != "anthropic-oauth" {
				t.Fatalf("catalog OAuthProvider = %q, want anthropic-oauth", entry.OAuthProvider)
			}
			if entry.DefaultBase != "https://api.anthropic.com/v1" {
				t.Fatalf("catalog DefaultBase = %q", entry.DefaultBase)
			}
			if entry.Category != "frontier" {
				t.Fatalf("catalog Category = %q, want frontier", entry.Category)
			}
			if len(entry.Models) == 0 {
				t.Fatalf("catalog anthropic models must not be empty")
			}
			break
		}
	}
	if !foundCatalog {
		t.Fatal("OfficialProviderCatalog must include anthropic")
	}

	spec, ok := BuiltinOAuthProviders()["anthropic-oauth"]
	if !ok {
		t.Fatal("BuiltinOAuthProviders must include anthropic-oauth")
	}
	if spec.TargetProvider != "anthropic" ||
		spec.AuthURL != AnthropicOAuthAuthURL ||
		spec.TokenURL != AnthropicOAuthTokenURL ||
		spec.DefaultRedirectURI != AnthropicOAuthDefaultRedirectURI ||
		spec.DefaultClientID != DefaultAnthropicOAuthClientID ||
		!spec.SupportsPKCE || spec.SupportsDevice {
		t.Fatalf("unexpected anthropic-oauth spec: %+v", spec)
	}
	wantScopes := []string{"org:create_api_key", "user:profile", "user:inference", "user:mcp_servers", "user:sessions:claude_code", "user:file_upload"}
	if strings.Join(spec.DefaultScopes, ",") != strings.Join(wantScopes, ",") {
		t.Fatalf("scopes = %v, want %v", spec.DefaultScopes, wantScopes)
	}

	for _, alias := range []string{"anthropic", "anthropic-oauth", "claude", "claude-oauth", "claude-pro", "claude-max"} {
		if got := NormalizeOAuthProviderID(alias); got != "anthropic-oauth" {
			t.Fatalf("NormalizeOAuthProviderID(%q) = %q, want anthropic-oauth", alias, got)
		}
	}
}

func TestAnthropicOAuth_StartAuthorization(t *testing.T) {
	mgr, err := NewManager(nil, nil, nil, nil)
	if err != nil {
		t.Fatalf("NewManager: %v", err)
	}
	caller := Caller{WorkspaceID: "ws-ant", UserID: "alice", IsAdmin: true}

	// Built-in default public PKCE client sets code=true and NeedsManualCallback=true.
	resp, err := mgr.StartOAuthAuthorization(caller, OAuthStartRequest{
		Provider: "claude-pro",
		Scope:    ScopeWorkspacePool,
	})
	if err != nil {
		t.Fatalf("StartOAuthAuthorization(default): %v", err)
	}
	if resp.Provider != "anthropic-oauth" {
		t.Fatalf("provider = %q, want anthropic-oauth", resp.Provider)
	}
	if !resp.NeedsManualCallback {
		t.Fatal("expected NeedsManualCallback=true for default hosted code-display callback")
	}
	if resp.RedirectURI != AnthropicOAuthDefaultRedirectURI {
		t.Fatalf("redirect_uri = %q, want %q", resp.RedirectURI, AnthropicOAuthDefaultRedirectURI)
	}
	u, err := url.Parse(resp.AuthorizationURL)
	if err != nil {
		t.Fatalf("parse authorization_url: %v", err)
	}
	if u.Scheme != "https" || u.Host != "claude.ai" || u.Path != "/oauth/authorize" {
		t.Fatalf("unexpected authorize URL: %s", resp.AuthorizationURL)
	}
	q := u.Query()
	if q.Get("client_id") != DefaultAnthropicOAuthClientID {
		t.Fatalf("client_id = %q, want %q", q.Get("client_id"), DefaultAnthropicOAuthClientID)
	}
	if q.Get("redirect_uri") != AnthropicOAuthDefaultRedirectURI {
		t.Fatalf("redirect_uri = %q, want %q", q.Get("redirect_uri"), AnthropicOAuthDefaultRedirectURI)
	}
	if q.Get("code") != "true" {
		t.Fatalf("expected code=true for default Anthropic callback, got %q", q.Get("code"))
	}
	if q.Get("code_challenge_method") != "S256" || q.Get("code_challenge") == "" {
		t.Fatal("missing PKCE S256 challenge")
	}
	if q.Get("scope") != "org:create_api_key user:profile user:inference user:mcp_servers user:sessions:claude_code user:file_upload" {
		t.Fatalf("unexpected scope: %q", q.Get("scope"))
	}

	// Custom workspace client with HTTPS redirect does not require manual paste or code=true.
	customResp, err := mgr.StartOAuthAuthorization(caller, OAuthStartRequest{
		Provider:    "anthropic",
		ClientID:    "workspace-custom-client",
		RedirectURI: "https://app.example.com/oauth/anthropic/callback",
		Scope:       ScopePersonal,
	})
	if err != nil {
		t.Fatalf("StartOAuthAuthorization(custom): %v", err)
	}
	if customResp.NeedsManualCallback {
		t.Fatal("custom HTTPS redirect must not set NeedsManualCallback=true")
	}
	cu, err := url.Parse(customResp.AuthorizationURL)
	if err != nil {
		t.Fatalf("parse custom authorization_url: %v", err)
	}
	if cu.Query().Get("client_id") != "workspace-custom-client" {
		t.Fatalf("custom client_id = %q", cu.Query().Get("client_id"))
	}
	if cu.Query().Get("code") != "" {
		t.Fatalf("custom HTTPS redirect must not set code=true, got %q", cu.Query().Get("code"))
	}
}

func TestAnthropicOAuth_ClientIDEnvOverride(t *testing.T) {
	t.Setenv("AGENTCC_ANTHROPIC_OAUTH_CLIENT_ID", "custom-env-client-id")
	if got := AnthropicOAuthClientID(); got != "custom-env-client-id" {
		t.Fatalf("AnthropicOAuthClientID() = %q, want custom-env-client-id", got)
	}
}

func TestAnthropicOAuth_ExchangeFormatsJSONAndRefresh(t *testing.T) {
	var (
		seenExchangeBody map[string]string
		seenExchangeCT   string
		seenRefreshBody  map[string]string
		seenRefreshCT    string
		exchangeCalls    int
		refreshCalls     int
	)
	fakeJWT := "hdr." + base64.RawURLEncoding.EncodeToString([]byte(`{"email":"leak@example.com","https://api.openai.com/auth":{"chatgpt_account_id":"should-ignore","chatgpt_plan_type":"pro"}}`)) + ".sig"

	client := &http.Client{
		Transport: anthropicRoundTripFunc(func(r *http.Request) (*http.Response, error) {
			if r.URL.String() != AnthropicOAuthTokenURL {
				t.Errorf("unexpected token URL: %s", r.URL.String())
				return jsonResponse(http.StatusBadRequest, map[string]string{"error": "wrong_url"}), nil
			}
			if r.Header.Get("Accept") != "application/json" {
				t.Errorf("Accept = %q, want application/json", r.Header.Get("Accept"))
			}
			var payload map[string]string
			if err := json.NewDecoder(r.Body).Decode(&payload); err != nil {
				t.Errorf("expected JSON request body, decode error: %v", err)
				return jsonResponse(http.StatusBadRequest, map[string]string{"error": "invalid_json"}), nil
			}
			switch payload["grant_type"] {
			case "authorization_code":
				exchangeCalls++
				seenExchangeCT = r.Header.Get("Content-Type")
				seenExchangeBody = payload
				return jsonResponse(http.StatusOK, map[string]any{
					"access_token":  "sk-ant-oat01-access-v1",
					"refresh_token": "sk-ant-ort01-refresh-v1",
					"token_type":    "Bearer",
					"expires_in":    3600,
				}), nil
			case "refresh_token":
				refreshCalls++
				seenRefreshCT = r.Header.Get("Content-Type")
				seenRefreshBody = payload
				return jsonResponse(http.StatusOK, map[string]any{
					"access_token":  "sk-ant-oat01-access-v2",
					"refresh_token": "sk-ant-ort01-refresh-v2",
					"id_token":      fakeJWT,
					"token_type":    "Bearer",
					"expires_in":    3600,
				}), nil
			default:
				return jsonResponse(http.StatusBadRequest, map[string]string{"error": "unsupported_grant_type"}), nil
			}
		}),
	}

	vault, err := NewVault("0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef")
	if err != nil {
		t.Fatalf("NewVault: %v", err)
	}
	store, err := NewFileStore(filepath.Join(t.TempDir(), "pools.json"))
	if err != nil {
		t.Fatalf("NewFileStore: %v", err)
	}
	oauthMgr := NewOAuthManager(client)
	mgr, err := NewManager(vault, store, oauthMgr, nil)
	if err != nil {
		t.Fatalf("NewManager: %v", err)
	}
	caller := Caller{WorkspaceID: "ws-ant", UserID: "alice", IsAdmin: true}

	// 1. code#state pasted into CallbackURL.
	start1, err := mgr.StartOAuthAuthorization(caller, OAuthStartRequest{
		Provider: "anthropic",
		Scope:    ScopeWorkspacePool,
		Label:    "Claude Max Paste",
	})
	if err != nil {
		t.Fatalf("start1: %v", err)
	}
	// Mismatched explicit state must fail in constant time without consuming the valid flow?
	// Check mismatch rejection first.
	if _, _, err := oauthMgr.ExchangeCallback(context.Background(), caller, OAuthExchangeRequest{
		State:       "wrong-state",
		CallbackURL: "auth-code-1#" + start1.State,
	}); !errors.Is(err, ErrInvalidOAuthState) {
		t.Fatalf("mismatched callback_url state err = %v, want ErrInvalidOAuthState", err)
	}
	// Malformed callback_url inputs must be rejected.
	for _, bad := range []string{"not-a-url", "#onlystate", "ftp://example.com#state", "code with space#state"} {
		if _, _, err := oauthMgr.ExchangeCallback(context.Background(), caller, OAuthExchangeRequest{
			CallbackURL: bad,
		}); !errors.Is(err, ErrInvalidInput) {
			t.Fatalf("ExchangeCallback(bad=%q) err = %v, want ErrInvalidInput", bad, err)
		}
	}
	pending1, mat1, err := oauthMgr.ExchangeCallback(context.Background(), caller, OAuthExchangeRequest{
		CallbackURL: "auth-code-1#" + start1.State,
	})
	if err != nil {
		t.Fatalf("ExchangeCallback(code#state in CallbackURL): %v", err)
	}
	if seenExchangeCT != "application/json" {
		t.Fatalf("exchange Content-Type = %q, want application/json", seenExchangeCT)
	}
	if seenExchangeBody["code"] != "auth-code-1" ||
		seenExchangeBody["state"] != start1.State ||
		seenExchangeBody["client_id"] != DefaultAnthropicOAuthClientID ||
		seenExchangeBody["redirect_uri"] != AnthropicOAuthDefaultRedirectURI ||
		seenExchangeBody["code_verifier"] == "" {
		t.Fatalf("unexpected JSON exchange body: %+v", seenExchangeBody)
	}
	if _, exists := seenExchangeBody["client_secret"]; exists {
		t.Fatal("public Anthropic PKCE exchange must not include client_secret")
	}

	acct, err := mgr.CreateAccountFromOAuth(pending1, mat1)
	if err != nil {
		t.Fatalf("CreateAccountFromOAuth: %v", err)
	}
	if acct.Provider != "anthropic" || acct.OAuthProvider != "anthropic-oauth" {
		t.Fatalf("unexpected account provider fields: %+v", acct)
	}

	// 2. code#state pasted into Code field.
	start2, err := mgr.StartOAuthAuthorization(caller, OAuthStartRequest{
		Provider: "claude-max",
		Scope:    ScopePersonal,
	})
	if err != nil {
		t.Fatalf("start2: %v", err)
	}
	if _, _, err := oauthMgr.ExchangeCallback(context.Background(), caller, OAuthExchangeRequest{
		State: "wrong-state",
		Code:  "auth-code-2#" + start2.State,
	}); !errors.Is(err, ErrInvalidOAuthState) {
		t.Fatalf("mismatched code#state err = %v, want ErrInvalidOAuthState", err)
	}
	if _, _, err := oauthMgr.ExchangeCallback(context.Background(), caller, OAuthExchangeRequest{
		Code: "auth-code-2#" + start2.State,
	}); err != nil {
		t.Fatalf("ExchangeCallback(code#state in Code): %v", err)
	}

	// 3. Full callback URL paste.
	start3, err := mgr.StartOAuthAuthorization(caller, OAuthStartRequest{
		Provider: "anthropic-oauth",
		Scope:    ScopePersonal,
	})
	if err != nil {
		t.Fatalf("start3: %v", err)
	}
	cbURL := AnthropicOAuthDefaultRedirectURI + "?code=auth-code-3&state=" + url.QueryEscape(start3.State)
	if _, _, err := oauthMgr.ExchangeCallback(context.Background(), caller, OAuthExchangeRequest{
		CallbackURL: cbURL,
	}); err != nil {
		t.Fatalf("ExchangeCallback(URL): %v", err)
	}

	// 4. Explicit {code, state}.
	start4, err := mgr.StartOAuthAuthorization(caller, OAuthStartRequest{
		Provider: "anthropic",
		Scope:    ScopePersonal,
	})
	if err != nil {
		t.Fatalf("start4: %v", err)
	}
	if _, _, err := oauthMgr.ExchangeCallback(context.Background(), caller, OAuthExchangeRequest{
		State: start4.State,
		Code:  "auth-code-4",
	}); err != nil {
		t.Fatalf("ExchangeCallback(explicit): %v", err)
	}
	if exchangeCalls != 4 {
		t.Fatalf("exchangeCalls = %d, want 4", exchangeCalls)
	}

	// 5. RefreshAccountOAuth sends JSON body and rotates stored tokens without extracting Codex claims.
	refreshedView, refreshedMat, err := mgr.RefreshAccountOAuthWithMaterial(context.Background(), caller, acct.ID)
	if err != nil {
		t.Fatalf("RefreshAccountOAuthWithMaterial: %v", err)
	}
	if refreshCalls != 1 {
		t.Fatalf("refreshCalls = %d, want 1", refreshCalls)
	}
	if seenRefreshCT != "application/json" {
		t.Fatalf("refresh Content-Type = %q, want application/json", seenRefreshCT)
	}
	if seenRefreshBody["grant_type"] != "refresh_token" ||
		seenRefreshBody["refresh_token"] != "sk-ant-ort01-refresh-v1" ||
		seenRefreshBody["client_id"] != DefaultAnthropicOAuthClientID {
		t.Fatalf("unexpected JSON refresh body: %+v", seenRefreshBody)
	}
	if refreshedMat.AccessToken != "sk-ant-oat01-access-v2" || refreshedMat.RefreshToken != "sk-ant-ort01-refresh-v2" {
		t.Fatalf("tokens did not rotate: %+v", refreshedMat)
	}
	if refreshedMat.ChatGPTAccountID != "" || refreshedMat.Email != "" || refreshedMat.PlanType != "" {
		t.Fatalf("Anthropic refresh must not extract Codex JWT claims: %+v", refreshedMat)
	}
	if refreshedView.ID != acct.ID || refreshedView.KeyFingerprint != MaskSecret("sk-ant-oat01-access-v2") {
		t.Fatalf("unexpected refreshed view: %+v", refreshedView)
	}
}

func TestAnthropicOAuth_CreateRehydrateAndLiveModelsHeaders(t *testing.T) {
	vault, err := NewVault("0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef")
	if err != nil {
		t.Fatalf("NewVault: %v", err)
	}
	store, err := NewFileStore(filepath.Join(t.TempDir(), "pools.json"))
	if err != nil {
		t.Fatalf("NewFileStore: %v", err)
	}
	mgr, err := NewManager(vault, store, NewOAuthManager(nil), nil)
	if err != nil {
		t.Fatalf("NewManager: %v", err)
	}

	admin := Caller{WorkspaceID: "ws-ant", UserID: "alice", IsAdmin: true}
	member := Caller{WorkspaceID: "ws-ant", UserID: "bob", IsAdmin: false}

	// Create personal and workspace_pool accounts using aliases and sk-ant-oat tokens.
	personalView, err := mgr.CreateAccount(member, CreateAccountRequest{
		Provider:         "claude-pro",
		Label:            "Bob Personal Claude",
		AuthType:         AuthTypeOAuth2,
		Scope:            ScopePersonal,
		OAuthAccessToken: "sk-ant-oat01-bob-personal",
		Models:           []string{"claude-sonnet-4-5"},
	})
	if err != nil {
		t.Fatalf("CreateAccount(personal): %v", err)
	}
	if personalView.Provider != "anthropic" || personalView.OAuthProvider != "anthropic-oauth" {
		t.Fatalf("expected normalized provider/oauth_provider, got %+v", personalView)
	}
	poolView, err := mgr.CreateAccount(admin, CreateAccountRequest{
		Provider:         "claude-max",
		Label:            "Team Claude Pool",
		AuthType:         AuthTypeOAuth2,
		Scope:            ScopeWorkspacePool,
		OAuthAccessToken: "sk-ant-oat01-team-pool",
		Models:           []string{"claude-sonnet-4-5"},
	})
	if err != nil {
		t.Fatalf("CreateAccount(workspace_pool): %v", err)
	}
	if poolView.Provider != "anthropic" || poolView.OAuthProvider != "anthropic-oauth" {
		t.Fatalf("expected normalized provider/oauth_provider, got %+v", poolView)
	}

	// Stored material defaults ClientID and TokenURL for Anthropic OAuth.
	storedPool, ok := store.Get(poolView.ID)
	if !ok {
		t.Fatal("stored pool account missing")
	}
	mat, err := vault.Decrypt(storedPool.WorkspaceID, storedPool.ID, storedPool.Ciphertext)
	if err != nil {
		t.Fatalf("decrypt: %v", err)
	}
	if mat.ClientID != DefaultAnthropicOAuthClientID || mat.TokenURL != AnthropicOAuthTokenURL {
		t.Fatalf("unexpected default client_id/token_url: %+v", mat)
	}
	infPool := ResolveOAuthInferenceConfig(storedPool, mat)
	if !infPool.OAuthBearer || infPool.APIFormat != "anthropic" || infPool.BaseURL != "https://api.anthropic.com" {
		t.Fatalf("ResolveOAuthInferenceConfig(pool) = %+v, want anthropic oauth bearer", infPool)
	}
	infRaw := ResolveOAuthInferenceConfig(nil, CredentialMaterial{AccessToken: "sk-ant-oat01-raw"})
	if !infRaw.OAuthBearer || infRaw.APIFormat != "anthropic" {
		t.Fatalf("ResolveOAuthInferenceConfig(sk-ant-oat) = %+v, want anthropic oauth bearer", infRaw)
	}

	// RehydrateAccount accepts Anthropic OAuth in both scopes.
	exp := time.Now().Add(time.Hour)
	for _, tc := range []struct {
		id    string
		scope Scope
		owner string
	}{
		{"rehyd-personal", ScopePersonal, "bob"},
		{"rehyd-pool", ScopeWorkspacePool, "alice"},
	} {
		if err := mgr.RehydrateAccount("ws-ant", tc.owner, RehydrateAccountPayload{
			ID:            tc.id,
			Provider:      "anthropic",
			Label:         tc.id,
			AuthType:      AuthTypeOAuth2,
			Scope:         tc.scope,
			OAuthProvider: "anthropic-oauth",
			Models:        []string{"claude-sonnet-4-5"},
			Credentials: CredentialMaterial{
				AccessToken: "sk-ant-oat01-" + tc.id,
				ExpiresAt:   &exp,
			},
		}); err != nil {
			t.Fatalf("RehydrateAccount(%s): %v", tc.id, err)
		}
	}

	// fetchLiveProviderModels sends Authorization: Bearer, anthropic-version, and anthropic-beta.
	var gotHeaders http.Header
	var gotURL string
	modelsSrv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		gotHeaders = r.Header.Clone()
		gotURL = r.URL.Path
		w.Header().Set("Content-Type", "application/json")
		_, _ = w.Write([]byte(`{"data":[{"id":"claude-sonnet-4-5"},{"id":"claude-opus-4-1"}]}`))
	}))
	defer modelsSrv.Close()
	allowInsecureLoopbackForTest.Store(true)
	defer allowInsecureLoopbackForTest.Store(false)

	mgr.mu.Lock()
	mgr.refreshClient = modelsSrv.Client()
	mgr.providerBaseOverrides = map[string]string{"anthropic": modelsSrv.URL}
	mgr.mu.Unlock()

	modelsList, isFallback, err := mgr.fetchLiveProviderModels(context.Background(), storedPool, "sk-ant-oat01-team-pool")
	if err != nil || isFallback {
		t.Fatalf("fetchLiveProviderModels err=%v fallback=%v", err, isFallback)
	}
	if gotURL != "/models" {
		t.Fatalf("models path = %q, want /models", gotURL)
	}
	if gotHeaders.Get("Authorization") != "Bearer sk-ant-oat01-team-pool" {
		t.Fatalf("Authorization = %q", gotHeaders.Get("Authorization"))
	}
	if gotHeaders.Get("anthropic-version") != "2023-06-01" {
		t.Fatalf("anthropic-version = %q, want 2023-06-01", gotHeaders.Get("anthropic-version"))
	}
	if gotHeaders.Get("anthropic-beta") != AnthropicOAuthBetaHeader {
		t.Fatalf("anthropic-beta = %q, want %q", gotHeaders.Get("anthropic-beta"), AnthropicOAuthBetaHeader)
	}
	if len(modelsList) != 2 {
		t.Fatalf("unexpected modelsList: %v", modelsList)
	}
}
