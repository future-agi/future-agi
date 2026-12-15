package accountpool

import (
	"bytes"
	"context"
	"encoding/base64"
	"encoding/json"
	"errors"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"time"
)

func TestVaultAES256GCMAndTamperRejection(t *testing.T) {
	vault, err := NewVault("0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef")
	if err != nil {
		t.Fatalf("NewVault: %v", err)
	}
	secret := "sk-live-supersecret-9f2a"
	mat := CredentialMaterial{
		APIKey:       secret,
		RefreshToken: "rt-refresh-secret-token",
	}

	ct, err := vault.Encrypt("ws-alpha", "pool_001", mat)
	if err != nil {
		t.Fatalf("Encrypt: %v", err)
	}
	if strings.Contains(ct, secret) || strings.Contains(ct, "rt-refresh-secret-token") {
		t.Fatalf("ciphertext leaked plaintext secret")
	}

	// Valid decrypt
	got, err := vault.Decrypt("ws-alpha", "pool_001", ct)
	if err != nil {
		t.Fatalf("Decrypt valid: %v", err)
	}
	if got.APIKey != secret || got.RefreshToken != mat.RefreshToken {
		t.Fatalf("decrypted mismatch: got %+v", got)
	}

	// Tamper 1: Wrong workspaceID AAD
	if _, err := vault.Decrypt("ws-beta", "pool_001", ct); !errors.Is(err, ErrVaultTampered) {
		t.Fatalf("expected ErrVaultTampered for wrong workspaceID, got %v", err)
	}

	// Tamper 2: Wrong accountID AAD
	if _, err := vault.Decrypt("ws-alpha", "pool_002", ct); !errors.Is(err, ErrVaultTampered) {
		t.Fatalf("expected ErrVaultTampered for wrong accountID, got %v", err)
	}

	// Tamper 3: Bit-flip ciphertext
	raw, err := base64.StdEncoding.DecodeString(strings.TrimPrefix(ct, vaultVersionPrefix))
	if err != nil {
		t.Fatalf("base64 decode: %v", err)
	}
	raw[len(raw)-1] ^= 0xFF
	tampered := vaultVersionPrefix + base64.StdEncoding.EncodeToString(raw)
	if _, err := vault.Decrypt("ws-alpha", "pool_001", tampered); !errors.Is(err, ErrVaultTampered) {
		t.Fatalf("expected ErrVaultTampered for flipped bit, got %v", err)
	}

	// Tamper 4: Different master key
	otherVault, _ := NewVault("fedcba9876543210fedcba9876543210fedcba9876543210fedcba9876543210")
	if _, err := otherVault.Decrypt("ws-alpha", "pool_001", ct); !errors.Is(err, ErrVaultTampered) {
		t.Fatalf("expected ErrVaultTampered for wrong master key, got %v", err)
	}

	// Masking check
	masked := MaskSecret(secret)
	if masked != "sk-...9f2a" {
		t.Fatalf("MaskSecret(%q) = %q, want sk-...9f2a", secret, masked)
	}
	if strings.Contains(masked, "supersecret") {
		t.Fatalf("MaskSecret leaked middle of key: %q", masked)
	}
}

func TestFileStorePersistenceAndNoPlaintextOnDisk(t *testing.T) {
	dir := t.TempDir()
	path := filepath.Join(dir, "pools.json")

	vault, _ := NewVault("test-passphrase-for-disk-persistence")
	store, err := NewFileStore(path)
	if err != nil {
		t.Fatalf("NewFileStore: %v", err)
	}
	mgr, err := NewManager(vault, store, nil, nil)
	if err != nil {
		t.Fatalf("NewManager: %v", err)
	}

	caller := Caller{WorkspaceID: "ws-1", UserID: "alice", IsAdmin: true}
	rawSecret := "oa-" + "test-fixture-value-9f2a"
	view, err := mgr.CreateAccount(caller, CreateAccountRequest{
		Provider:         "openai",
		Label:            "OpenAI Primary",
		AuthType:         AuthTypeOAuth2,
		Scope:            ScopeWorkspacePool,
		OAuthAccessToken: rawSecret,
		Models:           []string{"gpt-4o"},
	})
	if err != nil {
		t.Fatalf("CreateAccount: %v", err)
	}

	// Verify API view never contains raw secret
	viewJSON, _ := json.Marshal(view)
	if strings.Contains(string(viewJSON), rawSecret) {
		t.Fatalf("AccountView JSON leaked plaintext secret")
	}

	// Verify disk file never contains raw secret
	diskBytes, err := os.ReadFile(path)
	if err != nil {
		t.Fatalf("ReadFile: %v", err)
	}
	if strings.Contains(string(diskBytes), rawSecret) {
		t.Fatalf("persisted store file leaked plaintext secret")
	}

	// Reload from disk into a fresh store + manager
	store2, err := NewFileStore(path)
	if err != nil {
		t.Fatalf("reload NewFileStore: %v", err)
	}
	mgr2, _ := NewManager(vault, store2, nil, nil)
	sel, err := mgr2.Select(context.Background(), caller, SelectRequest{Model: "gpt-4o"})
	if err != nil {
		t.Fatalf("Select after reload: %v", err)
	}
	if sel.Credentials.AccessToken != rawSecret {
		t.Fatalf("reloaded decrypted token mismatch")
	}
}

