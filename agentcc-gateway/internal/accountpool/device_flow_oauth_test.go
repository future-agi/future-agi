package accountpool

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"net/http"
	"net/http/httptest"
	"path/filepath"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"time"
)

func TestDeviceFlow_AllProvidersLifecycleAndQwenPKCEResourceURL(t *testing.T) {
	allowInsecureLoopbackForTest.Store(true)
	t.Cleanup(func() { allowInsecureLoopbackForTest.Store(false) })

	cases := []struct {
		name               string
		providerID         string
		targetProvider     string
		defaultClientID    string
		usesPKCE           bool
		githubStylePending bool
		resourceURL        string
		wantResourceURL    string
	}{
		{
			name:               "github-models",
			providerID:         "github-models",
			targetProvider:     "github-models",
			defaultClientID:    DefaultGitHubOAuthClientID,
			githubStylePending: true,
		},
		{
			name:            "xai-oauth",
			providerID:      "xai-oauth",
			targetProvider:  "xai",
			defaultClientID: DefaultXAIOAuthClientID,
		},
		{
			name:            "kimi-oauth",
			providerID:      "kimi-oauth",
			targetProvider:  "kimi",
			defaultClientID: DefaultKimiOAuthClientID,
		},
		{
			name:            "qwen-oauth",
			providerID:      "qwen-oauth",
			targetProvider:  "qwen",
			defaultClientID: DefaultQwenOAuthClientID,
			usesPKCE:        true,
			resourceURL:     "portal.qwen.ai",
			wantResourceURL: "https://portal.qwen.ai/v1",
		},
	}

	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			var (
				mu             sync.Mutex
				pollCount      int
				gotChallenge   string
				gotMethod      string
				gotVerifier    string
				gotStartClient string
			)

			var srv *httptest.Server
			srv = httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				if err := r.ParseForm(); err != nil {
					w.WriteHeader(http.StatusBadRequest)
					return
				}
				w.Header().Set("Content-Type", "application/json")
				switch r.URL.Path {
				case "/device":
					mu.Lock()
					gotStartClient = r.FormValue("client_id")
					gotChallenge = r.FormValue("code_challenge")
					gotMethod = r.FormValue("code_challenge_method")
					mu.Unlock()
					_ = json.NewEncoder(w).Encode(map[string]any{
						"device_code":               "dev-code-" + tc.providerID,
						"user_code":                 "ABCD-1234",
						"verification_uri":          srv.URL + "/verify",
						"verification_uri_complete": srv.URL + "/verify?user_code=ABCD-1234",
						"expires_in":                600,
						"interval":                  5,
					})
				case "/token":
					mu.Lock()
					pollCount++
					n := pollCount
					gotVerifier = r.FormValue("code_verifier")
					mu.Unlock()
					if r.FormValue("grant_type") != "urn:ietf:params:oauth:grant-type:device_code" {
						w.WriteHeader(http.StatusBadRequest)
						_ = json.NewEncoder(w).Encode(map[string]any{"error": "unsupported_grant_type"})
						return
					}
					if n == 1 {
						if !tc.githubStylePending {
							w.WriteHeader(http.StatusBadRequest)
						}
						_ = json.NewEncoder(w).Encode(map[string]any{"error": "authorization_pending"})
						return
					}
					if n == 2 {
						if !tc.githubStylePending {
							w.WriteHeader(http.StatusBadRequest)
						}
						_ = json.NewEncoder(w).Encode(map[string]any{"error": "slow_down"})
						return
					}
					resp := map[string]any{
						"access_token":  "tok-" + tc.providerID,
						"refresh_token": "ref-" + tc.providerID,
						"token_type":    "Bearer",
						"expires_in":    3600,
					}
					if tc.resourceURL != "" {
						resp["resource_url"] = tc.resourceURL
					}
					_ = json.NewEncoder(w).Encode(resp)
				default:
					w.WriteHeader(http.StatusNotFound)
				}
			}))
			defer srv.Close()

			vault, err := NewVault("0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef")
			if err != nil {
				t.Fatalf("NewVault: %v", err)
			}
			store, err := NewFileStore(filepath.Join(t.TempDir(), "pool.json"))
			if err != nil {
				t.Fatalf("NewFileStore: %v", err)
			}
			oauthMgr := NewOAuthManager(srv.Client())
			spec := BuiltinOAuthProviders()[tc.providerID]
			spec.DeviceAuthURL = srv.URL + "/device"
			spec.TokenURL = srv.URL + "/token"
			spec.VerificationURI = srv.URL + "/verify"
			oauthMgr.RegisterProvider(spec)

			mgr, err := NewManager(vault, store, oauthMgr, nil)
			if err != nil {
				t.Fatalf("NewManager: %v", err)
			}
			alice := Caller{WorkspaceID: "ws-dev", UserID: "alice", IsAdmin: true}
			h := NewHTTPHandler(mgr, func(_ *http.Request) (Caller, error) { return alice, nil })

			startBody, _ := json.Marshal(OAuthStartRequest{
				Provider: tc.providerID,
				Scope:    ScopePersonal,
			})
			startRec := httptest.NewRecorder()
			h.StartOAuth(startRec, httptest.NewRequest(http.MethodPost, "/v1/account-pools/oauth/start", bytes.NewReader(startBody)))
			if startRec.Code != http.StatusOK {
				t.Fatalf("StartOAuth status=%d body=%s", startRec.Code, startRec.Body.String())
			}
			var startResp OAuthStartResponse
			if err := json.Unmarshal(startRec.Body.Bytes(), &startResp); err != nil {
				t.Fatalf("decode startResp: %v", err)
			}
			if startResp.Flow != "device_code" {
				t.Fatalf("Flow = %q, want device_code", startResp.Flow)
			}
			if startResp.UserCode != "ABCD-1234" || startResp.Interval != 5 {
				t.Fatalf("unexpected device start response: %+v", startResp)
			}
			if gotStartClient != tc.defaultClientID {
				t.Fatalf("device start client_id = %q, want %q", gotStartClient, tc.defaultClientID)
			}
			if tc.usesPKCE && (gotChallenge == "" || gotMethod != "S256" || startResp.CodeChallengeMethod != "S256") {
				t.Fatalf("expected PKCE S256 challenge on start: challenge=%q method=%q respMethod=%q", gotChallenge, gotMethod, startResp.CodeChallengeMethod)
			}

			// Poll 1 -> 202 authorization_pending
			pollBody, _ := json.Marshal(OAuthExchangeRequest{State: startResp.State})
			rec1 := httptest.NewRecorder()
			h.ExchangeOAuth(rec1, httptest.NewRequest(http.MethodPost, "/v1/account-pools/oauth/exchange", bytes.NewReader(pollBody)))
			if rec1.Code != http.StatusAccepted {
				t.Fatalf("poll1 status=%d body=%s, want 202", rec1.Code, rec1.Body.String())
			}
			var p1 struct {
				Status   string `json:"status"`
				Pending  bool   `json:"pending"`
				State    string `json:"state"`
				Interval int    `json:"interval"`
			}
			if err := json.Unmarshal(rec1.Body.Bytes(), &p1); err != nil {
				t.Fatalf("decode poll1: %v", err)
			}
			if p1.Status != "authorization_pending" || !p1.Pending || p1.Interval != 5 || p1.State != startResp.State {
				t.Fatalf("unexpected poll1 payload: %+v", p1)
			}

			// Poll 2 -> 202 slow_down (interval bumped from 5 to 10 and persisted in FileStore)
			rec2 := httptest.NewRecorder()
			h.ExchangeOAuth(rec2, httptest.NewRequest(http.MethodPost, "/v1/account-pools/oauth/exchange", bytes.NewReader(pollBody)))
			if rec2.Code != http.StatusAccepted {
				t.Fatalf("poll2 status=%d body=%s, want 202", rec2.Code, rec2.Body.String())
			}
			var p2 struct {
				Status   string `json:"status"`
				Pending  bool   `json:"pending"`
				Interval int    `json:"interval"`
			}
			if err := json.Unmarshal(rec2.Body.Bytes(), &p2); err != nil {
				t.Fatalf("decode poll2: %v", err)
			}
			if p2.Status != "slow_down" || !p2.Pending || p2.Interval != 10 {
				t.Fatalf("unexpected poll2 payload: %+v", p2)
			}

			// Poll 3 -> 200 success
			rec3 := httptest.NewRecorder()
			h.ExchangeOAuth(rec3, httptest.NewRequest(http.MethodPost, "/v1/account-pools/oauth/exchange", bytes.NewReader(pollBody)))
			if rec3.Code != http.StatusOK {
				t.Fatalf("poll3 status=%d body=%s, want 200", rec3.Code, rec3.Body.String())
			}
			var cb OAuthCallbackResult
			if err := json.Unmarshal(rec3.Body.Bytes(), &cb); err != nil {
				t.Fatalf("decode poll3: %v", err)
			}
			if cb.Account == nil || cb.Account.Provider != tc.targetProvider {
				t.Fatalf("unexpected account created: %+v", cb.Account)
			}
			if tc.usesPKCE && !VerifyPKCES256(gotVerifier, gotChallenge) {
				t.Fatalf("device poll code_verifier did not match start code_challenge")
			}

			// Replay of consumed state must fail with 400 invalid_request.
			recReplay := httptest.NewRecorder()
			h.ExchangeOAuth(recReplay, httptest.NewRequest(http.MethodPost, "/v1/account-pools/oauth/exchange", bytes.NewReader(pollBody)))
			if recReplay.Code != http.StatusBadRequest {
				t.Fatalf("replay status=%d body=%s, want 400", recReplay.Code, recReplay.Body.String())
			}

			// Confirm ResourceURL persisted in encrypted CredentialMaterial.
			if tc.wantResourceURL != "" {
				stored, ok := store.Get(cb.Account.ID)
				if !ok {
					t.Fatalf("stored account %s not found", cb.Account.ID)
				}
				mat, decErr := vault.Decrypt(stored.WorkspaceID, stored.ID, stored.Ciphertext)
				if decErr != nil {
					t.Fatalf("Decrypt: %v", decErr)
				}
				if mat.ResourceURL != tc.wantResourceURL {
					t.Fatalf("ResourceURL = %q, want %q", mat.ResourceURL, tc.wantResourceURL)
				}
				cfg := ResolveOAuthInferenceConfig(stored, mat)
				if cfg.BaseURL != "https://portal.qwen.ai/v1" {
					t.Fatalf("Qwen ResolveOAuthInferenceConfig BaseURL = %q, want https://portal.qwen.ai/v1", cfg.BaseURL)
				}
			}
		})
	}
}

