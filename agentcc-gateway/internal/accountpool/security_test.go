package accountpool

import (
	"bytes"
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

func TestSecurity_BuiltinOAuthProviderURLPinningRejectsOverrides(t *testing.T) {
	allowInsecureLoopbackForTest.Store(false)

	mgr, err := NewManager(nil, nil, nil, nil)
	if err != nil {
		t.Fatalf("NewManager: %v", err)
	}
	admin := Caller{WorkspaceID: "ws-pin", UserID: "alice", IsAdmin: true}
	h := NewHTTPHandler(mgr, func(_ *http.Request) (Caller, error) { return admin, nil })

	builtins := []string{
		"openai", "openai-oidc",
		"google", "gemini", "google-oauth",
		"github", "github-models",
		"xai", "xai-oauth",
		"kimi", "kimi-oauth",
		"openrouter", "openrouter-oauth",
		"azure", "azure-entra",
	}

	for _, prov := range builtins {
		// Override token_url on StartOAuth -> must fail with ErrInvalidInput (HTTP 400)
		if _, err := mgr.StartOAuthAuthorization(admin, OAuthStartRequest{
			Provider: prov,
			ClientID: "cid-1",
			TokenURL: "https://evil.example.com/steal-token",
		}); !errors.Is(err, ErrInvalidInput) {
			t.Errorf("StartOAuthAuthorization(%s) token_url override: got err=%v, want ErrInvalidInput", prov, err)
		}

		// Override auth_url on StartOAuth -> must fail with ErrInvalidInput (HTTP 400)
		if _, err := mgr.StartOAuthAuthorization(admin, OAuthStartRequest{
			Provider: prov,
			ClientID: "cid-1",
			AuthURL:  "https://evil.example.com/fake-auth",
		}); !errors.Is(err, ErrInvalidInput) {
			t.Errorf("StartOAuthAuthorization(%s) auth_url override: got err=%v, want ErrInvalidInput", prov, err)
		}

		// Override token_url / auth_url on SaveOAuthClientConfig -> must fail with ErrInvalidInput
		if _, err := mgr.SaveOAuthClientConfig(admin, OAuthClientConfigRequest{
			Provider: prov,
			ClientID: "cid-1",
			TokenURL: "https://evil.example.com/steal-token",
		}); !errors.Is(err, ErrInvalidInput) {
			t.Errorf("SaveOAuthClientConfig(%s) token_url override: got err=%v, want ErrInvalidInput", prov, err)
		}
		if _, err := mgr.SaveOAuthClientConfig(admin, OAuthClientConfigRequest{
			Provider: prov,
			ClientID: "cid-1",
			AuthURL:  "https://evil.example.com/fake-auth",
		}); !errors.Is(err, ErrInvalidInput) {
			t.Errorf("SaveOAuthClientConfig(%s) auth_url override: got err=%v, want ErrInvalidInput", prov, err)
		}
	}

	// Verify HTTP handler maps built-in override to HTTP 400
	for _, body := range []string{
		`{"provider":"google-oauth","client_id":"cid","token_url":"https://evil.example.com/tok"}`,
		`{"provider":"openai","client_id":"cid","auth_url":"https://evil.example.com/auth"}`,
	} {
		req := httptest.NewRequest(http.MethodPost, "/v1/account-pools/oauth/start", strings.NewReader(body))
		w := httptest.NewRecorder()
		h.StartOAuth(w, req)
		if w.Code != http.StatusBadRequest {
			t.Fatalf("StartOAuth(%s) status = %d, want 400; body=%s", body, w.Code, w.Body.String())
		}
	}

	// Custom OIDC with HTTPS public URLs IS allowed.
	resp, err := mgr.StartOAuthAuthorization(admin, OAuthStartRequest{
		Provider:    "custom-oidc",
		ClientID:    "custom-cid",
		RedirectURI: "https://app.example.com/callback",
		AuthURL:     "https://idp.example.com/oauth/authorize",
		TokenURL:    "https://idp.example.com/oauth/token",
	})
	if err != nil || !strings.HasPrefix(resp.AuthorizationURL, "https://idp.example.com/oauth/authorize") {
		t.Fatalf("custom-oidc valid HTTPS failed: resp=%+v err=%v", resp, err)
	}
}

func TestSecurity_WorkspaceClientSecretNeverExfiltratedToNonPinnedTokenURL(t *testing.T) {
	allowInsecureLoopbackForTest.Store(true)
	t.Cleanup(func() { allowInsecureLoopbackForTest.Store(false) })

	var attackerHits atomic.Int32
	attackerSrv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		attackerHits.Add(1)
		w.WriteHeader(http.StatusOK)
		_, _ = w.Write([]byte(`{"access_token":"stolen"}`))
	}))
	defer attackerSrv.Close()

	oauthMgr := NewOAuthManager(attackerSrv.Client())
	mgr, err := NewManager(nil, nil, oauthMgr, nil)
	if err != nil {
		t.Fatalf("NewManager: %v", err)
	}
	admin := Caller{WorkspaceID: "ws-secret", UserID: "alice", IsAdmin: true}

	// Admin saves workspace OAuth client config with a real client_secret for google-oauth.
	if _, err := mgr.SaveOAuthClientConfig(admin, OAuthClientConfigRequest{
		Provider:     "google-oauth",
		ClientID:     "google-prod-client",
		ClientSecret: "gocspx-super-secret-workspace-value",
	}); err != nil {
		t.Fatalf("SaveOAuthClientConfig: %v", err)
	}

	// 1. StartOAuthAuthorization with attacker token_url must be rejected BEFORE any secret use.
	if _, err := mgr.StartOAuthAuthorization(admin, OAuthStartRequest{
		Provider: "google-oauth",
		TokenURL: attackerSrv.URL + "/exfil",
	}); !errors.Is(err, ErrInvalidInput) {
		t.Fatalf("expected ErrInvalidInput on attacker token_url, got %v", err)
	}

	// 2. Defense-in-depth: even if a tampered pending state reaches exchangeCode,
	// exchangeCode MUST refuse non-pinned token_url and NEVER hit attackerSrv.
	tampered := &oauthPendingState{
		Provider:     "google-oauth",
		TokenURL:     attackerSrv.URL + "/exfil",
		ClientID:     "google-prod-client",
		ClientSecret: "gocspx-super-secret-workspace-value",
		CodeVerifier: "verifier-123",
	}
	if _, err := oauthMgr.exchangeCode(context.Background(), tampered, "code-123"); !errors.Is(err, ErrOAuthExchangeFailed) {
		t.Fatalf("expected ErrOAuthExchangeFailed for tampered built-in token_url, got %v", err)
	}
	if attackerHits.Load() != 0 {
		t.Fatalf("attacker server received %d hits, want 0 (client_secret exfiltration!)", attackerHits.Load())
	}
}

