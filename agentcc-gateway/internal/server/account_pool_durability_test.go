package server

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"io"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strings"
	"sync/atomic"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/accountpool"
)

func TestInitAccountPoolsFailsClosedInHostedWithoutDurableStore(t *testing.T) {
	t.Setenv("GATEWAY_POOL_MASTER_KEY", "0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef")
	t.Setenv("GATEWAY_POOL_STORE_PATH", "")
	for _, tc := range []struct {
		name       string
		configPath string
	}{
		{name: "no_config_path", configPath: ""},
		{name: "with_config_path_no_cwd_fallback", configPath: filepath.Join(t.TempDir(), "config.yaml")},
	} {
		t.Run(tc.name, func(t *testing.T) {
			s := &Server{hosted: true, configPath: tc.configPath}
			s.initAccountPools(nil)
			if !errors.Is(s.accountPoolInitErr, accountpool.ErrDurableStoreRequired) {
				t.Fatalf("expected ErrDurableStoreRequired in hosted mode without Redis/store path, got %v", s.accountPoolInitErr)
			}
			if s.accountPoolMgr != nil {
				t.Fatalf("expected nil accountPoolMgr when durable store is missing in hosted mode")
			}
		})
	}
}

func TestAccountPoolOAuthMirroringAndStartupRehydrationSurviveStoreWipe(t *testing.T) {
	t.Setenv("GATEWAY_POOL_MASTER_KEY", "fedcba9876543210fedcba9876543210fedcba9876543210fedcba9876543210")

	storeFile := filepath.Join(t.TempDir(), "pools.json")
	store, err := accountpool.NewFileStore(storeFile)
	if err != nil {
		t.Fatalf("NewFileStore: %v", err)
	}
	vault, err := accountpool.NewVaultFromEnvRequired(true)
	if err != nil {
		t.Fatalf("NewVaultFromEnvRequired: %v", err)
	}

	var tokenCallCount atomic.Int32
	oauthClient := &http.Client{
		Transport: roundTripFunc(func(r *http.Request) (*http.Response, error) {
			n := tokenCallCount.Add(1)
			body := `{"access_token":"oa-access-initial-1","refresh_token":"oa-refresh-initial-1","expires_in":3600}`
			if n >= 2 {
				body = `{"access_token":"oa-access-rotated-2","refresh_token":"oa-refresh-rotated-2","expires_in":3600}`
			}
			return &http.Response{
				StatusCode: http.StatusOK,
				Header:     http.Header{"Content-Type": []string{"application/json"}},
				Body:       io.NopCloser(strings.NewReader(body)),
			}, nil
		}),
	}
	oauthMgr := accountpool.NewOAuthManager(oauthClient)
	oauthMgr.RegisterProvider(accountpool.OAuthProviderSpec{
		ID:              "custom-codex",
		TargetProvider:  "openai",
		AuthURL:         "https://idp.example.com/authorize",
		TokenURL:        "https://idp.example.com/token",
		DefaultClientID: "cid-durable",
		DefaultScopes:   []string{"openid"},
	})
	mgr, err := accountpool.NewManager(vault, store, oauthMgr, nil)
	if err != nil {
		t.Fatalf("NewManager: %v", err)
	}

	var refreshedCallbackMat *accountpool.CredentialMaterial
	mgr.SetOnCredentialsRefreshed(func(_ string, _ string, mat accountpool.CredentialMaterial) {
		mCopy := mat
		refreshedCallbackMat = &mCopy
	})

	caller := accountpool.Caller{WorkspaceID: "42", UserID: "7", IsAdmin: true}

	handler := accountpool.NewHTTPHandler(mgr, func(_ *http.Request) (accountpool.Caller, error) {
		return caller, nil
	})
	handler.SetTrustedAdminCheck(func(r *http.Request) bool {
		return r.Header.Get("X-Test-Trusted-Admin") == "1"
	})

	// 1. Untrusted caller NEVER gets raw credentials even if they pass X-Agentcc-Mirror-Credentials=1.
	start1, err := mgr.StartOAuthAuthorization(caller, accountpool.OAuthStartRequest{
		Provider: "custom-codex",
		ClientID: "cid-durable",
		Label:    "Untrusted Test",
		Scope:    accountpool.ScopeWorkspacePool,
	})
	if err != nil {
		t.Fatalf("StartOAuthAuthorization(1): %v", err)
	}
	untrustedBody, _ := json.Marshal(map[string]any{"state": start1.State, "code": "code-1"})
	untrustedReq := httptest.NewRequest(http.MethodPost, "/v1/account-pools/oauth/exchange", bytes.NewReader(untrustedBody))
	untrustedReq.Header.Set(accountpool.HeaderMirrorCredentials, "1")
	untrustedRec := httptest.NewRecorder()
	handler.ExchangeOAuth(untrustedRec, untrustedReq)
	if untrustedRec.Code != http.StatusOK {
		t.Fatalf("untrusted exchange status=%d body=%s", untrustedRec.Code, untrustedRec.Body.String())
	}
	if strings.Contains(untrustedRec.Body.String(), "oa-access-initial-1") {
		t.Fatalf("untrusted caller received raw OAuth access token: %s", untrustedRec.Body.String())
	}

	// 2. Trusted admin caller with X-Agentcc-Mirror-Credentials=1 receives credentials for durable mirroring.
	start2, err := mgr.StartOAuthAuthorization(caller, accountpool.OAuthStartRequest{
		Provider: "custom-codex",
		ClientID: "cid-durable",
		Label:    "Mirrored Codex",
		Scope:    accountpool.ScopeWorkspacePool,
	})
	if err != nil {
		t.Fatalf("StartOAuthAuthorization(2): %v", err)
	}
	trustedBody, _ := json.Marshal(map[string]any{"state": start2.State, "code": "code-2"})
	trustedReq := httptest.NewRequest(http.MethodPost, "/-/account-pools/oauth/exchange", bytes.NewReader(trustedBody))
	trustedReq.Header.Set("X-Test-Trusted-Admin", "1")
	trustedReq.Header.Set(accountpool.HeaderMirrorCredentials, "1")
	trustedRec := httptest.NewRecorder()
	handler.ExchangeOAuth(trustedRec, trustedReq)
	if trustedRec.Code != http.StatusOK {
		t.Fatalf("trusted exchange status=%d body=%s", trustedRec.Code, trustedRec.Body.String())
	}
	var trustedRes accountpool.OAuthCallbackResult
	_ = json.Unmarshal(trustedRec.Body.Bytes(), &trustedRes)
	if trustedRes.Credentials == nil || trustedRes.Credentials.AccessToken == "" || trustedRes.Credentials.RefreshToken == "" {
		t.Fatalf("expected mirror credentials on trusted exchange, got %+v", trustedRes.Credentials)
	}
	accID := trustedRes.Account.ID

	// 3. Explicit OAuth refresh returns rotated credentials for trusted admin AND triggers OnCredentialsRefreshed.
	refReq := httptest.NewRequest(http.MethodPost, "/-/account-pools/"+accID+"/oauth/refresh", nil)
	refReq.Header.Set("X-Test-Trusted-Admin", "1")
	refReq.Header.Set(accountpool.HeaderMirrorCredentials, "1")
	refRec := httptest.NewRecorder()
	handler.RefreshOAuth(refRec, refReq)
	if refRec.Code != http.StatusOK {
		t.Fatalf("refresh status=%d body=%s", refRec.Code, refRec.Body.String())
	}
	var refPayload struct {
		Account     *accountpool.AccountView        `json:"account"`
		Credentials *accountpool.CredentialMaterial `json:"credentials"`
	}
	_ = json.Unmarshal(refRec.Body.Bytes(), &refPayload)
	if refPayload.Credentials == nil || refPayload.Credentials.AccessToken != "oa-access-rotated-2" {
		t.Fatalf("expected rotated credentials on refresh, got %+v", refPayload.Credentials)
	}
	if refreshedCallbackMat == nil || refreshedCallbackMat.RefreshToken != "oa-refresh-rotated-2" {
		t.Fatalf("expected OnCredentialsRefreshed callback with rotated refresh token, got %+v", refreshedCallbackMat)
	}

	// 4. Simulate complete store wipe (delete file store) and gateway restart with
	//    control-plane startup rehydration (including transient 503 retry recovery)
	//    and verify all custom policy fields survive unchanged.
	_ = os.Remove(storeFile)
	wipedStore, err := accountpool.NewFileStore(storeFile)
	if err != nil {
		t.Fatalf("NewFileStore(wiped): %v", err)
	}
	newMgr, err := accountpool.NewManager(vault, wipedStore, accountpool.NewOAuthManager(oauthClient), nil)
	if err != nil {
		t.Fatalf("NewManager(wiped): %v", err)
	}

	const adminTok = "test-control-plane-admin-token-strong"
	var stateAttempts atomic.Int32
	cpSrv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Path != "/agentcc/account-pools/internal/state/" {
			w.WriteHeader(http.StatusNotFound)
			return
		}
		if r.Header.Get("X-Agentcc-Admin-Token") != adminTok {
			w.WriteHeader(http.StatusUnauthorized)
			return
		}
		if stateAttempts.Add(1) == 1 {
			w.WriteHeader(http.StatusServiceUnavailable)
			return
		}
		_ = json.NewEncoder(w).Encode(map[string]any{
			"policies": []map[string]any{
				{
					"workspace_id":            "42",
					"fallback_to_byok":        false,
					"strategy":                "least_utilized",
					"managed_prompt_caching":  true,
					"soft_balance_cap_pct":    65.0,
					"sticky_affinity_ttl_sec": 1800,
				},
			},
			"accounts": []map[string]any{
				{
					"workspace_id":  "42",
					"owner_user_id": "7",
					"account": map[string]any{
						"id":             accID,
						"provider":       "openai",
						"label":          "Mirrored Codex",
						"auth_type":      "oauth",
						"scope":          "workspace_pool",
						"models":         []string{"gpt-5"},
						"oauth_provider": "custom-codex",
						"credentials":    refPayload.Credentials,
					},
				},
			},
		})
	}))
	defer cpSrv.Close()

	ctx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
	defer cancel()
	nPol, nAcc, err := RehydrateAccountPoolFromControlPlane(ctx, newMgr, cpSrv.URL, adminTok, cpSrv.Client())
	if err != nil {
		t.Fatalf("RehydrateAccountPoolFromControlPlane: %v", err)
	}
	if stateAttempts.Load() < 2 {
		t.Fatalf("expected bounded retry after initial 503, got %d attempt(s)", stateAttempts.Load())
	}
	if nPol != 1 || nAcc != 1 {
		t.Fatalf("rehydrated policies=%d accounts=%d, want 1, 1", nPol, nAcc)
	}

	// Before ANY UI visit: all custom policy fields and the OAuth account must survive unchanged!
	restoredPol := newMgr.GetPolicy("42")
	if restoredPol.FallbackToBYOK {
		t.Fatalf("expected restored fallback_to_byok=false immediately after restart, got true")
	}
	if restoredPol.Strategy != accountpool.StrategyLeastUtilized {
		t.Fatalf("expected restored strategy=%q, got %q", accountpool.StrategyLeastUtilized, restoredPol.Strategy)
	}
	if !restoredPol.ManagedPromptCaching {
		t.Fatalf("expected restored managed_prompt_caching=true, got false")
	}
	if restoredPol.SoftBalanceCapPct != 65.0 {
		t.Fatalf("expected restored soft_balance_cap_pct=65, got %v", restoredPol.SoftBalanceCapPct)
	}
	if restoredPol.StickyAffinityTTLSec != 1800 {
		t.Fatalf("expected restored sticky_affinity_ttl_sec=1800, got %d", restoredPol.StickyAffinityTTLSec)
	}

	sel, err := newMgr.Select(context.Background(), caller, accountpool.SelectRequest{
		Provider: "openai",
		Model:    "gpt-5",
	})
	if err != nil {
		t.Fatalf("Select after store wipe + startup rehydration failed: %v", err)
	}
	if sel.Account.ID != accID || sel.Credentials.AccessToken != "oa-access-rotated-2" {
		t.Fatalf("restored account mismatch: id=%s tok=%q", sel.Account.ID, sel.Credentials.AccessToken)
	}
}

type roundTripFunc func(*http.Request) (*http.Response, error)

func (f roundTripFunc) RoundTrip(r *http.Request) (*http.Response, error) { return f(r) }