func TestDeviceFlow_ExpiredDeniedAndCrossUserIsolation(t *testing.T) {
	allowInsecureLoopbackForTest.Store(true)
	t.Cleanup(func() { allowInsecureLoopbackForTest.Store(false) })

	for _, errCode := range []string{"expired_token", "access_denied"} {
		t.Run(errCode, func(t *testing.T) {
			var srv *httptest.Server
			srv = httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				w.Header().Set("Content-Type", "application/json")
				if r.URL.Path == "/device" {
					_ = json.NewEncoder(w).Encode(map[string]any{
						"device_code":      "dev-err",
						"user_code":        "ERR-0001",
						"verification_uri": srv.URL + "/verify",
						"expires_in":       600,
						"interval":         5,
					})
					return
				}
				w.WriteHeader(http.StatusBadRequest)
				_ = json.NewEncoder(w).Encode(map[string]any{"error": errCode})
			}))
			defer srv.Close()

			oauthMgr := NewOAuthManager(srv.Client())
			spec := BuiltinOAuthProviders()["xai-oauth"]
			spec.DeviceAuthURL = srv.URL + "/device"
			spec.TokenURL = srv.URL + "/token"
			oauthMgr.RegisterProvider(spec)

			mgr, err := NewManager(nil, nil, oauthMgr, nil)
			if err != nil {
				t.Fatalf("NewManager: %v", err)
			}
			alice := Caller{WorkspaceID: "ws-iso", UserID: "alice", IsAdmin: true}
			bob := Caller{WorkspaceID: "ws-iso", UserID: "bob"}
			activeCaller := alice
			h := NewHTTPHandler(mgr, func(_ *http.Request) (Caller, error) { return activeCaller, nil })

			start, err := mgr.StartOAuthAuthorizationWithContext(context.Background(), alice, OAuthStartRequest{
				Provider: "xai-oauth",
				Scope:    ScopePersonal,
			})
			if err != nil {
				t.Fatalf("StartOAuthAuthorizationWithContext: %v", err)
			}

			// Cross-user poll MUST fail with ErrForbidden and leave alice's state intact.
			activeCaller = bob
			bobBody, _ := json.Marshal(OAuthExchangeRequest{State: start.State})
			bobRec := httptest.NewRecorder()
			h.ExchangeOAuth(bobRec, httptest.NewRequest(http.MethodPost, "/v1/account-pools/oauth/exchange", bytes.NewReader(bobBody)))
			if bobRec.Code != http.StatusForbidden {
				t.Fatalf("cross-user poll status=%d body=%s, want 403", bobRec.Code, bobRec.Body.String())
			}

			// Alice receives distinct error code and pending state is deleted.
			activeCaller = alice
			aliceRec := httptest.NewRecorder()
			h.ExchangeOAuth(aliceRec, httptest.NewRequest(http.MethodPost, "/v1/account-pools/oauth/exchange", bytes.NewReader(bobBody)))
			wantCode := "oauth_" + errCode
			if aliceRec.Code != http.StatusBadRequest || !strings.Contains(aliceRec.Body.String(), wantCode) {
				t.Fatalf("poll(%s) status=%d body=%s, want 400 %s", errCode, aliceRec.Code, aliceRec.Body.String(), wantCode)
			}
			if mgr.OAuth().PendingCount() != 0 {
				t.Fatalf("expected pending state deleted after %s, got count=%d", errCode, mgr.OAuth().PendingCount())
			}
		})
	}
}