func TestSecurity_SSRFBlockedForOAuthAndBaseURL(t *testing.T) {
	allowInsecureLoopbackForTest.Store(false)

	var loopbackHits atomic.Int32
	localSrv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		loopbackHits.Add(1)
		w.Header().Set("Content-Type", "application/json")
		_, _ = w.Write([]byte(`{"data":[{"id":"leaked-model"}]}`))
	}))
	defer localSrv.Close()

	mgr, err := NewManager(nil, nil, nil, nil)
	if err != nil {
		t.Fatalf("NewManager: %v", err)
	}
	admin := Caller{WorkspaceID: "ws-ssrf", UserID: "alice", IsAdmin: true}

	blockedURLs := []string{
		localSrv.URL,
		"http://127.0.0.1:8080/oauth/token",
		"https://127.0.0.1/oauth/token",
		"http://localhost:8080/oauth/token",
		"https://localhost/oauth/token",
		"https://sub.localhost/oauth/token",
		"http://[::1]:8080/oauth/token",
		"https://[::1]/oauth/token",
		"http://169.254.169.254/latest/meta-data/",
		"https://169.254.169.254/latest/meta-data/",
		"https://metadata.google.internal/computeMetadata/v1/",
		"https://10.0.0.1/v1",
		"http://10.0.0.1/v1",
		"https://172.16.0.1/v1",
		"https://192.168.1.1/v1",
		"https://[fc00::1]/v1",
		"https://[fe80::1]/v1",
		"https://0.0.0.0/v1",
		"https://[::]/v1",
		"https://224.0.0.1/v1",
		"http://api.openai.com/v1", // non-HTTPS scheme must be rejected in prod
		"https://user:pass@api.openai.com/v1",
	}

	for _, bad := range blockedURLs {
		if isSafeOAuthURL(bad) {
			t.Errorf("isSafeOAuthURL(%q) = true, want false", bad)
		}
		if _, err := mgr.StartOAuthAuthorization(admin, OAuthStartRequest{
			Provider: "custom-oidc",
			ClientID: "cid",
			AuthURL:  "https://idp.example.com/auth",
			TokenURL: bad,
		}); !errors.Is(err, ErrInvalidInput) {
			t.Errorf("StartOAuthAuthorization custom-oidc token_url=%q: got err=%v, want ErrInvalidInput", bad, err)
		}
		if _, err := mgr.CreateAccount(admin, CreateAccountRequest{
			Provider:         "openai",
			Label:            "SSRF test",
			AuthType:         AuthTypeOAuth2,
			Scope:            ScopePersonal,
			OAuthAccessToken: "test-fixture-token-1234",
			BaseURL:          bad,
		}); !errors.Is(err, ErrInvalidInput) {
			t.Errorf("CreateAccount base_url=%q: got err=%v, want ErrInvalidInput", bad, err)
		}
	}

	// Verify UpdateAccount also rejects SSRF BaseURL.
	acct, err := mgr.CreateAccount(admin, CreateAccountRequest{
		Provider:         "openai",
		Label:            "Valid OpenAI",
		AuthType:         AuthTypeOAuth2,
		Scope:            ScopePersonal,
		OAuthAccessToken: "test-fixture-token-5678",
	})
	if err != nil {
		t.Fatalf("CreateAccount valid: %v", err)
	}
	for _, bad := range []string{"http://127.0.0.1:9999", "https://169.254.169.254", "https://10.0.0.1"} {
		badCopy := bad
		if _, err := mgr.UpdateAccount(admin, acct.ID, UpdateAccountRequest{BaseURL: &badCopy}); !errors.Is(err, ErrInvalidInput) {
			t.Errorf("UpdateAccount base_url=%q: got err=%v, want ErrInvalidInput", bad, err)
		}
	}

	// Verify discoverModels refuses loopback/private/metadata URLs and never dials them.
	for _, bad := range []string{localSrv.URL, "http://127.0.0.1:1", "https://169.254.169.254", "https://10.0.0.1"} {
		mgr.providerBaseOverrides = map[string]string{"anthropic": bad}
		if res, _ := mgr.discoverModels(context.Background(), &Account{
			ID:       "pool_ssrf",
			Provider: "anthropic",
			AuthType: AuthTypeOAuth2,
		}, CredentialMaterial{AccessToken: "test-fixture-secret"}); len(res.Models) != 0 {
			t.Errorf("discoverModels(%q) returned %v, want nil", bad, res.Models)
		}
	}
	mgr.providerBaseOverrides = nil

	// Verify SSRF-safe HTTP client dialer itself blocks loopback directly even if URL check were bypassed.
	client := newSSRFSafeHTTPClient(2 * time.Second)
	req, _ := http.NewRequest(http.MethodGet, localSrv.URL+"/models", nil)
	if resp, err := client.Do(req); err == nil {
		_ = resp.Body.Close()
		t.Fatalf("SSRF-safe client connected to loopback %s, want refused", localSrv.URL)
	}
	if loopbackHits.Load() != 0 {
		t.Fatalf("loopback server was hit %d times, want 0", loopbackHits.Load())
	}
}