func TestPersonalVsWorkspaceRBACIsolation(t *testing.T) {
	mgr, err := NewManager(nil, nil, nil, nil)
	if err != nil {
		t.Fatalf("NewManager: %v", err)
	}

	alice := Caller{WorkspaceID: "ws-acme", UserID: "alice"}
	bob := Caller{WorkspaceID: "ws-acme", UserID: "bob"}
	admin := Caller{WorkspaceID: "ws-acme", UserID: "admin-user", IsAdmin: true}
	mallory := Caller{WorkspaceID: "ws-evil", UserID: "alice", IsAdmin: true}

	personalAcct, err := mgr.CreateAccount(alice, CreateAccountRequest{
		Provider:         "google",
		Label:            "Alice Personal Gemini",
		AuthType:         AuthTypeOAuth2,
		Scope:            ScopePersonal,
		OAuthAccessToken: "oa-google-alice-personal-1111",
		Models:           []string{"gemini-2.5-pro"},
	})
	if err != nil {
		t.Fatalf("create personal: %v", err)
	}

	wsAcct, err := mgr.CreateAccount(admin, CreateAccountRequest{
		Provider:         "openai",
		Label:            "Acme Shared OpenAI",
		AuthType:         AuthTypeOAuth2,
		Scope:            ScopeWorkspacePool,
		OAuthAccessToken: "oa-openai-shared-2222",
		Models:           []string{"gpt-4o"},
	})
	if err != nil {
		t.Fatalf("create workspace pool: %v", err)
	}

	// Alice sees both
	aliceList, _ := mgr.ListAccounts(alice)
	if len(aliceList) != 2 {
		t.Fatalf("alice expected 2 accounts, got %d", len(aliceList))
	}

	// Bob (same workspace) sees ONLY workspace_pool account, NEVER Alice's personal account
	bobList, _ := mgr.ListAccounts(bob)
	if len(bobList) != 1 || bobList[0].ID != wsAcct.ID {
		t.Fatalf("bob expected only workspace account, got %+v", bobList)
	}

	// Bob cannot Select Alice's personal model
	if _, err := mgr.Select(context.Background(), bob, SelectRequest{Model: "gemini-2.5-pro"}); !errors.Is(err, ErrNoEligibleAccount) {
		t.Fatalf("bob should not select alice personal account, got %v", err)
	}
	// Bob CAN select workspace_pool model
	if sel, err := mgr.Select(context.Background(), bob, SelectRequest{Model: "gpt-4o"}); err != nil || sel.Account.ID != wsAcct.ID {
		t.Fatalf("bob should select workspace pool account, got %v, %v", sel, err)
	}

	// Bob cannot PATCH or DELETE Alice's personal or workspace account
	paused := true
	if _, err := mgr.UpdateAccount(bob, personalAcct.ID, UpdateAccountRequest{Paused: &paused}); !errors.Is(err, ErrForbidden) {
		t.Fatalf("bob PATCH personal expected ErrForbidden, got %v", err)
	}
	if err := mgr.DeleteAccount(bob, wsAcct.ID); !errors.Is(err, ErrForbidden) {
		t.Fatalf("bob DELETE workspace account expected ErrForbidden, got %v", err)
	}

	// Admin CAN manage workspace_pool account, but NOT Alice's personal account
	if _, err := mgr.UpdateAccount(admin, wsAcct.ID, UpdateAccountRequest{Paused: &paused}); err != nil {
		t.Fatalf("admin PATCH workspace account failed: %v", err)
	}
	if _, err := mgr.UpdateAccount(admin, personalAcct.ID, UpdateAccountRequest{Paused: &paused}); !errors.Is(err, ErrForbidden) {
		t.Fatalf("admin should NOT mutate another user's personal account, got %v", err)
	}

	// Mallory in another workspace sees nothing and gets ErrNotFound
	malloryList, _ := mgr.ListAccounts(mallory)
	if len(malloryList) != 0 {
		t.Fatalf("cross-workspace leak: mallory saw %d accounts", len(malloryList))
	}
	if err := mgr.DeleteAccount(mallory, wsAcct.ID); !errors.Is(err, ErrNotFound) {
		t.Fatalf("cross-workspace delete expected ErrNotFound, got %v", err)
	}
}