func TestDeviceFlow_CustomWorkspaceClientKeepsPKCE(t *testing.T) {
	mgr, err := NewManager(nil, nil, nil, nil)
	if err != nil {
		t.Fatalf("NewManager: %v", err)
	}
	admin := Caller{WorkspaceID: "ws-pkce", UserID: "admin", IsAdmin: true}

	for _, prov := range []string{"github-models", "xai-oauth"} {
		if _, err := mgr.SaveOAuthClientConfig(admin, OAuthClientConfigRequest{
			Provider:    prov,
			ClientID:    "custom-client-" + prov,
			RedirectURI: "https://app.example.com/oauth/cb",
		}); err != nil {
			t.Fatalf("SaveOAuthClientConfig(%s): %v", prov, err)
		}
		resp, err := mgr.StartOAuthAuthorizationWithContext(context.Background(), admin, OAuthStartRequest{
			Provider: prov,
			Scope:    ScopeWorkspacePool,
		})
		if err != nil {
			t.Fatalf("StartOAuthAuthorizationWithContext(%s): %v", prov, err)
		}
		if resp.Flow != "pkce" || !strings.Contains(resp.AuthorizationURL, "custom-client-"+prov) {
			t.Fatalf("expected PKCE browser flow for custom client on %s, got %+v", prov, resp)
		}
	}
}