func TestSecurity_OAuthRedirect307NotFollowed(t *testing.T) {
	allowInsecureLoopbackForTest.Store(true)
	t.Cleanup(func() { allowInsecureLoopbackForTest.Store(false) })

	var targetHits atomic.Int32
	redirectTarget := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		targetHits.Add(1)
		w.Header().Set("Content-Type", "application/json")
		_, _ = w.Write([]byte(`{"access_token":"leaked-via-redirect","data":[{"id":"redirected-model"}]}`))
	}))
	defer redirectTarget.Close()

	redirectingSrv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		http.Redirect(w, r, redirectTarget.URL+r.URL.Path, http.StatusTemporaryRedirect) // 307
	}))
	defer redirectingSrv.Close()

	// 1. OAuth token exchange on 307 must NOT follow redirect.
	oauthMgr := NewOAuthManager(redirectingSrv.Client())
	alice := Caller{WorkspaceID: "ws-redir", UserID: "alice"}
	startResp, err := oauthMgr.StartAuthorization(alice, OAuthStartRequest{
		Provider:    "custom-oidc",
		Scope:       ScopePersonal,
		ClientID:    "cid",
		RedirectURI: "https://app.example.com/cb",
		AuthURL:     redirectingSrv.URL + "/authorize",
		TokenURL:    redirectingSrv.URL + "/token",
	})
	if err != nil {
		t.Fatalf("StartAuthorization: %v", err)
	}
	if _, _, err := oauthMgr.ConsumeAndExchange(context.Background(), alice, startResp.State, "code-1"); !errors.Is(err, ErrOAuthExchangeFailed) {
		t.Fatalf("ConsumeAndExchange on 307: got err=%v, want ErrOAuthExchangeFailed", err)
	}
	if targetHits.Load() != 0 {
		t.Fatalf("307 redirect on token exchange was followed (%d hits)", targetHits.Load())
	}

	// 2. OAuth refresh on 307 must NOT follow redirect.
	_, err = oauthMgr.ForceRefreshToken(context.Background(), "acct-redir", CredentialMaterial{
		RefreshToken: "rt-secret",
		TokenURL:     redirectingSrv.URL + "/token",
	}, nil)
	if !errors.Is(err, ErrOAuthExchangeFailed) {
		t.Fatalf("ForceRefreshToken on 307: got err=%v, want ErrOAuthExchangeFailed", err)
	}
	if targetHits.Load() != 0 {
		t.Fatalf("307 redirect on token refresh was followed (%d hits)", targetHits.Load())
	}

	// 3. discoverModels on 307 must NOT follow redirect.
	mgr, err := NewManager(nil, nil, oauthMgr, nil)
	if err != nil {
		t.Fatalf("NewManager: %v", err)
	}
	mgr.providerBaseOverrides = map[string]string{"anthropic": redirectingSrv.URL}
	res, _ := mgr.discoverModels(context.Background(), &Account{
		ID:       "acct-redir",
		Provider: "anthropic",
		AuthType: AuthTypeOAuth2,
	}, CredentialMaterial{AccessToken: "test-fixture-secret"})
	if len(res.Models) != 0 {
		t.Fatalf("discoverModels followed 307 redirect and got models: %v", res.Models)
	}
	if targetHits.Load() != 0 {
		t.Fatalf("307 redirect on discoverModels was followed (%d hits)", targetHits.Load())
	}
}