func TestRateLimitHeaderParsingAndCooldownAutoRecovery(t *testing.T) {
	now := time.Date(2026, 12, 8, 12, 0, 0, 0, time.UTC)
	qt := NewQuotaTracker()
	qt.now = func() time.Time { return now }

	acct := &Account{
		ID:            "pool_hdr",
		DailyTokenCap: 10000,
		MonthlyUSDCap: 100.0,
	}

	// 1. OpenAI headers
	hOpenAI := http.Header{}
	hOpenAI.Set("x-ratelimit-limit-requests", "100")
	hOpenAI.Set("x-ratelimit-remaining-requests", "60")
	hOpenAI.Set("x-ratelimit-limit-tokens", "100000")
	hOpenAI.Set("x-ratelimit-remaining-tokens", "40000")
	hOpenAI.Set("x-ratelimit-reset-requests", "30s")
	qt.ObserveResponse(acct.ID, http.StatusOK, hOpenAI)

	snap := qt.Snapshot(acct)
	if snap.RPMRemainingPct != 60 || snap.TPMRemainingPct != 40 || snap.HeadroomPct != 40 {
		t.Fatalf("OpenAI header parse mismatch: %+v", snap)
	}

	// 2. Anthropic headers
	hAnth := http.Header{}
	hAnth.Set("anthropic-ratelimit-requests-limit", "50")
	hAnth.Set("anthropic-ratelimit-requests-remaining", "25")
	hAnth.Set("anthropic-ratelimit-tokens-limit", "200000")
	hAnth.Set("anthropic-ratelimit-tokens-remaining", "150000")
	hAnth.Set("anthropic-ratelimit-tokens-reset", now.Add(45*time.Second).Format(time.RFC3339))
	qt.ObserveResponse(acct.ID, http.StatusOK, hAnth)

	snap = qt.Snapshot(acct)
	if snap.RPMRemainingPct != 50 || snap.TPMRemainingPct != 75 || snap.HeadroomPct != 50 {
		t.Fatalf("Anthropic header parse mismatch: %+v", snap)
	}

	// 3. 429 with retry-after triggers cooldown -> headroom 0
	h429 := http.Header{}
	h429.Set("retry-after", "20")
	qt.ObserveResponse(acct.ID, http.StatusTooManyRequests, h429)
	if !qt.IsCooling(acct.ID) {
		t.Fatalf("expected account to be cooling after 429")
	}
	if snap := qt.Snapshot(acct); snap.HeadroomPct != 0 || snap.CooldownUntil == nil {
		t.Fatalf("expected 0 headroom during cooldown, got %+v", snap)
	}

	// 4. Advance clock past cooldown_until -> auto-recovers cleanly
	now = now.Add(21 * time.Second)
	if qt.IsCooling(acct.ID) {
		t.Fatalf("expected cooldown to auto-expire after 21s")
	}
	if snap := qt.Snapshot(acct); snap.HeadroomPct <= 0 || snap.CooldownUntil != nil {
		t.Fatalf("expected positive headroom after recovery, got %+v", snap)
	}

	// 5. Soft daily token cap enforcement
	qt.RecordUsage(acct.ID, 10000, 1.5)
	if !qt.IsCapped(acct) {
		t.Fatalf("expected account to be capped at 10000 daily tokens")
	}
}