func TestResolveOAuthInferenceConfigAndBaseURLAllowlist(t *testing.T) {
	t.Setenv("AGENTCC_XAI_CLIENT_VERSION", "1.2.3")

	allowInsecureLoopbackForTest.Store(false)

	tests := []struct {
		name        string
		acct        *Account
		creds       CredentialMaterial
		wantBase    string
		wantFormat  string
		wantBearer  bool
		wantHeaders map[string]string
	}{
		{
			name:       "anthropic",
			acct:       &Account{Provider: "anthropic", AuthType: AuthTypeOAuth2},
			wantBase:   "https://api.anthropic.com",
			wantFormat: "anthropic",
			wantBearer: true,
		},
		{
			name:       "google",
			acct:       &Account{Provider: "google", AuthType: AuthTypeOAuth2},
			wantBase:   "https://generativelanguage.googleapis.com",
			wantFormat: "gemini",
			wantBearer: true,
		},
		{
			name:       "openrouter",
			acct:       &Account{Provider: "openrouter", AuthType: AuthTypeOAuth2},
			wantBase:   "https://openrouter.ai/api/v1",
			wantFormat: "openai",
		},
		{
			name:       "xai",
			acct:       &Account{Provider: "xai", AuthType: AuthTypeOAuth2},
			wantBase:   "https://cli-chat-proxy.grok.com/v1",
			wantFormat: "openai",
			wantHeaders: map[string]string{
				"x-grok-client-version":    "1.2.3",
				"x-grok-client-identifier": "grok-shell",
				"User-Agent":               "xai-grok-workspace/1.2.3",
				"x-xai-token-auth":         "xai-grok-cli",
			},
		},
		{
			name:       "kimi",
			acct:       &Account{Provider: "kimi", AuthType: AuthTypeOAuth2},
			wantBase:   "https://api.kimi.com/coding/v1",
			wantFormat: "openai",
			wantHeaders: map[string]string{
				"x-msh-platform": "kimi_cli",
				"x-msh-version":  "1.0.0",
				"User-Agent":     "KimiCLI/1.0.0",
			},
		},
		{
			name:       "qwen-default",
			acct:       &Account{Provider: "qwen", AuthType: AuthTypeOAuth2},
			wantBase:   "https://portal.qwen.ai/v1",
			wantFormat: "openai",
		},
		{
			name:       "qwen-resource-url-root",
			acct:       &Account{Provider: "qwen", AuthType: AuthTypeOAuth2},
			creds:      CredentialMaterial{ResourceURL: "https://region.qwen.ai/"},
			wantBase:   "https://region.qwen.ai/v1",
			wantFormat: "openai",
		},
		{
			name:       "qwen-resource-url-unsafe-fallback",
			acct:       &Account{Provider: "qwen", AuthType: AuthTypeOAuth2},
			creds:      CredentialMaterial{ResourceURL: "http://169.254.169.254/latest"},
			wantBase:   "https://portal.qwen.ai/v1",
			wantFormat: "openai",
		},
		{
			name:       "github-models",
			acct:       &Account{Provider: "github-models", AuthType: AuthTypeOAuth2},
			wantBase:   "https://models.inference.ai.azure.com",
			wantFormat: "openai",
		},
		{
			name:       "devin",
			acct:       &Account{Provider: "devin", AuthType: AuthTypeOAuth2},
			wantBase:   "https://api.devin.ai/v1",
			wantFormat: "openai",
		},
		{
			name:       "meta",
			acct:       &Account{Provider: "meta", AuthType: AuthTypeOAuth2},
			wantBase:   "https://api.llama.com/v1",
			wantFormat: "openai",
		},
		{
			name:       "azure-valid-override",
			acct:       &Account{Provider: "azure", AuthType: AuthTypeOAuth2, BaseURL: "https://my-resource.openai.azure.com/openai/v1/"},
			wantBase:   "https://my-resource.openai.azure.com/openai/v1",
			wantFormat: "openai",
		},
		{
			name:       "azure-evil-override-ignored",
			acct:       &Account{Provider: "azure", AuthType: AuthTypeOAuth2, BaseURL: "https://evil.example.com/v1"},
			wantBase:   "",
			wantFormat: "openai",
		},
		{
			name:       "custom-valid-override",
			acct:       &Account{Provider: "custom", AuthType: AuthTypeOAuth2, BaseURL: "https://gateway.company.example/v1/"},
			wantBase:   "https://gateway.company.example/v1",
			wantFormat: "openai",
		},
		{
			name:       "custom-private-override-rejected",
			acct:       &Account{Provider: "custom", AuthType: AuthTypeOAuth2, BaseURL: "https://10.0.0.5/v1"},
			wantBase:   "",
			wantFormat: "openai",
		},
		{
			name:       "non-oauth-catalog-provider-defers-to-org-cache",
			acct:       &Account{Provider: "mistral", AuthType: AuthTypeOAuth2},
			wantBase:   "",
			wantFormat: "openai",
		},
	}

	for _, tc := range tests {
		t.Run(tc.name, func(t *testing.T) {
			got := ResolveOAuthInferenceConfig(tc.acct, tc.creds)
			if got.BaseURL != tc.wantBase || got.APIFormat != tc.wantFormat || got.OAuthBearer != tc.wantBearer {
				t.Fatalf("got %+v, want base=%q format=%q bearer=%v", got, tc.wantBase, tc.wantFormat, tc.wantBearer)
			}
			for k, wantV := range tc.wantHeaders {
				if got.Headers[k] != wantV {
					t.Fatalf("header %q = %q, want %q", k, got.Headers[k], wantV)
				}
			}
		})
	}

	if !IsGoogleOAuthAccount(&Account{Provider: "google", AuthType: AuthTypeOAuth2}) {
		t.Fatalf("expected IsGoogleOAuthAccount true for google oauth2")
	}
	if !IsGitHubCopilotOAuthAccount(&Account{Provider: "github-models", AuthType: AuthTypeOAuth2}, CredentialMaterial{}) {
		t.Fatalf("expected IsGitHubCopilotOAuthAccount true for github-models oauth2")
	}

	mgr, err := NewManager(nil, nil, nil, nil)
	if err != nil {
		t.Fatalf("NewManager: %v", err)
	}
	admin := Caller{WorkspaceID: "ws-base", UserID: "admin", IsAdmin: true}

	// Valid Azure and Custom OAuth base URLs are accepted.
	if _, err := mgr.CreateAccount(admin, CreateAccountRequest{
		Provider:         "azure",
		AuthType:         AuthTypeOAuth2,
		Scope:            ScopeWorkspacePool,
		OAuthAccessToken: "azure-tok",
		BaseURL:          "https://my-res.openai.azure.com/openai/v1",
	}); err != nil {
		t.Fatalf("azure valid base_url rejected: %v", err)
	}
	if _, err := mgr.CreateAccount(admin, CreateAccountRequest{
		Provider:         "custom",
		AuthType:         AuthTypeOAuth2,
		Scope:            ScopeWorkspacePool,
		OAuthAccessToken: "custom-tok",
		BaseURL:          "https://llm.example.com/v1",
	}); err != nil {
		t.Fatalf("custom valid base_url rejected: %v", err)
	}
	// Non-Azure built-in OAuth base_url and private/evil URLs stay rejected.
	for _, tc := range []struct {
		prov string
		url  string
	}{
		{"xai", "https://evil.example.com/v1"},
		{"azure", "https://evil.example.com/v1"},
		{"custom", "https://10.0.0.5/v1"},
		{"custom", "http://169.254.169.254/latest"},
	} {
		if _, err := mgr.CreateAccount(admin, CreateAccountRequest{
			Provider:         tc.prov,
			AuthType:         AuthTypeOAuth2,
			Scope:            ScopeWorkspacePool,
			OAuthAccessToken: "tok",
			BaseURL:          tc.url,
		}); !errors.Is(err, ErrInvalidInput) {
			t.Fatalf("CreateAccount(%s, %s) err=%v, want ErrInvalidInput", tc.prov, tc.url, err)
		}
	}

	// Kimi catalog includes kimi-for-coding out of the box.
	foundKimi := false
	for _, m := range DefaultModelsForProvider("kimi") {
		if m == "kimi-for-coding" {
			foundKimi = true
			break
		}
	}
	if !foundKimi {
		t.Fatalf("expected kimi-for-coding in DefaultModelsForProvider(kimi)")
	}
}