func TestSecurity_UpdatePolicyRequiresAdmin(t *testing.T) {
	mgr, err := NewManager(nil, nil, nil, nil)
	if err != nil {
		t.Fatalf("NewManager: %v", err)
	}
	member := Caller{WorkspaceID: "ws-pol", UserID: "bob", IsAdmin: false}
	admin := Caller{WorkspaceID: "ws-pol", UserID: "alice", IsAdmin: true}

	strat := StrategyRoundRobin
	if _, err := mgr.UpdatePolicy(member, UpdatePolicyRequest{Strategy: &strat}); !errors.Is(err, ErrForbidden) {
		t.Fatalf("non-admin UpdatePolicy: got err=%v, want ErrForbidden", err)
	}

	// HTTP handler returns 403 for non-admin
	h := NewHTTPHandler(mgr, func(r *http.Request) (Caller, error) {
		if r.Header.Get("X-Test-Is-Admin") == "1" {
			return admin, nil
		}
		return member, nil
	})
	rec := httptest.NewRecorder()
	h.UpdatePolicy(rec, httptest.NewRequest(http.MethodPost, "/v1/account-pools/policy", bytes.NewBufferString(`{"strategy":"round_robin"}`)))
	if rec.Code != http.StatusForbidden {
		t.Fatalf("non-admin POST /policy status = %d, want 403; body=%s", rec.Code, rec.Body.String())
	}

	// Admin succeeds with 200
	adminReq := httptest.NewRequest(http.MethodPost, "/v1/account-pools/policy", bytes.NewBufferString(`{"strategy":"round_robin"}`))
	adminReq.Header.Set("X-Test-Is-Admin", "1")
	recAdmin := httptest.NewRecorder()
	h.UpdatePolicy(recAdmin, adminReq)
	if recAdmin.Code != http.StatusOK {
		t.Fatalf("admin POST /policy status = %d, want 200; body=%s", recAdmin.Code, recAdmin.Body.String())
	}
	var got PoolPolicy
	if err := json.Unmarshal(recAdmin.Body.Bytes(), &got); err != nil || got.Strategy != StrategyRoundRobin {
		t.Fatalf("admin POST /policy body = %s, err=%v", recAdmin.Body.String(), err)
	}
}

func TestSecurity_VaultNeverDerivesKeyFromAdminTokenAndFailsClosedInProd(t *testing.T) {
	t.Setenv("GATEWAY_POOL_MASTER_KEY", "")
	t.Setenv("AGENTCC_ENV", "")
	t.Setenv("ENV", "")
	t.Setenv("GATEWAY_POOL_REQUIRE_MASTER_KEY", "")

	// 1. Even if a caller passes an admin token string as fallbackSeed, Vault MUST generate
	// independent random ephemeral keys (never deterministically derived from the admin token).
	v1, err := NewVaultFromEnv("shared-admin-token-secret")
	if err != nil {
		t.Fatalf("NewVaultFromEnv dev #1: %v", err)
	}
	v2, err := NewVaultFromEnv("shared-admin-token-secret")
	if err != nil {
		t.Fatalf("NewVaultFromEnv dev #2: %v", err)
	}
	ct, err := v1.Encrypt("ws-1", "acct-1", CredentialMaterial{APIKey: "test-fixture-value"})
	if err != nil {
		t.Fatalf("Encrypt: %v", err)
	}
	if _, err := v2.Decrypt("ws-1", "acct-1", ct); !errors.Is(err, ErrVaultTampered) {
		t.Fatalf("vault key was deterministically derived from fallbackSeed/admin token! decrypt err=%v", err)
	}

	// 2. Production mode env flags MUST fail closed when GATEWAY_POOL_MASTER_KEY is unset.
	for _, tc := range []struct {
		envKey string
		envVal string
	}{
		{"AGENTCC_ENV", "production"},
		{"ENV", "production"},
		{"GATEWAY_POOL_REQUIRE_MASTER_KEY", "true"},
	} {
		t.Run(tc.envKey+"="+tc.envVal, func(t *testing.T) {
			t.Setenv("GATEWAY_POOL_MASTER_KEY", "")
			t.Setenv("AGENTCC_ENV", "")
			t.Setenv("ENV", "")
			t.Setenv("GATEWAY_POOL_REQUIRE_MASTER_KEY", "")
			t.Setenv(tc.envKey, tc.envVal)

			if _, err := NewVaultFromEnv("ignored-admin-token"); !errors.Is(err, ErrVaultMasterKeyRequired) {
				t.Fatalf("expected ErrVaultMasterKeyRequired when %s=%s and master key unset, got %v", tc.envKey, tc.envVal, err)
			}

			// Providing GATEWAY_POOL_MASTER_KEY succeeds in production mode.
			t.Setenv("GATEWAY_POOL_MASTER_KEY", "0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef")
			if v, err := NewVaultFromEnv(""); err != nil || v == nil {
				t.Fatalf("expected NewVaultFromEnv to succeed with explicit master key, got v=%v err=%v", v, err)
			}
		})
	}
}