func TestConcurrent100Goroutine429Failover(t *testing.T) {
	mgr, err := NewManager(nil, nil, nil, nil)
	if err != nil {
		t.Fatalf("NewManager: %v", err)
	}
	caller := Caller{WorkspaceID: "ws-load", UserID: "ops", IsAdmin: true}

	badAcct, err := mgr.CreateAccount(caller, CreateAccountRequest{
		Provider:         "openai",
		Label:            "Rate-Limited Primary",
		AuthType:         AuthTypeOAuth2,
		Scope:            ScopeWorkspacePool,
		OAuthAccessToken: "oa-primary-429-aaaa",
		Models:           []string{"gpt-4o"},
		Priority:         1,
		Strategy:         StrategyPriorityFallback,
	})
	if err != nil {
		t.Fatalf("create badAcct: %v", err)
	}
	goodAcct, err := mgr.CreateAccount(caller, CreateAccountRequest{
		Provider:         "openai",
		Label:            "Healthy Secondary",
		AuthType:         AuthTypeOAuth2,
		Scope:            ScopeWorkspacePool,
		OAuthAccessToken: "oa-secondary-ok-bbbb",
		Models:           []string{"gpt-4o"},
		Priority:         2,
		Strategy:         StrategyPriorityFallback,
	})
	if err != nil {
		t.Fatalf("create goodAcct: %v", err)
	}

	const goroutines = 100
	var wg sync.WaitGroup
	var successCount atomic.Int64
	var errCount atomic.Int64

	start := time.Now()
	for i := 0; i < goroutines; i++ {
		wg.Add(1)
		go func() {
			defer wg.Done()
			sel, res, execErr := mgr.ExecuteWithFailover(
				context.Background(),
				caller,
				SelectRequest{Model: "gpt-4o", Strategy: StrategyPriorityFallback},
				func(_ context.Context, s *SelectedAccount) AttemptResult {
					if s.Account.ID == badAcct.ID {
						h := http.Header{}
						h.Set("retry-after", "30")
						return AttemptResult{
							StatusCode: http.StatusTooManyRequests,
							Headers:    h,
							Retryable:  true,
						}
					}
					return AttemptResult{
						StatusCode: http.StatusOK,
						TokensUsed: 10,
					}
				},
			)
			if execErr != nil || res.StatusCode != http.StatusOK || sel == nil || sel.Account.ID != goodAcct.ID {
				errCount.Add(1)
				return
			}
			successCount.Add(1)
		}()
	}
	wg.Wait()
	elapsed := time.Since(start)

	if errCount.Load() != 0 || successCount.Load() != goroutines {
		t.Fatalf("expected %d/100 successes, got %d ok / %d err", goroutines, successCount.Load(), errCount.Load())
	}
	if !mgr.Quota().IsCooling(badAcct.ID) {
		t.Fatalf("expected badAcct to be in cooldown after 429s")
	}
	health, _ := mgr.HealthSummary(caller)
	if health.TotalFailovers < 1 || health.CoolingAccounts != 1 || health.ActiveAccounts != 1 {
		t.Fatalf("unexpected health after 100-goroutine failover: %+v", health)
	}
	t.Logf("100-goroutine 429 failover completed in %v (failovers=%d)", elapsed, health.TotalFailovers)
}

func TestRoutingStrategiesAndPrefixSticky(t *testing.T) {
	mgr, _ := NewManager(nil, nil, nil, nil)
	caller := Caller{WorkspaceID: "ws-strat", UserID: "dev", IsAdmin: true}

	a1, _ := mgr.CreateAccount(caller, CreateAccountRequest{
		Provider: "openai", Label: "A1", AuthType: AuthTypeOAuth2, Scope: ScopeWorkspacePool, OAuthAccessToken: "oa-a1-1111111111", Models: []string{"gpt-4o"}, Priority: 2,
	})
	a2, _ := mgr.CreateAccount(caller, CreateAccountRequest{
		Provider: "openai", Label: "A2", AuthType: AuthTypeOAuth2, Scope: ScopeWorkspacePool, OAuthAccessToken: "oa-a2-2222222222", Models: []string{"gpt-4o"}, Priority: 1,
	})

	// Least utilized picks higher headroom
	hLow := http.Header{}
	hLow.Set("x-ratelimit-limit-tokens", "100")
	hLow.Set("x-ratelimit-remaining-tokens", "10")
	mgr.Quota().ObserveResponse(a2.ID, http.StatusOK, hLow)

	sel, err := mgr.Select(context.Background(), caller, SelectRequest{Model: "gpt-4o", Strategy: StrategyLeastUtilized})
	if err != nil || sel.Account.ID != a1.ID {
		t.Fatalf("least_utilized should pick a1 (100%% headroom vs 10%%), got %v (%v)", sel, err)
	}

	// Prefix sticky picks consistently for same prefixHash
	first, _ := mgr.Select(context.Background(), caller, SelectRequest{Model: "gpt-4o", Strategy: StrategyPrefixSticky, PrefixHash: "sys-prompt-hash-xyz"})
	for i := 0; i < 10; i++ {
		next, _ := mgr.Select(context.Background(), caller, SelectRequest{Model: "gpt-4o", Strategy: StrategyPrefixSticky, PrefixHash: "sys-prompt-hash-xyz"})
		if next.Account.ID != first.Account.ID {
			t.Fatalf("prefix_sticky drifted from %s to %s", first.Account.ID, next.Account.ID)
		}
	}
}