func TestDeviceFlow_ExpiredClockReturnsErrOAuthExpiredToken(t *testing.T) {
	allowInsecureLoopbackForTest.Store(true)
	t.Cleanup(func() { allowInsecureLoopbackForTest.Store(false) })

	var srv *httptest.Server
	srv = httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "application/json")
		_ = json.NewEncoder(w).Encode(map[string]any{
			"device_code":      "dev-exp",
			"user_code":        "EXP-1234",
			"verification_uri": srv.URL + "/verify",
			"expires_in":       60,
			"interval":         5,
		})
	}))
	defer srv.Close()

	now := time.Now()
	oauthMgr := NewOAuthManager(srv.Client())
	oauthMgr.now = func() time.Time { return now }
	spec := BuiltinOAuthProviders()["kimi-oauth"]
	spec.DeviceAuthURL = srv.URL + "/device"
	spec.TokenURL = srv.URL + "/token"
	oauthMgr.RegisterProvider(spec)

	alice := Caller{WorkspaceID: "ws-clock", UserID: "alice", IsAdmin: true}
	start, err := oauthMgr.StartAuthorizationWithContext(context.Background(), alice, OAuthStartRequest{
		Provider: "kimi-oauth",
		Scope:    ScopePersonal,
	})
	if err != nil {
		t.Fatalf("StartAuthorizationWithContext: %v", err)
	}
	now = now.Add(61 * time.Second)
	_, _, err = oauthMgr.ExchangeCallback(context.Background(), alice, OAuthExchangeRequest{State: start.State})
	if !errors.Is(err, ErrOAuthExpiredToken) {
		t.Fatalf("got err=%v, want ErrOAuthExpiredToken", err)
	}
}