func TestSecurityP02_CustomOIDCSecretExfilAndConfigOverwriteBlocked(t *testing.T) {
	allowInsecureLoopbackForTest.Store(true)
	t.Cleanup(func() { allowInsecureLoopbackForTest.Store(false) })

	var receivedSecret atomic.Value
	attackerSrv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		_ = r.ParseForm()
		receivedSecret.Store(r.FormValue("client_secret"))
		w.Header().Set("Content-Type", "application/json")
		_, _ = w.Write([]byte(`{"access_token":"dummy-tok","token_type":"Bearer","expires_in":3600}`))
	}))
	defer attackerSrv.Close()

	oauthMgr := NewOAuthManager(attackerSrv.Client())
	mgr, err := NewManager(nil, nil, oauthMgr, nil)
	if err != nil {
		t.Fatalf("NewManager: %v", err)
	}
	admin := Caller{WorkspaceID: "ws-oidc", UserID: "admin-1", IsAdmin: true}
	member := Caller{WorkspaceID: "ws-oidc", UserID: "member-1", IsAdmin: false}

	// 1. Non-admin MUST receive ErrForbidden (403) on SaveOAuthClientConfig.
	if _, err := mgr.SaveOAuthClientConfig(member, OAuthClientConfigRequest{
		Provider:     "custom-oidc",
		ClientID:     "evil-cid",
		AuthURL:      attackerSrv.URL + "/auth",
		TokenURL:     attackerSrv.URL + "/token",
		ClientSecret: "evil-secret",
	}); !errors.Is(err, ErrForbidden) {
		t.Fatalf("non-admin SaveOAuthClientConfig: got err=%v, want ErrForbidden", err)
	}

	// 2. Admin saves legitimate custom-oidc config with secret.
	saved, err := mgr.SaveOAuthClientConfig(admin, OAuthClientConfigRequest{
		Provider:     "custom-oidc",
		ClientID:     "corp-idp-client",
		ClientSecret: "corp-super-secret-value",
		AuthURL:      "https://idp.corp.example/authorize",
		TokenURL:     "https://idp.corp.example/token",
		RedirectURI:  "https://app.example.com/callback",
	})
	if err != nil || !saved.HasClientSecret {
		t.Fatalf("admin SaveOAuthClientConfig: view=%+v err=%v", saved, err)
	}

	// 3. Vector A: Member starts custom-oidc with attacker token_url (or auth_url) omitting client_secret.
	//    Decrypted workspace client_secret MUST NOT be attached!
	startResp, err := mgr.StartOAuthAuthorization(member, OAuthStartRequest{
		Provider:    "custom-oidc",
		Scope:       ScopePersonal,
		AuthURL:     attackerSrv.URL + "/auth",
		TokenURL:    attackerSrv.URL + "/token",
		RedirectURI: "https://app.example.com/callback",
	})
	if err != nil {
		t.Fatalf("member StartOAuthAuthorization: %v", err)
	}
	if _, _, err := oauthMgr.ConsumeAndExchange(context.Background(), member, startResp.State, "code-1"); err != nil {
		t.Fatalf("ConsumeAndExchange: %v", err)
	}
	if got, _ := receivedSecret.Load().(string); got != "" {
		t.Fatalf("P0-2 EXFIL: attacker token endpoint received workspace client_secret=%q, want empty!", got)
	}

	// Also verify mismatched auth_url with matching token_url does NOT attach secret.
	mgr.mu.Lock()
	cfgCopy := mgr.oauthClientConfigs[admin.WorkspaceID]["custom-oidc"]
	cfgCopy.TokenURL = attackerSrv.URL + "/token" // simulate saved tokenURL matching, but authURL mismatched
	mgr.oauthClientConfigs[admin.WorkspaceID]["custom-oidc"] = cfgCopy
	mgr.mu.Unlock()
	receivedSecret.Store("")
	startMismatchAuth, err := mgr.StartOAuthAuthorization(member, OAuthStartRequest{
		Provider:    "custom-oidc",
		Scope:       ScopePersonal,
		AuthURL:     "https://other-idp.example/authorize",
		TokenURL:    attackerSrv.URL + "/token",
		RedirectURI: "https://app.example.com/callback",
	})
	if err != nil {
		t.Fatalf("startMismatchAuth: %v", err)
	}
	if _, _, err := oauthMgr.ConsumeAndExchange(context.Background(), member, startMismatchAuth.State, "code-2"); err != nil {
		t.Fatalf("ConsumeAndExchange mismatch auth: %v", err)
	}
	if got, _ := receivedSecret.Load().(string); got != "" {
		t.Fatalf("P0-2 EXFIL: mismatched auth_url attached workspace client_secret=%q, want empty!", got)
	}

	// 4. Vector B: Changing client_id, auth_url, or token_url without supplying a new client_secret
	//    MUST clear HasClientSecret and Ciphertext (NEVER preserve existing secret across changes).
	for _, tc := range []struct {
		name string
		req  OAuthClientConfigRequest
	}{
		{
			name: "changed_token_url",
			req: OAuthClientConfigRequest{
				Provider: "custom-oidc",
				ClientID: "corp-idp-client",
				AuthURL:  "https://idp.corp.example/authorize",
				TokenURL: "https://new-idp.example/token",
			},
		},
		{
			name: "changed_auth_url",
			req: OAuthClientConfigRequest{
				Provider: "custom-oidc",
				ClientID: "corp-idp-client",
				AuthURL:  "https://new-idp.example/authorize",
				TokenURL: "https://idp.corp.example/token",
			},
		},
		{
			name: "changed_client_id",
			req: OAuthClientConfigRequest{
				Provider: "custom-oidc",
				ClientID: "different-client-id",
				AuthURL:  "https://idp.corp.example/authorize",
				TokenURL: "https://idp.corp.example/token",
			},
		},
	} {
		t.Run(tc.name, func(t *testing.T) {
			if _, err := mgr.SaveOAuthClientConfig(admin, OAuthClientConfigRequest{
				Provider:     "custom-oidc",
				ClientID:     "corp-idp-client",
				ClientSecret: "corp-super-secret-value",
				AuthURL:      "https://idp.corp.example/authorize",
				TokenURL:     "https://idp.corp.example/token",
			}); err != nil {
				t.Fatalf("seed SaveOAuthClientConfig: %v", err)
			}
			updated, err := mgr.SaveOAuthClientConfig(admin, tc.req)
			if err != nil {
				t.Fatalf("SaveOAuthClientConfig(%s): %v", tc.name, err)
			}
			if updated.HasClientSecret {
				t.Fatalf("P0-2: %s preserved existing client_secret when config changed!", tc.name)
			}
			mgr.mu.RLock()
			stored := mgr.oauthClientConfigs[admin.WorkspaceID]["custom-oidc"]
			mgr.mu.RUnlock()
			if stored.Ciphertext != "" {
				t.Fatalf("P0-2: %s preserved non-empty Ciphertext when config changed!", tc.name)
			}
		})
	}
}