func TestOAuth2PKCES256ExchangeAndSingleFlightRefresh(t *testing.T) {
	allowInsecureLoopbackForTest.Store(true)
	t.Cleanup(func() { allowInsecureLoopbackForTest.Store(false) })

	var refreshCalls atomic.Int32
	tokenSrv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		_ = r.ParseForm()
		grant := r.FormValue("grant_type")
		w.Header().Set("Content-Type", "application/json")
		if grant == "authorization_code" {
			verifier := r.FormValue("code_verifier")
			if verifier == "" {
				w.WriteHeader(http.StatusBadRequest)
				return
			}
			_ = json.NewEncoder(w).Encode(map[string]any{
				"access_token":  "ya29.initial-access-token-1234",
				"refresh_token": "1//refresh-token-5678",
				"token_type":    "Bearer",
				"expires_in":    30, // within refresh buffer so next Select triggers refresh!
			})
			return
		}
		if grant == "refresh_token" {
			refreshCalls.Add(1)
			time.Sleep(25 * time.Millisecond) // widen window to prove single-flight deduplication
			_ = json.NewEncoder(w).Encode(map[string]any{
				"access_token": "ya29.refreshed-access-token-9999",
				"token_type":   "Bearer",
				"expires_in":   3600,
			})
			return
		}
		w.WriteHeader(http.StatusBadRequest)
	}))
	defer tokenSrv.Close()

	oauthMgr := NewOAuthManager(tokenSrv.Client())
	oauthMgr.RegisterProvider(OAuthProviderSpec{
		ID:             "google-oauth",
		DisplayName:    "Google / Vertex AI OAuth2",
		TargetProvider: "google",
		AuthURL:        tokenSrv.URL + "/authorize",
		TokenURL:       tokenSrv.URL + "/token",
		DefaultScopes:  []string{"openid", "email"},
		SupportsPKCE:   true,
	})
	mgr, _ := NewManager(nil, nil, oauthMgr, nil)

	alice := Caller{WorkspaceID: "ws-oauth", UserID: "alice", IsAdmin: true}
	bob := Caller{WorkspaceID: "ws-oauth", UserID: "bob"}

	startResp, err := oauthMgr.StartAuthorization(alice, OAuthStartRequest{
		Provider:    "google-oauth",
		Label:       "Alice Vertex OAuth",
		Scope:       ScopeWorkspacePool,
		ClientID:    "client-123",
		RedirectURI: "https://app.example.com/callback",
		Models:      []string{"gemini-2.5-pro"},
	})
	if err != nil {
		t.Fatalf("StartAuthorization: %v", err)
	}
	if startResp.CodeChallengeMethod != "S256" || startResp.State == "" || startResp.CodeChallenge == "" {
		t.Fatalf("invalid startResp: %+v", startResp)
	}

	// Verify PKCE S256 helper directly
	v, c, _ := GeneratePKCES256()
	if !VerifyPKCES256(v, c) || VerifyPKCES256("wrong-verifier", c) {
		t.Fatalf("PKCE S256 verification failed")
	}

	// Cross-user callback hijack must be rejected with ErrForbidden
	if _, _, err := oauthMgr.ConsumeAndExchange(context.Background(), bob, startResp.State, "auth-code-1"); !errors.Is(err, ErrForbidden) {
		t.Fatalf("expected ErrForbidden for bob hijacking alice's state, got %v", err)
	}

	// Valid callback by Alice
	pending, mat, err := oauthMgr.ConsumeAndExchange(context.Background(), alice, startResp.State, "auth-code-1")
	if err != nil {
		t.Fatalf("ConsumeAndExchange: %v", err)
	}
	// Replay of same state must fail
	if _, _, err := oauthMgr.ConsumeAndExchange(context.Background(), alice, startResp.State, "auth-code-1"); !errors.Is(err, ErrInvalidOAuthState) {
		t.Fatalf("expected ErrInvalidOAuthState on replay, got %v", err)
	}

	if _, err := mgr.CreateAccountFromOAuth(pending, mat); err != nil {
		t.Fatalf("CreateAccountFromOAuth: %v", err)
	}

	// 50 concurrent Selects on the expiring token must trigger EXACTLY ONE refresh call!
	var wg sync.WaitGroup
	for i := 0; i < 50; i++ {
		wg.Add(1)
		go func() {
			defer wg.Done()
			sel, selErr := mgr.Select(context.Background(), alice, SelectRequest{Model: "gemini-2.5-pro"})
			if selErr != nil {
				t.Errorf("Select error: %v", selErr)
				return
			}
			if sel.Credentials.AccessToken != "ya29.refreshed-access-token-9999" {
				t.Errorf("expected refreshed token, got %q", sel.Credentials.AccessToken)
			}
		}()
	}
	wg.Wait()

	if got := refreshCalls.Load(); got != 1 {
		t.Fatalf("single-flight violation: expected 1 refresh call, got %d", got)
	}
}