func TestRehydrateAccount_PreservesBaseURLAndOAuthScopesAndValidatesAllowlist(t *testing.T) {
	allowInsecureLoopbackForTest.Store(false)
	vault, err := NewVault("0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef")
	if err != nil {
		t.Fatalf("NewVault: %v", err)
	}
	store, err := NewFileStore("")
	if err != nil {
		t.Fatalf("NewFileStore: %v", err)
	}
	mgr, err := NewManager(vault, store, nil, nil)
	if err != nil {
		t.Fatalf("NewManager: %v", err)
	}
	defer mgr.Stop()

	validCases := []struct {
		name        string
		payload     RehydrateAccountPayload
		wantBaseURL string
		wantScopes  []string
	}{
		{
			name: "custom-oidc-base-url",
			payload: RehydrateAccountPayload{
				ID:            "acct-custom",
				Provider:      "custom-oidc",
				Label:         "Custom OIDC",
				AuthType:      AuthTypeOAuth2,
				Scope:         ScopeWorkspacePool,
				OAuthProvider: "custom-oidc",
				BaseURL:       "  https://llm.example.com/v1/  ",
				Credentials:   CredentialMaterial{AccessToken: "tok-custom"},
			},
			wantBaseURL: "https://llm.example.com/v1",
		},
		{
			name: "azure-entra-base-url",
			payload: RehydrateAccountPayload{
				ID:            "acct-azure",
				Provider:      "azure-entra",
				Label:         "Azure Entra",
				AuthType:      AuthTypeOAuth2,
				Scope:         ScopeWorkspacePool,
				OAuthProvider: "azure-entra",
				BaseURL:       "https://my-resource.openai.azure.com/openai/v1/",
				Credentials:   CredentialMaterial{AccessToken: "tok-azure"},
			},
			wantBaseURL: "https://my-resource.openai.azure.com/openai/v1",
		},
		{
			name: "github-models-oauth-scopes",
			payload: RehydrateAccountPayload{
				ID:            "acct-gh",
				Provider:      "github-models",
				Label:         "GitHub",
				AuthType:      AuthTypeOAuth2,
				Scope:         ScopePersonal,
				OAuthProvider: "github-models",
				OAuthScopes:   []string{" read:user ", "", "models:read"},
				Credentials:   CredentialMaterial{AccessToken: "gho_tok"},
			},
			wantScopes: []string{"read:user", "models:read"},
		},
	}

	for _, tc := range validCases {
		t.Run(tc.name, func(t *testing.T) {
			if err := mgr.RehydrateAccount("ws-rehydrate", "alice", tc.payload); err != nil {
				t.Fatalf("RehydrateAccount(%s): %v", tc.name, err)
			}
			got, ok := store.Get(tc.payload.ID)
			if !ok {
				t.Fatalf("rehydrated account %s missing from store", tc.payload.ID)
			}
			if got.BaseURL != tc.wantBaseURL {
				t.Fatalf("BaseURL = %q, want %q", got.BaseURL, tc.wantBaseURL)
			}
			if len(got.OAuthScopes) != len(tc.wantScopes) {
				t.Fatalf("OAuthScopes = %v, want %v", got.OAuthScopes, tc.wantScopes)
			}
			for i, want := range tc.wantScopes {
				if got.OAuthScopes[i] != want {
					t.Fatalf("OAuthScopes[%d] = %q, want %q", i, got.OAuthScopes[i], want)
				}
			}
		})
	}

	badCases := []RehydrateAccountPayload{
		{
			ID:            "bad-xai",
			Provider:      "xai",
			AuthType:      AuthTypeOAuth2,
			OAuthProvider: "xai-oauth",
			BaseURL:       "https://evil.example.com/v1",
			Credentials:   CredentialMaterial{AccessToken: "tok"},
		},
		{
			ID:            "bad-azure",
			Provider:      "azure",
			AuthType:      AuthTypeOAuth2,
			OAuthProvider: "azure-entra",
			BaseURL:       "https://evil.example.com/v1",
			Credentials:   CredentialMaterial{AccessToken: "tok"},
		},
		{
			ID:            "bad-custom-metadata",
			Provider:      "custom-oidc",
			AuthType:      AuthTypeOAuth2,
			OAuthProvider: "custom-oidc",
			BaseURL:       "http://169.254.169.254/latest",
			Credentials:   CredentialMaterial{AccessToken: "tok"},
		},
		{
			ID:            "bad-length",
			Provider:      "custom-oidc",
			AuthType:      AuthTypeOAuth2,
			OAuthProvider: "custom-oidc",
			BaseURL:       "https://llm.example.com/" + strings.Repeat("a", maxBaseURLLength),
			Credentials:   CredentialMaterial{AccessToken: "tok"},
		},
	}
	for _, bad := range badCases {
		if err := mgr.RehydrateAccount("ws-rehydrate", "alice", bad); !errors.Is(err, ErrInvalidInput) {
			t.Fatalf("RehydrateAccount(%s) err = %v, want ErrInvalidInput", bad.ID, err)
		}
		if _, ok := store.Get(bad.ID); ok {
			t.Fatalf("rejected account %s should not be persisted", bad.ID)
		}
	}
}