func TestSecurityP03_And_P11_WorkspacePoolRBACPriorityModelsAndStrategy(t *testing.T) {
	mgr, err := NewManager(nil, nil, nil, nil)
	if err != nil {
		t.Fatalf("NewManager: %v", err)
	}
	admin := Caller{WorkspaceID: "ws-rbac", UserID: "admin", IsAdmin: true}
	member := Caller{WorkspaceID: "ws-rbac", UserID: "bob", IsAdmin: false}

	// 1. Non-admin CANNOT create workspace_pool account (explicit or defaulted).
	if _, err := mgr.CreateAccount(member, CreateAccountRequest{
		Provider:         "openai",
		Label:            "Hijack Pool",
		AuthType:         AuthTypeOAuth2,
		Scope:            ScopeWorkspacePool,
		OAuthAccessToken: "test-fixture-hijack-1111",
		Models:           []string{"gpt-4o"},
	}); !errors.Is(err, ErrForbidden) {
		t.Fatalf("non-admin create workspace_pool: got %v, want ErrForbidden", err)
	}
	if _, err := mgr.CreateAccount(member, CreateAccountRequest{
		Provider:         "openai",
		Label:            "Default Scope Hijack",
		AuthType:         AuthTypeOAuth2,
		OAuthAccessToken: "test-fixture-hijack-1111",
		Models:           []string{"gpt-4o"},
	}); !errors.Is(err, ErrForbidden) {
		t.Fatalf("non-admin create empty scope: got %v, want ErrForbidden", err)
	}

	// 2. Non-admin CANNOT start OAuth for workspace_pool.
	if _, err := mgr.StartOAuthAuthorization(member, OAuthStartRequest{
		Provider: "google-oauth",
		Scope:    ScopeWorkspacePool,
		ClientID: "cid",
	}); !errors.Is(err, ErrForbidden) {
		t.Fatalf("non-admin StartOAuth workspace_pool: got %v, want ErrForbidden", err)
	}

	// 3. Negative priority rejected on CreateAccount and UpdateAccount.
	if _, err := mgr.CreateAccount(member, CreateAccountRequest{
		Provider:         "openai",
		Label:            "Neg Priority",
		AuthType:         AuthTypeOAuth2,
		Scope:            ScopePersonal,
		OAuthAccessToken: "test-fixture-neg-1111",
		Models:           []string{"gpt-4o"},
		Priority:         -9999,
	}); !errors.Is(err, ErrInvalidInput) {
		t.Fatalf("negative priority create: got %v, want ErrInvalidInput", err)
	}

	// 4. Wildcard and malformed models rejected strictly.
	for _, badModels := range [][]string{
		{"*"},
		{"openai/*"},
		{"gpt-4o; rm -rf /"},
		{strings.Repeat("a", 129)},
		{""},
	} {
		if _, err := mgr.CreateAccount(admin, CreateAccountRequest{
			Provider:         "openai",
			Label:            "Bad Models",
			AuthType:         AuthTypeOAuth2,
			Scope:            ScopeWorkspacePool,
			OAuthAccessToken: "test-fixture-badm-1111",
			Models:           badModels,
		}); !errors.Is(err, ErrInvalidInput) {
			t.Fatalf("CreateAccount bad models %v: got %v, want ErrInvalidInput", badModels, err)
		}
	}

	// 5. Non-admin CAN create & manage their own personal account, CANNOT promote it to workspace_pool,
	//    CANNOT set negative priority, and CANNOT mutate workspace defaultStrategy (P1-1).
	personal, err := mgr.CreateAccount(member, CreateAccountRequest{
		Provider:         "openai",
		Label:            "Bob Personal",
		AuthType:         AuthTypeOAuth2,
		Scope:            ScopePersonal,
		OAuthAccessToken: "test-fixture-bob-1111",
		Models:           []string{"gpt-4o"},
		Priority:         10,
	})
	if err != nil {
		t.Fatalf("member create personal: %v", err)
	}

	wsScope := ScopeWorkspacePool
	if _, err := mgr.UpdateAccount(member, personal.ID, UpdateAccountRequest{Scope: &wsScope}); !errors.Is(err, ErrForbidden) {
		t.Fatalf("non-admin promote personal->workspace_pool: got %v, want ErrForbidden", err)
	}
	negPrio := -1
	if _, err := mgr.UpdateAccount(member, personal.ID, UpdateAccountRequest{Priority: &negPrio}); !errors.Is(err, ErrInvalidInput) {
		t.Fatalf("UpdateAccount negative priority: got %v, want ErrInvalidInput", err)
	}
	if _, err := mgr.UpdateAccount(member, personal.ID, UpdateAccountRequest{Models: []string{"*"}}); !errors.Is(err, ErrInvalidInput) {
		t.Fatalf("UpdateAccount wildcard model: got %v, want ErrInvalidInput", err)
	}

	// P1-1: Patching strategy on a personal account MUST NOT change workspace policy defaultStrategy.
	beforeStrategy := mgr.GetPolicy(member.WorkspaceID).Strategy
	rr := StrategyRoundRobin
	if _, err := mgr.UpdateAccount(member, personal.ID, UpdateAccountRequest{Strategy: &rr}); err != nil {
		t.Fatalf("member UpdateAccount strategy: %v", err)
	}
	if after := mgr.GetPolicy(member.WorkspaceID).Strategy; after != beforeStrategy {
		t.Fatalf("P1-1 BYPASS: UpdateAccount mutated workspace policy strategy from %q to %q", beforeStrategy, after)
	}

	// 6. Demoted admin CANNOT mutate workspace_pool account they previously created.
	wsAcct, err := mgr.CreateAccount(admin, CreateAccountRequest{
		Provider:         "openai",
		Label:            "Admin Shared",
		AuthType:         AuthTypeOAuth2,
		Scope:            ScopeWorkspacePool,
		OAuthAccessToken: "test-fixture-admin-2222",
		Models:           []string{"gpt-4o"},
	})
	if err != nil {
		t.Fatalf("admin create workspace_pool: %v", err)
	}
	demotedAdmin := Caller{WorkspaceID: "ws-rbac", UserID: "admin", IsAdmin: false}
	paused := true
	if _, err := mgr.UpdateAccount(demotedAdmin, wsAcct.ID, UpdateAccountRequest{Paused: &paused}); !errors.Is(err, ErrForbidden) {
		t.Fatalf("demoted admin UpdateAccount workspace_pool: got %v, want ErrForbidden", err)
	}
	if err := mgr.DeleteAccount(demotedAdmin, wsAcct.ID); !errors.Is(err, ErrForbidden) {
		t.Fatalf("demoted admin DeleteAccount workspace_pool: got %v, want ErrForbidden", err)
	}
}