func TestHTTPHandlersStrict401Unauthenticated(t *testing.T) {
	mgr, _ := NewManager(nil, nil, nil, nil)
	h := NewHTTPHandler(mgr, func(r *http.Request) (Caller, error) {
		if r.Header.Get("X-Test-Auth") != "ok" {
			return Caller{}, ErrUnauthenticated
		}
		return Caller{WorkspaceID: "ws-http", UserID: "alice"}, nil
	})

	cases := []struct {
		name    string
		method  string
		path    string
		body    string
		handler http.HandlerFunc
	}{
		{"list", http.MethodGet, "/v1/account-pools", "", h.ListAccounts},
		{"create", http.MethodPost, "/v1/account-pools", `{"provider":"openai","api_key":"test-dummy-key-value"}`, h.CreateAccount},
		{"patch", http.MethodPatch, "/v1/account-pools/pool_1", `{"paused":true}`, h.UpdateAccount},
		{"delete", http.MethodDelete, "/v1/account-pools/pool_1", "", h.DeleteAccount},
		{"oauth-start", http.MethodPost, "/v1/account-pools/oauth/start", `{"provider":"google-oauth"}`, h.StartOAuth},
		{"oauth-cb", http.MethodGet, "/v1/account-pools/oauth/callback?state=x&code=y", "", h.OAuthCallback},
		{"models", http.MethodGet, "/v1/account-pools/models", "", h.ListModels},
		{"models-refresh", http.MethodPost, "/v1/account-pools/models/refresh", "", h.RefreshModels},
		{"health", http.MethodGet, "/v1/account-pools/health", "", h.Health},
		{"policy-get", http.MethodGet, "/v1/account-pools/policy", "", h.GetPolicy},
		{"policy-post", http.MethodPost, "/v1/account-pools/policy", `{"managed_prompt_caching":true}`, h.UpdatePolicy},
	}

	for _, tc := range cases {
		req := httptest.NewRequest(tc.method, tc.path, bytes.NewBufferString(tc.body))
		w := httptest.NewRecorder()
		tc.handler(w, req)
		if w.Code != http.StatusUnauthorized {
			t.Fatalf("%s unauthenticated returned %d, want 401; body=%s", tc.name, w.Code, w.Body.String())
		}
	}
}