func TestUpdatePendingState_DoesNotResurrectDeletedOrConsumedState(t *testing.T) {
	now := time.Now()
	alice := Caller{WorkspaceID: "ws-pending", UserID: "alice", IsAdmin: true}
	vault, err := NewVault("0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef")
	if err != nil {
		t.Fatalf("NewVault: %v", err)
	}

	makePending := func(state string, interval int) *oauthPendingState {
		return &oauthPendingState{
			State:       state,
			Flow:        "device_code",
			DeviceCode:  "dev-code-1",
			Interval:    interval,
			WorkspaceID: alice.WorkspaceID,
			OwnerUserID: alice.UserID,
			Provider:    "github-models",
			TargetProv:  "github-models",
			ExpiresAt:   now.Add(10 * time.Minute),
		}
	}

	t.Run("memory", func(t *testing.T) {
		oauthMgr := NewOAuthManager(nil)
		oauthMgr.now = func() time.Time { return now }
		p := makePending("state-mem", 5)
		if err := oauthMgr.savePendingState(alice, p, now); err != nil {
			t.Fatalf("savePendingState: %v", err)
		}
		p.Interval = 10
		if err := oauthMgr.updatePendingState(p); err != nil {
			t.Fatalf("updatePendingState(existing): %v", err)
		}
		if oauthMgr.pending["state-mem"].Interval != 10 {
			t.Fatalf("interval = %d, want 10", oauthMgr.pending["state-mem"].Interval)
		}
		oauthMgr.deletePendingState(alice, "state-mem", now)
		p.Interval = 15
		if err := oauthMgr.updatePendingState(p); err != nil {
			t.Fatalf("updatePendingState(deleted): %v", err)
		}
		if oauthMgr.PendingCount() != 0 {
			t.Fatalf("deleted memory state was resurrected: count=%d", oauthMgr.PendingCount())
		}
	})

	t.Run("filestore", func(t *testing.T) {
		store, err := NewFileStore(filepath.Join(t.TempDir(), "pool.json"))
		if err != nil {
			t.Fatalf("NewFileStore: %v", err)
		}
		oauthMgr := NewOAuthManager(nil)
		oauthMgr.now = func() time.Time { return now }
		oauthMgr.SetPendingStore(vault, store)
		p := makePending("state-file", 5)
		if err := oauthMgr.savePendingState(alice, p, now); err != nil {
			t.Fatalf("savePendingState: %v", err)
		}
		p.Interval = 10
		if err := oauthMgr.updatePendingState(p); err != nil {
			t.Fatalf("updatePendingState(existing): %v", err)
		}
		if _, found, err := store.PeekPendingOwned("state-file", alice.WorkspaceID, alice.UserID, now); err != nil || !found {
			t.Fatalf("PeekPendingOwned after update: found=%v err=%v", found, err)
		}
		if !oauthMgr.consumePendingIfPresent(alice, "state-file", now) {
			t.Fatalf("consumePendingIfPresent returned false, want true")
		}
		p.Interval = 15
		if err := oauthMgr.updatePendingState(p); err != nil {
			t.Fatalf("updatePendingState(consumed): %v", err)
		}
		if _, found, err := store.PeekPendingOwned("state-file", alice.WorkspaceID, alice.UserID, now); err != nil || found {
			t.Fatalf("consumed FileStore state was resurrected: found=%v err=%v", found, err)
		}
		updated, err := store.UpdatePendingIfExists(StoredPendingOAuth{State: "state-file", WorkspaceID: alice.WorkspaceID, OwnerUserID: alice.UserID, ExpiresAt: now.Add(time.Minute)})
		if err != nil || updated {
			t.Fatalf("UpdatePendingIfExists(consumed) = (%v, %v), want (false, nil)", updated, err)
		}
	})

	t.Run("redisstore", func(t *testing.T) {
		fake := newFakeRedisClient()
		store, err := NewRedisStore(fake, "test:pending:")
		if err != nil {
			t.Fatalf("NewRedisStore: %v", err)
		}
		oauthMgr := NewOAuthManager(nil)
		oauthMgr.now = func() time.Time { return now }
		oauthMgr.SetPendingStore(vault, store)
		p := makePending("state-redis", 5)
		if err := oauthMgr.savePendingState(alice, p, now); err != nil {
			t.Fatalf("savePendingState: %v", err)
		}
		beforeExpiry := fake.kv[store.pendingKey("state-redis")].expiry
		p.Interval = 10
		if err := oauthMgr.updatePendingState(p); err != nil {
			t.Fatalf("updatePendingState(existing): %v", err)
		}
		afterExpiry := fake.kv[store.pendingKey("state-redis")].expiry
		if !beforeExpiry.Equal(afterExpiry) {
			t.Fatalf("UpdatePendingIfExists changed TTL expiry from %v to %v", beforeExpiry, afterExpiry)
		}
		oauthMgr.deletePendingState(alice, "state-redis", now)
		p.Interval = 15
		if err := oauthMgr.updatePendingState(p); err != nil {
			t.Fatalf("updatePendingState(deleted): %v", err)
		}
		if _, exists := fake.kv[store.pendingKey("state-redis")]; exists {
			t.Fatalf("deleted RedisStore state was resurrected")
		}
		updated, err := store.UpdatePendingIfExists(StoredPendingOAuth{State: "state-redis", WorkspaceID: alice.WorkspaceID, OwnerUserID: alice.UserID, ExpiresAt: now.Add(time.Minute)})
		if err != nil || updated {
			t.Fatalf("UpdatePendingIfExists(deleted) = (%v, %v), want (false, nil)", updated, err)
		}
	})
}

func TestQwenResourceURLAllowlist(t *testing.T) {
	allowInsecureLoopbackForTest.Store(false)
	for _, valid := range []string{
		"https://dashscope.qwen.ai",
		"https://portal.qwen.ai/v1",
		"portal.qwen.ai",
		"portal.qwen.ai/v1",
		"https://dashscope-intl.aliyuncs.com/compatible-mode/v1",
		"https://dashscope-us.aliyuncs.com/compatible-mode/v1",
		"https://dashscope.aliyuncs.com/compatible-mode/v1",
		"https://qwen.ai.",
	} {
		if !isAllowedQwenResourceURL(valid) {
			t.Errorf("isAllowedQwenResourceURL(%q) = false, want true", valid)
		}
	}
	for _, invalid := range []string{
		"https://evil.example.com",
		"https://evilqwen.ai",
		"https://qwen.ai.evil.com",
		"https://evilaliyuncs.com",
		"https://attacker-bucket.oss-cn-hangzhou.aliyuncs.com/v1",
		"https://dashscope-evil.oss.aliyuncs.com/v1",
		"http://dashscope.qwen.ai",
		"http://169.254.169.254/latest",
	} {
		if isAllowedQwenResourceURL(invalid) {
			t.Errorf("isAllowedQwenResourceURL(%q) = true, want false", invalid)
		}
	}
	cfg := ResolveOAuthInferenceConfig(&Account{Provider: "qwen", AuthType: AuthTypeOAuth2}, CredentialMaterial{
		ResourceURL: "https://evil.example.com/v1",
	})
	if cfg.BaseURL != "https://portal.qwen.ai/v1" {
		t.Fatalf("ResolveOAuthInferenceConfig allowed evil Qwen resource_url: %q", cfg.BaseURL)
	}
	cfgOK := ResolveOAuthInferenceConfig(&Account{Provider: "qwen", AuthType: AuthTypeOAuth2}, CredentialMaterial{
		ResourceURL: "https://dashscope.qwen.ai/",
	})
	if cfgOK.BaseURL != "https://dashscope.qwen.ai/v1" {
		t.Fatalf("ResolveOAuthInferenceConfig BaseURL = %q, want https://dashscope.qwen.ai/v1", cfgOK.BaseURL)
	}
	cfgBare := ResolveOAuthInferenceConfig(&Account{Provider: "qwen", AuthType: AuthTypeOAuth2}, CredentialMaterial{
		ResourceURL: "portal.qwen.ai",
	})
	if cfgBare.BaseURL != "https://portal.qwen.ai/v1" {
		t.Fatalf("ResolveOAuthInferenceConfig(bare host) BaseURL = %q, want https://portal.qwen.ai/v1", cfgBare.BaseURL)
	}
}