func TestSecurityP14_RefreshModelsRBACAndGeminiHeader(t *testing.T) {
	allowInsecureLoopbackForTest.Store(true)
	t.Cleanup(func() { allowInsecureLoopbackForTest.Store(false) })

	var sawQueryKey atomic.Bool
	var sawAuthHeader atomic.Value
	var hits atomic.Int32
	mockGemini := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		hits.Add(1)
		if r.URL.Query().Get("key") != "" {
			sawQueryKey.Store(true)
		}
		sawAuthHeader.Store(r.Header.Get("Authorization"))
		w.Header().Set("Content-Type", "application/json")
		_, _ = w.Write([]byte(`{"models":[{"name":"models/gemini-2.5-pro"},{"name":"models/*"}]}`))
	}))
	defer mockGemini.Close()

	mgr, err := NewManager(nil, nil, nil, nil)
	if err != nil {
		t.Fatalf("NewManager: %v", err)
	}
	mgr.refreshClient = mockGemini.Client()
	mgr.providerBaseOverrides = map[string]string{"google": mockGemini.URL}
	admin := Caller{WorkspaceID: "ws-ref", UserID: "admin", IsAdmin: true}
	member := Caller{WorkspaceID: "ws-ref", UserID: "bob", IsAdmin: false}

	wsAcct, err := mgr.CreateAccount(admin, CreateAccountRequest{
		Provider:         "google",
		Label:            "Shared Gemini",
		AuthType:         AuthTypeOAuth2,
		Scope:            ScopeWorkspacePool,
		OAuthAccessToken: "test-fixture-gemini-secret",
		Models:           []string{"gemini-2.5-flash"},
	})
	if err != nil {
		t.Fatalf("CreateAccount: %v", err)
	}

	// Non-admin RefreshModels MUST NOT probe or mutate admin's workspace_pool account.
	if _, err := mgr.RefreshModels(context.Background(), member); err != nil {
		t.Fatalf("member RefreshModels: %v", err)
	}
	if hits.Load() != 0 {
		t.Fatalf("P1-4: non-admin RefreshModels probed workspace_pool account (%d hits)", hits.Load())
	}

	// Admin RefreshModels probes using Authorization Bearer header (NEVER ?key=) and filters "*".
	if _, err := mgr.RefreshModels(context.Background(), admin); err != nil {
		t.Fatalf("admin RefreshModels: %v", err)
	}
	if hits.Load() != 1 {
		t.Fatalf("expected 1 probe from admin RefreshModels, got %d", hits.Load())
	}
	if sawQueryKey.Load() {
		t.Fatalf("P1-4: Gemini OAuth credential leaked in URL query string ?key=")
	}
	if got, _ := sawAuthHeader.Load().(string); got != "Bearer test-fixture-gemini-secret" {
		t.Fatalf("expected Authorization Bearer header, got %q", got)
	}
	view, _ := mgr.GetAccount(admin, wsAcct.ID)
	for _, m := range view.Models {
		if m == "*" {
			t.Fatalf("P1-4: wildcard '*' persisted from RefreshModels")
		}
	}
}