func TestCacheStickyBalancedAffinitySoftCapAnd429Migration(t *testing.T) {
	mgr, err := NewManager(nil, nil, nil, nil)
	if err != nil {
		t.Fatalf("NewManager: %v", err)
	}
	caller := Caller{WorkspaceID: "ws-cache", UserID: "alice", IsAdmin: true}

	a1, _ := mgr.CreateAccount(caller, CreateAccountRequest{
		Provider: "google", Label: "Gemini Pool #1", AuthType: AuthTypeOAuth2, Scope: ScopeWorkspacePool,
		OAuthAccessToken: "test-fixture-google-1111", Models: []string{"gemini-2.5-pro"},
	})
	a2, _ := mgr.CreateAccount(caller, CreateAccountRequest{
		Provider: "google", Label: "Gemini Pool #2", AuthType: AuthTypeOAuth2, Scope: ScopeWorkspacePool,
		OAuthAccessToken: "test-fixture-google-2222", Models: []string{"gemini-2.5-pro"},
	})

	fp1 := ComputePrefixFingerprint("You are a helpful coding assistant.", []string{"read_file", "edit_file"}, []string{"Inspect router.go"})
	if fp1 == "" || fp1 != ComputePrefixFingerprint("You are a helpful coding assistant.", []string{"read_file", "edit_file"}, []string{"Inspect router.go"}) {
		t.Fatalf("ComputePrefixFingerprint not deterministic: %q", fp1)
	}

	// 1. First turn binds sticky affinity to an account; repeat turns hit the SAME account
	first, err := mgr.Select(context.Background(), caller, SelectRequest{
		Model:           "gemini-2.5-pro",
		SystemPrompt:    "You are a helpful coding assistant.",
		Tools:           []string{"read_file", "edit_file"},
		OpeningMessages: []string{"Inspect router.go"},
	})
	if err != nil {
		t.Fatalf("first Select: %v", err)
	}
	primaryID := first.Account.ID
	otherID := a2.ID
	if primaryID == a2.ID {
		otherID = a1.ID
	}

	for i := 0; i < 8; i++ {
		next, err := mgr.Select(context.Background(), caller, SelectRequest{
			Model:      "gemini-2.5-pro",
			PrefixHash: fp1,
		})
		if err != nil {
			t.Fatalf("repeat Select %d: %v", i, err)
		}
		if next.Account.ID != primaryID || !next.StickyAccountHit {
			t.Fatalf("turn %d lost sticky affinity: got %s (hit=%v), want %s", i, next.Account.ID, next.StickyAccountHit, primaryID)
		}
	}

	// 2. A distinct prompt prefix spreads across the other account to balance sticky sessions
	fp2 := ComputePrefixFingerprint("You are a SQL analyst.", []string{"run_query"}, []string{"Show weekly revenue"})
	secondSess, err := mgr.Select(context.Background(), caller, SelectRequest{
		Model:      "gemini-2.5-pro",
		PrefixHash: fp2,
	})
	if err != nil || secondSess.Account.ID != otherID {
		t.Fatalf("new prefix should balance to %s, got %v (err=%v)", otherID, secondSess, err)
	}

	// 3. Soft balance cap (>= 80% utilization => <= 20% headroom) rebalances sticky prefix to healthy least-utilized account
	hHighUtil := http.Header{}
	hHighUtil.Set("anthropic-ratelimit-tokens-limit", "100000")
	hHighUtil.Set("anthropic-ratelimit-tokens-remaining", "15000") // 85% utilized (15% headroom < 20% threshold)
	mgr.Quota().ObserveResponse(primaryID, http.StatusOK, hHighUtil)

	rebalanced, err := mgr.Select(context.Background(), caller, SelectRequest{
		Model:      "gemini-2.5-pro",
		PrefixHash: fp1,
	})
	if err != nil || rebalanced.Account.ID != otherID {
		t.Fatalf("expected >=80%% utilization to rebalance from %s to %s, got %v (err=%v)", primaryID, otherID, rebalanced, err)
	}

	// 4. 429 cooldown on otherID migrates back to primaryID cleanly
	hCool := http.Header{}
	hCool.Set("retry-after", "30")
	mgr.Quota().ObserveResponse(otherID, http.StatusTooManyRequests, hCool)
	migrated, err := mgr.Select(context.Background(), caller, SelectRequest{
		Model:      "gemini-2.5-pro",
		PrefixHash: fp1,
	})
	if err != nil || migrated.Account.ID != primaryID {
		t.Fatalf("expected 429 cooldown to migrate to %s, got %v (err=%v)", primaryID, migrated, err)
	}
}

