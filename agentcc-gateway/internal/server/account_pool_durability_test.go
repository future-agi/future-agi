package server

import (
	"bytes"
	"context"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/accountpool"
)

func TestAccountPoolDurability_OAuthMirrorRefreshAndStoreWipeRehydration(t *testing.T) {
	// Fake upstream OAuth token server for initial code exchange and subsequent refresh.
	tokenSeq := 0
	oauthSrv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		tokenSeq++
		w.Header().Set("Content-Type", "application/json")
		if tokenSeq == 1 {
			_ = json.NewEncoder(w).Encode(map[string]any{
				"access_token":  "oa-access-initial-1",
				"refresh_token": "oa-refresh-initial-1",
				"token_type":    "Bearer",
				"expires_in":    3600,
			})
			return
		}
		_ = json.NewEncoder(w).Encode(map[string]any{
			"access_token":  "oa-access-rotated-2",
			"refresh_token": "oa-refresh-rotated-2",
			"token_type":    "Bearer",
			"expires_in":    3600,
		})
	}))
	defer oauthSrv.Close()
	oauthClient := &http.Client{
		Transport: roundTripFunc(func(req *http.Request) (*http.Response, error) {
			cloned := req.Clone(req.Context())
			u, _ := http.NewRequestWithContext(req.Context(), req.Method, oauthSrv.URL+req.URL.RequestURI(), req.Body)
			u.Header = cloned.Header
			return oauthSrv.Client().Do(u)
		}),
	}

	vault, err := accountpool.NewVault("test-durability-vault-secret-key-32-bytes")
	if err != nil {
		t.Fatalf("NewVault: %v", err)
	}
	storeFile := filepath.Join(t.TempDir(), "pools.json")
	store, err := accountpool.NewFileStore(storeFile)
	if err != nil {
		t.Fatalf("NewFileStore: %v", err)
	}
	mgr, err := accountpool.NewManager(vault, store, accountpool.NewOAuthManager(oauthClient), nil)
	if err != nil {
		t.Fatalf("NewManager: %v", err)
	}
	mgr.OAuth().RegisterProvider(accountpool.OAuthProviderSpec{
		ID:              "custom-codex",
		TargetProvider:  "openai",
		AuthURL:         "https://oauth.acme-provider.example/auth",
		TokenURL:        "https://oauth.acme-provider.example/token",
		DefaultClientID: "test-client-id",
		DefaultScopes:   []string{"openid"},
	})

	var refreshedCallbackMat *accountpool.CredentialMaterial
	mgr.SetOnCredentialsRefreshed(func(wsID, accID string, mat accountpool.CredentialMaterial) {
		m := mat
		refreshedCallbackMat = &m
	})

	caller := accountpool.Caller{WorkspaceID: "42", UserID: "7", IsAdmin: true}
	handler := accountpool.NewHTTPHandler(mgr, func(_ *http.Request) (accountpool.Caller, error) {
		return caller, nil
	})
	handler.SetTrustedAdminCheck(func(r *http.Request) bool {
		return r.Header.Get("X-Test-Trusted-Admin") == "1"
	})

	// 1. Start OAuth flow and exchange WITHOUT trusted admin header -> must NOT leak credentials.
	startResp, err := mgr.StartOAuthAuthorization(caller, accountpool.OAuthStartRequest{
		Provider: "custom-codex",
		ClientID: "test-client-id",
		Label:    "Public Check",
		Scope:    accountpool.ScopeWorkspacePool,
	})
	if err != nil {
		t.Fatalf("StartOAuthAuthorization: %v", err)
	}
	exBody, _ := json.Marshal(map[string]any{"state": startResp.State, "code": "code-1"})
	untrustedReq := httptest.NewRequest(http.MethodPost, "/v1/account-pools/oauth/exchange", bytes.NewReader(exBody))
	untrustedReq.Header.Set(accountpool.HeaderMirrorCredentials, "1") // spoofed without trusted admin context
	untrustedRec := httptest.NewRecorder()
	handler.ExchangeOAuth(untrustedRec, untrustedReq)
	if untrustedRec.Code != http.StatusOK {
		t.Fatalf("untrusted exchange status=%d body=%s", untrustedRec.Code, untrustedRec.Body.String())
	}
	var untrustedRes accountpool.OAuthCallbackResult
	_ = json.Unmarshal(untrustedRec.Body.Bytes(), &untrustedRes)
	if untrustedRes.Credentials != nil {
		t.Fatalf("untrusted caller received OAuth credentials mirror!")
	}

	// 2. Start OAuth flow and exchange WITH trusted admin context + mirror header -> returns credentials for Django Postgres mirror.
	tokenSeq = 0
	startResp2, err := mgr.StartOAuthAuthorization(caller, accountpool.OAuthStartRequest{
		Provider: "custom-codex",
		ClientID: "test-client-id",
		Label:    "Mirrored Codex",
		Scope:    accountpool.ScopeWorkspacePool,
		Models:   []string{"gpt-5"},
	})
	if err != nil {
		t.Fatalf("StartOAuthAuthorization 2: %v", err)
	}
	exBody2, _ := json.Marshal(map[string]any{"state": startResp2.State, "code": "code-2"})
	trustedReq := httptest.NewRequest(http.MethodPost, "/-/account-pools/oauth/exchange", bytes.NewReader(exBody2))
	trustedReq.Header.Set("X-Test-Trusted-Admin", "1")
	trustedReq.Header.Set(accountpool.HeaderMirrorCredentials, "1")
	trustedRec := httptest.NewRecorder()
	handler.ExchangeOAuth(trustedRec, trustedReq)
	if trustedRec.Code != http.StatusOK {
		t.Fatalf("trusted exchange status=%d body=%s", trustedRec.Code, trustedRec.Body.String())
	}
	var trustedRes accountpool.OAuthCallbackResult
	_ = json.Unmarshal(trustedRec.Body.Bytes(), &trustedRes)
	if trustedRes.Credentials == nil || trustedRes.Credentials.AccessToken != "oa-access-initial-1" || trustedRes.Credentials.RefreshToken != "oa-refresh-initial-1" {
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

	// 4. Non-admin member calling RefreshModels gets skipped_count > 0 and live_synced == 0.
	memberCaller := accountpool.Caller{WorkspaceID: "42", UserID: "99", IsAdmin: false}
	refreshRes, err := mgr.RefreshModels(context.Background(), memberCaller)
	if err != nil {
		t.Fatalf("RefreshModels(member): %v", err)
	}
	if refreshRes.LiveSynced != 0 || refreshRes.SkippedCount < 1 {
		t.Fatalf("expected member refresh live_synced=0 skipped_count>=1, got live=%d skipped=%d", refreshRes.LiveSynced, refreshRes.SkippedCount)
	}

	// 5. Simulate complete store wipe (delete file store) and gateway restart with control-plane startup rehydration.
	_ = os.Remove(storeFile)
	wipedStore, err := accountpool.NewFileStore(storeFile)
	if err != nil {
		t.Fatalf("NewFileStore(wiped): %v", err)
	}
	newMgr, err := accountpool.NewManager(vault, wipedStore, accountpool.NewOAuthManager(oauthClient), nil)
	if err != nil {
		t.Fatalf("NewManager(wiped): %v", err)
	}

	// Fake Django control-plane internal state endpoint serving persisted fallback_to_byok=false + mirrored OAuth account.
	const adminTok = "test-control-plane-admin-token-strong"
	cpSrv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Path != "/agentcc/account-pools/internal/state/" {
			w.WriteHeader(http.StatusNotFound)
			return
		}
		if r.Header.Get("X-Agentcc-Admin-Token") != adminTok {
			w.WriteHeader(http.StatusUnauthorized)
			return
		}
		_ = json.NewEncoder(w).Encode(map[string]any{
			"policies": []map[string]any{
				{
					"workspace_id":           "42",
					"fallback_to_byok":       false,
					"default_strategy":       "cache_sticky_balanced",
					"managed_prompt_caching": true,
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

	nPol, nAcc, err := RehydrateAccountPoolFromControlPlane(context.Background(), newMgr, cpSrv.URL, adminTok, cpSrv.Client())
	if err != nil {
		t.Fatalf("RehydrateAccountPoolFromControlPlane: %v", err)
	}
	if nPol != 1 || nAcc != 1 {
		t.Fatalf("rehydrated policies=%d accounts=%d, want 1, 1", nPol, nAcc)
	}

	// Before ANY UI visit: policy must already be fallback_to_byok=false AND the OAuth account must be present with rotated tokens!
	restoredPol := newMgr.GetPolicy("42")
	if restoredPol.FallbackToBYOK {
		t.Fatalf("expected restored fallback_to_byok=false immediately after restart, got true")
	}
	sel, err := newMgr.Select(context.Background(), caller, accountpool.SelectRequest{
		Provider: "openai",
		Model:    "gpt-5",
	})
	if err != nil {
		t.Fatalf("SelectAccount after store wipe + startup rehydration failed: %v", err)
	}
	if sel.Account.ID != accID || sel.Credentials.AccessToken != "oa-access-rotated-2" {
		t.Fatalf("restored account mismatch: id=%s tok=%q", sel.Account.ID, sel.Credentials.AccessToken)
	}
}

type roundTripFunc func(*http.Request) (*http.Response, error)

func (f roundTripFunc) RoundTrip(r *http.Request) (*http.Response, error) { return f(r) }