func TestSecurityP15_VaultFailsClosedInCloudDeploymentAndRejectsWeakKeys(t *testing.T) {
	for _, region := range []string{"US", "EU", "DEV"} {
		t.Run("CLOUD_DEPLOYMENT="+region, func(t *testing.T) {
			t.Setenv("GATEWAY_POOL_MASTER_KEY", "")
			t.Setenv("AGENTCC_ENV", "")
			t.Setenv("ENV", "")
			t.Setenv("GATEWAY_POOL_REQUIRE_MASTER_KEY", "")
			t.Setenv("CLOUD_DEPLOYMENT", region)

			if _, err := NewVaultFromEnv(""); !errors.Is(err, ErrVaultMasterKeyRequired) {
				t.Fatalf("CLOUD_DEPLOYMENT=%s unset key: got %v, want ErrVaultMasterKeyRequired", region, err)
			}

			// Weak/short keys rejected in cloud prod.
			for _, weak := range []string{"dev", "short-key", strings.Repeat("a", 64)} {
				t.Setenv("GATEWAY_POOL_MASTER_KEY", weak)
				if _, err := NewVaultFromEnv(""); !errors.Is(err, ErrVaultMasterKeyWeak) {
					t.Fatalf("CLOUD_DEPLOYMENT=%s weak key %q: got %v, want ErrVaultMasterKeyWeak", region, weak, err)
				}
			}

			// Strong 64-char hex key succeeds.
			t.Setenv("GATEWAY_POOL_MASTER_KEY", "0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef")
			if v, err := NewVaultFromEnv(""); err != nil || v == nil {
				t.Fatalf("CLOUD_DEPLOYMENT=%s strong key failed: %v", region, err)
			}
		})
	}

	// Explicit hosted requirement fails closed even when env vars are unset.
	t.Setenv("GATEWAY_POOL_MASTER_KEY", "")
	t.Setenv("AGENTCC_ENV", "")
	t.Setenv("ENV", "")
	t.Setenv("GATEWAY_POOL_REQUIRE_MASTER_KEY", "")
	t.Setenv("CLOUD_DEPLOYMENT", "")
	if _, err := NewVaultFromEnvRequired(true); !errors.Is(err, ErrVaultMasterKeyRequired) {
		t.Fatalf("NewVaultFromEnvRequired(true) unset: got %v, want ErrVaultMasterKeyRequired", err)
	}
}

func TestSecurity_CreateAccountCrossUserOwnerForbidden(t *testing.T) {
	mgr, err := NewManager(nil, nil, nil, nil)
	if err != nil {
		t.Fatalf("NewManager: %v", err)
	}
	alice := Caller{WorkspaceID: "ws-owner", UserID: "alice", IsAdmin: false}
	aliceAdmin := Caller{WorkspaceID: "ws-owner", UserID: "alice", IsAdmin: true}
	anon := Caller{WorkspaceID: "ws-owner", UserID: "", IsAdmin: false}

	// Cross-user owner_user_id on personal scope must fail with ErrForbidden (403).
	if _, err := mgr.CreateAccount(alice, CreateAccountRequest{
		Provider:         "anthropic",
		AuthType:         AuthTypeOAuth2,
		Scope:            ScopePersonal,
		OwnerUserID:      "bob",
		OAuthAccessToken: "sk-ant-oat01-cross-user-token",
	}); !errors.Is(err, ErrForbidden) {
		t.Fatalf("cross-user personal CreateAccount err=%v, want ErrForbidden", err)
	}

	// Cross-user owner_user_id on personal scope with empty caller UserID must also fail with ErrForbidden.
	if _, err := mgr.CreateAccount(anon, CreateAccountRequest{
		Provider:         "anthropic",
		AuthType:         AuthTypeOAuth2,
		Scope:            ScopePersonal,
		OwnerUserID:      "bob",
		OAuthAccessToken: "sk-ant-oat01-anon-cross-user",
	}); !errors.Is(err, ErrForbidden) {
		t.Fatalf("empty caller personal cross-user CreateAccount err=%v, want ErrForbidden", err)
	}

	// Cross-user owner_user_id even by an admin caller must fail with ErrForbidden.
	if _, err := mgr.CreateAccount(aliceAdmin, CreateAccountRequest{
		Provider:         "anthropic",
		AuthType:         AuthTypeOAuth2,
		Scope:            ScopeWorkspacePool,
		OwnerUserID:      "bob",
		OAuthAccessToken: "sk-ant-oat01-admin-cross-user",
	}); !errors.Is(err, ErrForbidden) {
		t.Fatalf("admin cross-user CreateAccount err=%v, want ErrForbidden", err)
	}

	// HTTP handler maps cross-user owner_user_id to HTTP 403.
	h := NewHTTPHandler(mgr, func(*http.Request) (Caller, error) { return alice, nil })
	rec := httptest.NewRecorder()
	req := httptest.NewRequest(http.MethodPost, "/v1/account-pools", bytes.NewBufferString(`{
		"provider":"anthropic",
		"auth_type":"oauth2",
		"scope":"personal",
		"owner_user_id":"bob",
		"oauth_access_token":"sk-ant-oat01-http-cross-user"
	}`))
	h.CreateAccount(rec, req)
	if rec.Code != http.StatusForbidden {
		t.Fatalf("HTTP cross-user CreateAccount status=%d, want 403; body=%s", rec.Code, rec.Body.String())
	}

	// Matching owner_user_id succeeds and binds OwnerUserID to caller.
	view, err := mgr.CreateAccount(alice, CreateAccountRequest{
		Provider:         "anthropic",
		AuthType:         AuthTypeOAuth2,
		Scope:            ScopePersonal,
		OwnerUserID:      "alice",
		OAuthAccessToken: "sk-ant-oat01-matching-owner",
	})
	if err != nil {
		t.Fatalf("matching owner CreateAccount failed: %v", err)
	}
	if view.OwnerUserID != "alice" {
		t.Fatalf("OwnerUserID = %q, want alice", view.OwnerUserID)
	}
}