func TestPromptCacheTelemetryAnd16ProvidersCatalog(t *testing.T) {
	// Verify OpenAI, Anthropic, and Gemini cache payload parsing
	oai := ParseUpstreamCacheUsage([]byte(`{"usage":{"prompt_tokens":1000,"total_tokens":1200,"prompt_tokens_details":{"cached_tokens":800}}}`))
	if oai.PromptTokens != 1000 || oai.CacheReadTokens != 800 || oai.TotalTokens != 1200 {
		t.Fatalf("OpenAI cache parse mismatch: %+v", oai)
	}
	anth := ParseUpstreamCacheUsage([]byte(`{"usage":{"input_tokens":200,"output_tokens":100,"cache_read_input_tokens":1600,"cache_creation_input_tokens":200}}`))
	if anth.CacheReadTokens != 1600 || anth.CacheWriteTokens != 200 || anth.PromptTokens != 2000 {
		t.Fatalf("Anthropic cache parse mismatch: %+v", anth)
	}
	gem := ParseUpstreamCacheUsage([]byte(`{"usageMetadata":{"promptTokenCount":5000,"cachedContentTokenCount":4000,"totalTokenCount":5500}}`))
	if gem.PromptTokens != 5000 || gem.CacheReadTokens != 4000 || gem.TotalTokens != 5500 {
		t.Fatalf("Gemini cache parse mismatch: %+v", gem)
	}

	mgr, _ := NewManager(nil, nil, nil, nil)
	caller := Caller{WorkspaceID: "ws-16", UserID: "alice"}
	adminCaller := Caller{WorkspaceID: "ws-16", UserID: "alice", IsAdmin: true}

	// Verify all 15 official OAuth providers exist (Anthropic subscription OAuth excluded), advertise OAuth-only modes, and carry no retired/unverified placeholders.
	catalog := OfficialProviderCatalog()
	if len(catalog) != 15 {
		t.Fatalf("expected 15 official providers, got %d", len(catalog))
	}
	for _, p := range catalog {
		for _, mode := range p.AuthModes {
			if mode == string(AuthTypeAPIKey) {
				t.Fatalf("provider %s must not advertise api_key in Connected Accounts catalog", p.ID)
			}
		}
		if p.ID != "devin" && (len(p.Models) == 0 || len(DefaultModelsForProvider(p.ID)) == 0) {
			t.Fatalf("provider %s missing default models", p.ID)
		}
	}

	acct, err := mgr.CreateAccount(adminCaller, CreateAccountRequest{
		Provider: "xai", Label: "xAI Grok Prod", AuthType: AuthTypeOAuth2, Scope: ScopeWorkspacePool, OAuthAccessToken: "test-fixture-xai-1234",
	})
	if err != nil {
		t.Fatalf("CreateAccount xai: %v", err)
	}
	mgr.RecordUsage(acct.ID, oai)
	mgr.RecordUsage(acct.ID, anth)

	health, err := mgr.HealthSummary(caller)
	if err != nil {
		t.Fatalf("HealthSummary: %v", err)
	}
	if health.TotalCacheReadTokens != 2400 || health.TotalCacheWriteTokens != 200 || health.CacheHitRatePct != 80 || health.EstimatedCacheSavingsUSD <= 0 {
		t.Fatalf("unexpected cache telemetry in health: %+v", health)
	}

	// Verify policy update requires admin
	managed := false
	capPct := 75.0
	strat := StrategyLeastUtilized
	if _, err := mgr.UpdatePolicy(caller, UpdatePolicyRequest{
		Strategy:             &strat,
		ManagedPromptCaching: &managed,
		SoftBalanceCapPct:    &capPct,
	}); !errors.Is(err, ErrForbidden) {
		t.Fatalf("expected non-admin UpdatePolicy to fail with ErrForbidden, got %v", err)
	}
	pol, err := mgr.UpdatePolicy(adminCaller, UpdatePolicyRequest{
		Strategy:             &strat,
		ManagedPromptCaching: &managed,
		SoftBalanceCapPct:    &capPct,
	})
	if err != nil || pol.Strategy != StrategyLeastUtilized || pol.ManagedPromptCaching || pol.SoftBalanceCapPct != 75 {
		t.Fatalf("UpdatePolicy mismatch: %+v (err=%v)", pol, err)
	}

	// Verify RefreshModels returns all 16 catalog providers, connected_provider_count=1,
	// attempt timestamp, and counts only actual pooled models (never faking LastRefreshedAt without live sync).
	refreshed, err := mgr.RefreshModels(context.Background(), caller)
	if err != nil || refreshed.ProviderCount != 15 || refreshed.ConnectedProviderCount != 1 || refreshed.ModelCount != len(refreshed.Models) || refreshed.CatalogModelCount < 15 || refreshed.LastAttemptAt.IsZero() {
		t.Fatalf("RefreshModels mismatch: %+v (err=%v)", refreshed, err)
	}
	// Workspace with no connected accounts must report 0 pooled models and 0 connected providers.
	emptyRefreshed, err := mgr.RefreshModels(context.Background(), Caller{WorkspaceID: "ws-empty", UserID: "u-empty", IsAdmin: true})
	if err != nil || emptyRefreshed.ModelCount != 0 || emptyRefreshed.ConnectedProviderCount != 0 || emptyRefreshed.LastRefreshedAt != nil {
		t.Fatalf("empty workspace RefreshModels should report 0 models and nil LastRefreshedAt, got %+v (err=%v)", emptyRefreshed, err)
	}
}