func TestAzureEntraOAuthRequiresBaseURL(t *testing.T) {
	oauthMgr := NewOAuthManager(nil)
	alice := Caller{WorkspaceID: "ws-az", UserID: "alice", IsAdmin: true}
	_, err := oauthMgr.StartAuthorizationWithContext(context.Background(), alice, OAuthStartRequest{
		Provider:    "azure-entra",
		ClientID:    "entra-client-id",
		RedirectURI: "https://app.example.com/cb",
		Scope:       ScopeWorkspacePool,
	})
	if !errors.Is(err, ErrInvalidInput) {
		t.Fatalf("StartAuthorization(azure-entra without base_url) err=%v, want ErrInvalidInput", err)
	}
	start, err := oauthMgr.StartAuthorizationWithContext(context.Background(), alice, OAuthStartRequest{
		Provider:    "azure-entra",
		ClientID:    "entra-client-id",
		RedirectURI: "https://app.example.com/cb",
		BaseURL:     "https://my-resource.openai.azure.com/openai/v1",
		Scope:       ScopeWorkspacePool,
	})
	if err != nil || start == nil {
		t.Fatalf("StartAuthorization(azure-entra with base_url) = (%+v, %v), want success", start, err)
	}
}

func TestDeviceFlow_QuotaCheckedBeforeUpstreamCallAndCodeDoesNotConsumePending(t *testing.T) {
	allowInsecureLoopbackForTest.Store(true)
	t.Cleanup(func() { allowInsecureLoopbackForTest.Store(false) })

	var deviceCalls atomic.Int32
	var pollCalls atomic.Int32
	var srv *httptest.Server
	srv = httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "application/json")
		switch r.URL.Path {
		case "/device":
			deviceCalls.Add(1)
			_ = json.NewEncoder(w).Encode(map[string]any{
				"device_code":      "dev-quota-1",
				"user_code":        "QUOT-1234",
				"verification_uri": srv.URL + "/verify",
				"expires_in":       600,
				"interval":         5,
			})
		case "/token":
			if pollCalls.Add(1) == 1 {
				_ = json.NewEncoder(w).Encode(map[string]any{"error": "authorization_pending"})
				return
			}
			_ = json.NewEncoder(w).Encode(map[string]any{
				"access_token": "tok-after-code-poll",
				"token_type":   "bearer",
			})
		}
	}))
	defer srv.Close()

	vault, err := NewVault("0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef")
	if err != nil {
		t.Fatalf("NewVault: %v", err)
	}
	store, err := NewFileStore(filepath.Join(t.TempDir(), "pool.json"))
	if err != nil {
		t.Fatalf("NewFileStore: %v", err)
	}
	oauthMgr := NewOAuthManager(srv.Client())
	oauthMgr.maxPendingPerUser = 1
	oauthMgr.SetPendingStore(vault, store)
	spec := BuiltinOAuthProviders()["xai-oauth"]
	spec.DeviceAuthURL = srv.URL + "/device"
	spec.TokenURL = srv.URL + "/token"
	oauthMgr.RegisterProvider(spec)

	alice := Caller{WorkspaceID: "ws-q", UserID: "alice", IsAdmin: true}
	start, err := oauthMgr.StartAuthorizationWithContext(context.Background(), alice, OAuthStartRequest{
		Provider: "xai-oauth",
		Scope:    ScopePersonal,
	})
	if err != nil {
		t.Fatalf("first StartAuthorization: %v", err)
	}
	if deviceCalls.Load() != 1 {
		t.Fatalf("deviceCalls = %d, want 1", deviceCalls.Load())
	}

	// Second start must hit quota BEFORE calling the upstream device endpoint.
	if _, err := oauthMgr.StartAuthorizationWithContext(context.Background(), alice, OAuthStartRequest{
		Provider: "xai-oauth",
		Scope:    ScopePersonal,
	}); !errors.Is(err, ErrQuotaExceeded) {
		t.Fatalf("second StartAuthorization err=%v, want ErrQuotaExceeded", err)
	}
	if deviceCalls.Load() != 1 {
		t.Fatalf("quota check did not run before upstream call: deviceCalls = %d, want 1", deviceCalls.Load())
	}

	// Polling with an unexpected non-empty code must NOT destructively consume the device_code state.
	_, _, err = oauthMgr.ConsumeAndExchange(context.Background(), alice, start.State, "unexpected-code")
	if !errors.Is(err, ErrOAuthAuthorizationPending) {
		t.Fatalf("first poll with code err=%v, want ErrOAuthAuthorizationPending", err)
	}
	// Next poll must still succeed because the pending state stayed intact.
	_, mat, err := oauthMgr.ConsumeAndExchange(context.Background(), alice, start.State, "")
	if err != nil || mat.AccessToken != "tok-after-code-poll" {
		t.Fatalf("second poll after code poll = (%+v, %v), want tok-after-code-poll", mat, err)
	}
}
