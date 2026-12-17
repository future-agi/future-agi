package accountpool

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"net/http"
	"net/http/httptest"
	"net/url"
	"strings"
	"sync/atomic"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/models"
)

func TestCodexHardening_ClientIDUnsetFailsClosed(t *testing.T) {
	t.Setenv("AGENTCC_OPENAI_CODEX_CLIENT_ID", "")
	t.Setenv("AGENTCC_CODEX_SUBSCRIPTION_ENABLED", "true")

	if got := OpenAICodexClientID(); got != "" {
		t.Fatalf("OpenAICodexClientID() = %q, want empty when unset", got)
	}

	mgr, err := NewManager(nil, nil, nil, nil)
	if err != nil {
		t.Fatalf("NewManager: %v", err)
	}
	alice := Caller{WorkspaceID: "ws-codex-cid", UserID: "alice"}
	h := NewHTTPHandler(mgr, func(_ *http.Request) (Caller, error) { return alice, nil })

	// OAuth start fails cleanly with ErrOAuthClientNotConfigured (HTTP 400 oauth_client_not_configured).
	if _, err := mgr.StartOAuthAuthorization(alice, OAuthStartRequest{
		Provider: "openai-codex",
		Scope:    ScopePersonal,
	}); !errors.Is(err, ErrOAuthClientNotConfigured) {
		t.Fatalf("StartOAuthAuthorization with unset client id = %v, want ErrOAuthClientNotConfigured", err)
	}

	recStart := httptest.NewRecorder()
	h.StartOAuth(recStart, httptest.NewRequest(http.MethodPost, "/v1/account-pools/oauth/start",
		strings.NewReader(`{"provider":"codex","scope":"personal"}`)))
	if recStart.Code != http.StatusBadRequest || !strings.Contains(recStart.Body.String(), "oauth_client_not_configured") {
		t.Fatalf("HTTP StartOAuth unset client id = %d %s, want 400 oauth_client_not_configured", recStart.Code, recStart.Body.String())
	}

	// OAuth exchange also fails cleanly with ErrOAuthClientNotConfigured if pending client_id is empty.
	state := "state-no-client-id"
	mgr.OAuth().mu.Lock()
	mgr.OAuth().pending[state] = &oauthPendingState{
		State:         state,
		CodeVerifier:  "verifier-123",
		CodeChallenge: "unused",
		WorkspaceID:   alice.WorkspaceID,
		OwnerUserID:   alice.UserID,
		Provider:      "openai-codex",
		TargetProv:    "openai",
		Label:         "Codex",
		Scope:         ScopePersonal,
		TokenURL:      OpenAICodexTokenURL,
		ExpiresAt:     time.Now().Add(5 * time.Minute),
	}
	_, challenge, _ := GeneratePKCES256()
	mgr.OAuth().pending[state].CodeVerifier = challenge
	mgr.OAuth().mu.Unlock()
	// Make PKCE valid for the pending state.
	v, c, _ := GeneratePKCES256()
	mgr.OAuth().mu.Lock()
	mgr.OAuth().pending[state].CodeVerifier = v
	mgr.OAuth().pending[state].CodeChallenge = c
	mgr.OAuth().mu.Unlock()

	recEx := httptest.NewRecorder()
	h.ExchangeOAuth(recEx, httptest.NewRequest(http.MethodPost, "/v1/account-pools/oauth/exchange",
		strings.NewReader(`{"state":"`+state+`","code":"auth-code-1"}`)))
	if recEx.Code != http.StatusBadRequest || !strings.Contains(recEx.Body.String(), "oauth_client_not_configured") {
		t.Fatalf("HTTP ExchangeOAuth unset client id = %d %s, want 400 oauth_client_not_configured", recEx.Code, recEx.Body.String())
	}
}

func TestCodexHardening_FeatureSwitchDefaultOffBlocksStartExchangeAndSelect(t *testing.T) {
	// Even with a client ID configured, AGENTCC_CODEX_SUBSCRIPTION_ENABLED defaults to off.
	t.Setenv("AGENTCC_OPENAI_CODEX_CLIENT_ID", "test-codex-client-id")

	for _, envVal := range []string{"", "false", "0"} {
		t.Run("env="+envVal, func(t *testing.T) {
			t.Setenv("AGENTCC_CODEX_SUBSCRIPTION_ENABLED", envVal)
			if CodexSubscriptionEnabled() {
				t.Fatalf("CodexSubscriptionEnabled() = true for %q, want false", envVal)
			}

			mgr, err := NewManager(nil, nil, nil, nil)
			if err != nil {
				t.Fatalf("NewManager: %v", err)
			}
			alice := Caller{WorkspaceID: "ws-codex-off", UserID: "alice", IsAdmin: true}
			h := NewHTTPHandler(mgr, func(_ *http.Request) (Caller, error) { return alice, nil })

			// 1. OAuth start blocked.
			recStart := httptest.NewRecorder()
			h.StartOAuth(recStart, httptest.NewRequest(http.MethodPost, "/v1/account-pools/oauth/start",
				strings.NewReader(`{"provider":"openai-codex","scope":"personal"}`)))
			if recStart.Code != http.StatusBadRequest {
				t.Fatalf("StartOAuth when disabled = %d %s, want 400", recStart.Code, recStart.Body.String())
			}

			// 2. OAuth exchange blocked.
			recEx := httptest.NewRecorder()
			h.ExchangeOAuth(recEx, httptest.NewRequest(http.MethodPost, "/v1/account-pools/oauth/exchange",
				strings.NewReader(`{"provider":"codex","scope":"personal","state":"s1","code":"c1"}`)))
			if recEx.Code != http.StatusBadRequest {
				t.Fatalf("ExchangeOAuth when disabled = %d %s, want 400", recEx.Code, recEx.Body.String())
			}

			// 3. Stored personal Codex account CANNOT be selected while disabled.
			if _, err := mgr.CreateAccount(alice, CreateAccountRequest{
				Provider:         "openai-codex",
				Label:            "Alice Codex",
				AuthType:         AuthTypeOAuth2,
				Scope:            ScopePersonal,
				OAuthAccessToken: "oa-codex-tok-1234",
				Models:           []string{"gpt-5.3-codex"},
			}); err != nil {
				t.Fatalf("CreateAccount personal codex: %v", err)
			}
			if mgr.HasMatchingAccount(alice, "gpt-5.3-codex") {
				t.Fatalf("HasMatchingAccount returned true while AGENTCC_CODEX_SUBSCRIPTION_ENABLED is off")
			}
			if _, err := mgr.Select(context.Background(), alice, SelectRequest{Model: "gpt-5.3-codex"}); !errors.Is(err, ErrNoEligibleAccount) {
				t.Fatalf("Select(codex) when disabled = %v, want ErrNoEligibleAccount", err)
			}

			// 4. Non-Codex accounts remain selectable, and ListAccounts hides openai-codex OAuth option.
			if _, err := mgr.CreateAccount(alice, CreateAccountRequest{
				Provider:         "google",
				Label:            "Alice Gemini",
				AuthType:         AuthTypeOAuth2,
				Scope:            ScopePersonal,
				OAuthAccessToken: "oa-google-tok-1234",
				Models:           []string{"gemini-2.5-pro"},
			}); err != nil {
				t.Fatalf("CreateAccount personal google: %v", err)
			}
			if _, err := mgr.Select(context.Background(), alice, SelectRequest{Model: "gemini-2.5-pro"}); err != nil {
				t.Fatalf("Select(google) failed while codex disabled: %v", err)
			}

			recList := httptest.NewRecorder()
			h.ListAccounts(recList, httptest.NewRequest(http.MethodGet, "/v1/account-pools", nil))
			if recList.Code != http.StatusOK {
				t.Fatalf("ListAccounts = %d %s", recList.Code, recList.Body.String())
			}
			var listPayload struct {
				CodexEnabled   bool                `json:"codex_subscription_enabled"`
				OAuthProviders []OAuthProviderSpec `json:"oauth_providers"`
			}
			if err := json.Unmarshal(recList.Body.Bytes(), &listPayload); err != nil {
				t.Fatalf("decode list: %v", err)
			}
			if listPayload.CodexEnabled {
				t.Fatalf("expected codex_subscription_enabled=false")
			}
			for _, p := range listPayload.OAuthProviders {
				if p.ID == "openai-codex" {
					t.Fatalf("oauth_providers exposed openai-codex while disabled")
				}
			}
		})
	}
}

func TestCodexHardening_OriginatorNeverCodexCliRsAndSimplifiedFlowOptIn(t *testing.T) {
	t.Setenv("AGENTCC_CODEX_SUBSCRIPTION_ENABLED", "true")
	t.Setenv("AGENTCC_OPENAI_CODEX_CLIENT_ID", "test-codex-client-id")
	allowInsecureLoopbackForTest.Store(true)
	defer allowInsecureLoopbackForTest.Store(false)

	mgr, err := NewManager(nil, nil, nil, nil)
	if err != nil {
		t.Fatalf("NewManager: %v", err)
	}
	alice := Caller{WorkspaceID: "ws-orig", UserID: "alice"}

	// Default authorize URL sends originator=futureagi-gateway, NEVER codex_cli_rs, and omits simplified flow.
	resp, err := mgr.StartOAuthAuthorization(alice, OAuthStartRequest{
		Provider: "openai-codex",
		Scope:    ScopePersonal,
	})
	if err != nil {
		t.Fatalf("StartOAuthAuthorization: %v", err)
	}
	if strings.Contains(resp.AuthorizationURL, "codex_cli_rs") {
		t.Fatalf("authorize URL leaked codex_cli_rs: %s", resp.AuthorizationURL)
	}
	u, err := url.Parse(resp.AuthorizationURL)
	if err != nil {
		t.Fatalf("parse url: %v", err)
	}
	if got := u.Query().Get("originator"); got != DefaultCodexOriginator {
		t.Fatalf("authorize URL originator = %q, want %q", got, DefaultCodexOriginator)
	}
	if got := u.Query().Get("codex_cli_simplified_flow"); got != "" {
		t.Fatalf("codex_cli_simplified_flow must be omitted unless opted in, got %q", got)
	}

	// Opt-in SimplifiedFlow includes codex_cli_simplified_flow=true while still sending futureagi-gateway.
	optResp, err := mgr.StartOAuthAuthorization(alice, OAuthStartRequest{
		Provider:       "openai-codex",
		Scope:          ScopePersonal,
		SimplifiedFlow: true,
	})
	if err != nil {
		t.Fatalf("StartOAuthAuthorization(SimplifiedFlow): %v", err)
	}
	if strings.Contains(optResp.AuthorizationURL, "codex_cli_rs") {
		t.Fatalf("opt-in authorize URL leaked codex_cli_rs: %s", optResp.AuthorizationURL)
	}
	uOpt, _ := url.Parse(optResp.AuthorizationURL)
	if got := uOpt.Query().Get("codex_cli_simplified_flow"); got != "true" {
		t.Fatalf("codex_cli_simplified_flow = %q, want true when opted in", got)
	}
	if got := uOpt.Query().Get("originator"); got != DefaultCodexOriginator {
		t.Fatalf("opt-in originator = %q, want %q", got, DefaultCodexOriginator)
	}

	// Upstream Codex requests must also send originator=futureagi-gateway and NEVER codex_cli_rs.
	var capturedHeaders http.Header
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		capturedHeaders = r.Header.Clone()
		w.Header().Set("Content-Type", "text/event-stream")
		_, _ = w.Write([]byte(`data: {"type":"response.completed","response":{"id":"r1","model":"gpt-5.3-codex","usage":{"input_tokens":1,"output_tokens":1,"total_tokens":2}}}` + "\n\n"))
	}))
	defer srv.Close()

	up := NewCodexUpstreamProvider("tok-1", "acct-1", srv.URL, srv.Client())
	if _, err := up.ChatCompletion(context.Background(), &models.ChatCompletionRequest{Model: "gpt-5.3-codex"}); err != nil {
		t.Fatalf("ChatCompletion: %v", err)
	}
	if got := capturedHeaders.Get("originator"); got != DefaultCodexOriginator {
		t.Fatalf("upstream originator = %q, want %q", got, DefaultCodexOriginator)
	}
	for k, vals := range capturedHeaders {
		for _, v := range vals {
			if strings.Contains(v, "codex_cli_rs") || strings.Contains(strings.ToLower(k), "codex_cli_rs") {
				t.Fatalf("upstream header %s=%q contains codex_cli_rs", k, v)
			}
		}
	}
}

func TestCodexHardening_PersonalOnlyWorkspaceScopeReturnsHTTP400(t *testing.T) {
	t.Setenv("AGENTCC_CODEX_SUBSCRIPTION_ENABLED", "true")
	t.Setenv("AGENTCC_OPENAI_CODEX_CLIENT_ID", "test-codex-client-id")

	mgr, err := NewManager(nil, nil, nil, nil)
	if err != nil {
		t.Fatalf("NewManager: %v", err)
	}
	admin := Caller{WorkspaceID: "ws-p-only", UserID: "alice", IsAdmin: true}
	member := Caller{WorkspaceID: "ws-p-only", UserID: "alice-member", IsAdmin: false}

	providerForms := []struct {
		name          string
		provider      string
		oauthProvider string
	}{
		{name: "provider=codex", provider: "codex"},
		{name: "provider=openai-codex", provider: "openai-codex"},
		{name: "provider=chatgpt", provider: "chatgpt"},
		{name: "oauth_provider=codex", provider: "openai", oauthProvider: "codex"},
		{name: "oauth_provider=openai-codex", provider: "openai", oauthProvider: "openai-codex"},
		{name: "oauth_provider=chatgpt", provider: "openai", oauthProvider: "chatgpt"},
		{name: "provider=openai,empty-oauth_provider", provider: "openai", oauthProvider: ""},
	}

	for _, caller := range []Caller{admin, member} {
		h := NewHTTPHandler(mgr, func(_ *http.Request) (Caller, error) { return caller, nil })
		for _, pf := range providerForms {
			// 1. POST create with workspace_pool returns HTTP 400.
			createBody, _ := json.Marshal(map[string]any{
				"provider":           pf.provider,
				"oauth_provider":     pf.oauthProvider,
				"auth_type":          "oauth",
				"scope":              "workspace_pool",
				"oauth_access_token": "oa-codex-tok-1234",
			})
			recCreate := httptest.NewRecorder()
			h.CreateAccount(recCreate, httptest.NewRequest(http.MethodPost, "/v1/account-pools", bytes.NewReader(createBody)))
			if recCreate.Code != http.StatusBadRequest {
				t.Fatalf("%s admin=%v POST create = %d %s, want 400", pf.name, caller.IsAdmin, recCreate.Code, recCreate.Body.String())
			}

			// 2. Create personal account works, then PATCH to workspace_pool returns HTTP 400.
			personalBody, _ := json.Marshal(map[string]any{
				"provider":           pf.provider,
				"oauth_provider":     pf.oauthProvider,
				"auth_type":          "oauth",
				"scope":              "personal",
				"oauth_access_token": "oa-codex-tok-1234",
			})
			recOK := httptest.NewRecorder()
			h.CreateAccount(recOK, httptest.NewRequest(http.MethodPost, "/v1/account-pools", bytes.NewReader(personalBody)))
			if recOK.Code != http.StatusOK {
				t.Fatalf("%s admin=%v personal create = %d %s", pf.name, caller.IsAdmin, recOK.Code, recOK.Body.String())
			}
			var view AccountView
			_ = json.Unmarshal(recOK.Body.Bytes(), &view)

			recPatch := httptest.NewRecorder()
			h.UpdateAccount(recPatch, httptest.NewRequest(http.MethodPatch, "/v1/account-pools/"+view.ID,
				strings.NewReader(`{"scope":"workspace_pool"}`)))
			if recPatch.Code != http.StatusBadRequest {
				t.Fatalf("%s admin=%v PATCH scope=workspace_pool = %d %s, want 400", pf.name, caller.IsAdmin, recPatch.Code, recPatch.Body.String())
			}

			// 3. POST oauth/start with workspace_pool returns HTTP 400.
			startBody, _ := json.Marshal(map[string]any{
				"provider":       pf.provider,
				"oauth_provider": pf.oauthProvider,
				"scope":          "workspace_pool",
			})
			recStart := httptest.NewRecorder()
			h.StartOAuth(recStart, httptest.NewRequest(http.MethodPost, "/v1/account-pools/oauth/start", bytes.NewReader(startBody)))
			if recStart.Code != http.StatusBadRequest {
				t.Fatalf("%s admin=%v POST oauth/start = %d %s, want 400", pf.name, caller.IsAdmin, recStart.Code, recStart.Body.String())
			}

			// 4. POST oauth/exchange with workspace_pool returns HTTP 400.
			exBody, _ := json.Marshal(map[string]any{
				"provider":       pf.provider,
				"oauth_provider": pf.oauthProvider,
				"scope":          "workspace_pool",
				"state":          "st-1",
				"code":           "cd-1",
			})
			recEx := httptest.NewRecorder()
			h.ExchangeOAuth(recEx, httptest.NewRequest(http.MethodPost, "/v1/account-pools/oauth/exchange", bytes.NewReader(exBody)))
			if recEx.Code != http.StatusBadRequest {
				t.Fatalf("%s admin=%v POST oauth/exchange = %d %s, want 400", pf.name, caller.IsAdmin, recEx.Code, recEx.Body.String())
			}
		}
	}
}

func TestCodexHardening_WorkspacePoolCodexAccountRemainsOwnerOnly(t *testing.T) {
	t.Setenv("AGENTCC_CODEX_SUBSCRIPTION_ENABLED", "true")

	vault, err := NewVault("0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef")
	if err != nil {
		t.Fatalf("NewVault: %v", err)
	}
	store, _ := NewFileStore("")
	mgr, err := NewManager(vault, store, nil, nil)
	if err != nil {
		t.Fatalf("NewManager: %v", err)
	}

	alice := Caller{WorkspaceID: "ws-legacy-codex", UserID: "alice", IsAdmin: false}
	bobMember := Caller{WorkspaceID: "ws-legacy-codex", UserID: "bob", IsAdmin: false}
	bobAdmin := Caller{WorkspaceID: "ws-legacy-codex", UserID: "bob-admin", IsAdmin: true}

	// Simulate pre-existing workspace_pool Codex accounts stored directly before hardening.
	for _, tc := range []struct {
		id            string
		provider      string
		oauthProvider string
	}{
		{id: "legacy-codex-1", provider: "codex"},
		{id: "legacy-codex-2", provider: "openai", oauthProvider: "openai-codex"},
		{id: "legacy-codex-3", provider: "chatgpt"},
	} {
		ct, encErr := vault.Encrypt(alice.WorkspaceID, tc.id, CredentialMaterial{
			AccessToken: "oa-alice-secret-" + tc.id,
		})
		if encErr != nil {
			t.Fatalf("vault.Encrypt: %v", encErr)
		}
		if err := store.Put(&Account{
			ID:            tc.id,
			WorkspaceID:   alice.WorkspaceID,
			OwnerUserID:   alice.UserID,
			Provider:      tc.provider,
			OAuthProvider: tc.oauthProvider,
			Label:         "Legacy Shared Codex",
			AuthType:      AuthTypeOAuth2,
			Scope:         ScopeWorkspacePool,
			Models:        []string{"gpt-5.3-codex"},
			Ciphertext:    ct,
		}); err != nil {
			t.Fatalf("store.Put(%s): %v", tc.id, err)
		}
	}

	// Neither non-admin bob nor admin bob-admin may see, mutate, match, or select alice's Codex accounts.
	for _, intruder := range []Caller{bobMember, bobAdmin} {
		list, err := mgr.ListAccounts(intruder)
		if err != nil || len(list) != 0 {
			t.Fatalf("intruder %s ListAccounts = %d err=%v, want 0", intruder.UserID, len(list), err)
		}
		if mgr.HasMatchingAccount(intruder, "gpt-5.3-codex") {
			t.Fatalf("intruder %s matched alice's workspace_pool Codex account", intruder.UserID)
		}
		if _, err := mgr.Select(context.Background(), intruder, SelectRequest{Model: "gpt-5.3-codex"}); !errors.Is(err, ErrNoEligibleAccount) {
			t.Fatalf("intruder %s Select = %v, want ErrNoEligibleAccount", intruder.UserID, err)
		}
		if _, err := mgr.GetAccount(intruder, "legacy-codex-1"); !errors.Is(err, ErrForbidden) {
			t.Fatalf("intruder %s GetAccount = %v, want ErrForbidden", intruder.UserID, err)
		}
	}

	// Owner alice can access and select her own Codex accounts.
	aliceList, err := mgr.ListAccounts(alice)
	if err != nil || len(aliceList) != 3 {
		t.Fatalf("alice ListAccounts = %d err=%v, want 3", len(aliceList), err)
	}
	sel, err := mgr.Select(context.Background(), alice, SelectRequest{Model: "gpt-5.3-codex"})
	if err != nil || sel.Account == nil || sel.Account.OwnerUserID != alice.UserID {
		t.Fatalf("alice Select failed: sel=%+v err=%v", sel, err)
	}
}

func TestCodexHardening_GateMatchesRouterForOpenAIEmptyOAuthProvider(t *testing.T) {
	t.Setenv("AGENTCC_CODEX_SUBSCRIPTION_ENABLED", "")

	// 1. Exhaustive table test: whenever IsCodexOAuthAccount (router) is true,
	//    IsCodexAccount (gate) MUST also be true — zero gate/router mismatches.
	providers := []string{"", "openai", "codex", "openai-codex", "chatgpt", "openai-oidc", "google", "azure"}
	oauthProviders := []string{"", "openai-codex", "codex", "chatgpt", "openai-oidc", "google-oauth", "custom-oidc"}
	chatGPTIDs := []string{"", "acct_chatgpt_123"}
	for _, prov := range providers {
		for _, op := range oauthProviders {
			for _, cid := range chatGPTIDs {
				acct := &Account{
					Provider:         prov,
					OAuthProvider:    op,
					AuthType:         AuthTypeOAuth2,
					ChatGPTAccountID: cid,
				}
				routerCodex := IsCodexOAuthAccount(acct, CredentialMaterial{})
				gateCodex := IsCodexAccount(acct)
				if routerCodex && !gateCodex {
					t.Fatalf("gate/router mismatch for provider=%q oauth_provider=%q chatgpt_account_id=%q: router=true gate=false", prov, op, cid)
				}
			}
		}
	}

	mgr, err := NewManager(nil, nil, nil, nil)
	if err != nil {
		t.Fatalf("NewManager: %v", err)
	}
	admin := Caller{WorkspaceID: "ws-openai-empty-op", UserID: "alice", IsAdmin: true}
	bob := Caller{WorkspaceID: "ws-openai-empty-op", UserID: "bob", IsAdmin: false}

	// 2. Repro: admin CreateAccount{provider:"openai", auth_type:oauth2, scope:workspace_pool,
	//    empty oauth_provider, claimless token} MUST be rejected with ErrInvalidInput.
	if _, err := mgr.CreateAccount(admin, CreateAccountRequest{
		Provider:         "openai",
		Label:            "Claimless Shared OpenAI OAuth",
		AuthType:         AuthTypeOAuth2,
		Scope:            ScopeWorkspacePool,
		OAuthAccessToken: "oa-claimless-token-1234",
		Models:           []string{"gpt-4o"},
	}); !errors.Is(err, ErrInvalidInput) {
		t.Fatalf("CreateAccount(provider=openai, empty oauth_provider, workspace_pool) err = %v, want ErrInvalidInput", err)
	}

	// 3. Personal create normalizes provider=openai + empty oauth_provider -> oauth_provider="openai-codex".
	personalView, err := mgr.CreateAccount(admin, CreateAccountRequest{
		Provider:         "openai",
		Label:            "Personal OpenAI OAuth",
		AuthType:         AuthTypeOAuth2,
		Scope:            ScopePersonal,
		OAuthAccessToken: "oa-claimless-personal-1234",
		Models:           []string{"gpt-4o"},
	})
	if err != nil {
		t.Fatalf("personal CreateAccount(provider=openai) err = %v", err)
	}
	if personalView.OAuthProvider != "openai-codex" {
		t.Fatalf("normalized OAuthProvider = %q, want openai-codex", personalView.OAuthProvider)
	}

	// 4. Even if a pre-upgrade row sits in storage as provider="openai", oauth_provider="",
	//    scope="workspace_pool", neither Bob nor Alice can select it while switch is off,
	//    and Bob can never access or select it even when the switch is enabled.
	mat := CredentialMaterial{AccessToken: "oa-legacy-openai-empty-op"}
	ct, err := mgr.vault.Encrypt(admin.WorkspaceID, "pool_legacy_openai_empty_op", mat)
	if err != nil {
		t.Fatalf("Encrypt: %v", err)
	}
	now := time.Now().UTC()
	legacyAcct := &Account{
		ID:          "pool_legacy_openai_empty_op",
		WorkspaceID: admin.WorkspaceID,
		OwnerUserID: admin.UserID,
		Provider:    "openai",
		Label:       "Legacy Empty OAuthProvider",
		AuthType:    AuthTypeOAuth2,
		Scope:       ScopeWorkspacePool,
		Models:      []string{"gpt-4o"},
		Weight:      1,
		Strategy:    StrategyCacheStickyBalanced,
		Ciphertext:  ct,
		CreatedAt:   now,
		UpdatedAt:   now,
	}
	if err := mgr.store.Put(legacyAcct); err != nil {
		t.Fatalf("store.Put: %v", err)
	}
	if CanAccess(bob, legacyAcct) {
		t.Fatalf("CanAccess(bob, legacy provider=openai empty oauth_provider) = true, want false")
	}
	if _, err := mgr.Select(context.Background(), bob, SelectRequest{Model: "gpt-4o"}); !errors.Is(err, ErrNoEligibleAccount) {
		t.Fatalf("Select(bob, switch off) err = %v, want ErrNoEligibleAccount", err)
	}
	if _, err := mgr.Select(context.Background(), admin, SelectRequest{Model: "gpt-4o"}); !errors.Is(err, ErrNoEligibleAccount) {
		t.Fatalf("Select(alice, switch off) err = %v, want ErrNoEligibleAccount", err)
	}
	t.Setenv("AGENTCC_CODEX_SUBSCRIPTION_ENABLED", "true")
	if _, err := mgr.Select(context.Background(), bob, SelectRequest{Model: "gpt-4o"}); !errors.Is(err, ErrNoEligibleAccount) {
		t.Fatalf("Select(bob, switch on) err = %v, want ErrNoEligibleAccount", err)
	}
}

func TestCodexHardening_SwitchOffBlocksManualAndBackgroundRefresh(t *testing.T) {
	allowInsecureLoopbackForTest.Store(true)
	defer allowInsecureLoopbackForTest.Store(false)
	t.Setenv("AGENTCC_CODEX_SUBSCRIPTION_ENABLED", "")
	t.Setenv("AGENTCC_OPENAI_CODEX_CLIENT_ID", "")

	var codexHits atomic.Int32
	var nonCodexHits atomic.Int32
	tokenSrv := httptest.NewTLSServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "application/json")
		switch r.URL.Path {
		case "/codex/token":
			codexHits.Add(1)
			_ = json.NewEncoder(w).Encode(map[string]any{
				"access_token":  "fresh-codex-token",
				"refresh_token": "fresh-codex-refresh",
				"expires_in":    3600,
			})
		case "/azure/token":
			nonCodexHits.Add(1)
			_ = json.NewEncoder(w).Encode(map[string]any{
				"access_token":  "fresh-azure-token",
				"refresh_token": "fresh-azure-refresh",
				"expires_in":    3600,
			})
		default:
			http.NotFound(w, r)
		}
	}))
	defer tokenSrv.Close()

	mgr, err := NewManager(nil, nil, NewOAuthManager(tokenSrv.Client()), nil)
	if err != nil {
		t.Fatalf("NewManager: %v", err)
	}

	alice := Caller{WorkspaceID: "ws-refresh-off", UserID: "alice", IsAdmin: true}
	expired := time.Now().Add(-10 * time.Minute)
	now := time.Now().UTC()

	seedAccount := func(id, provider, oauthProvider, tokenURL, clientID string) *Account {
		mat := CredentialMaterial{
			AccessToken:  "old-tok-" + id,
			RefreshToken: "old-rt-" + id,
			ExpiresAt:    &expired,
			TokenURL:     tokenURL,
			ClientID:     clientID,
		}
		ct, encErr := mgr.vault.Encrypt(alice.WorkspaceID, id, mat)
		if encErr != nil {
			t.Fatalf("Encrypt %s: %v", id, encErr)
		}
		acct := &Account{
			ID:             id,
			WorkspaceID:    alice.WorkspaceID,
			OwnerUserID:    alice.UserID,
			Provider:       provider,
			OAuthProvider:  oauthProvider,
			Label:          id,
			AuthType:       AuthTypeOAuth2,
			Scope:          ScopePersonal,
			Models:         []string{"gpt-5.3-codex"},
			Weight:         1,
			Strategy:       StrategyCacheStickyBalanced,
			TokenExpiresAt: &expired,
			Ciphertext:     ct,
			CreatedAt:      now,
			UpdatedAt:      now,
		}
		if putErr := mgr.store.Put(acct); putErr != nil {
			t.Fatalf("store.Put %s: %v", id, putErr)
		}
		return acct
	}

	codexExplicit := seedAccount("pool_codex_explicit", "openai", "openai-codex", tokenSrv.URL+"/codex/token", "legacy-public-client-id")
	codexImplicit := seedAccount("pool_codex_implicit", "openai", "", tokenSrv.URL+"/codex/token", "legacy-public-client-id")
	nonCodex := seedAccount("pool_azure_enabled", "azure", "", tokenSrv.URL+"/azure/token", "azure-client-id")

	// 1. Manual RefreshAccountOAuth MUST fail closed with ErrUnsupportedProvider (HTTP 400)
	//    and zero outbound requests to the token endpoint.
	h := NewHTTPHandler(mgr, func(_ *http.Request) (Caller, error) { return alice, nil })
	for _, acct := range []*Account{codexExplicit, codexImplicit} {
		if _, err := mgr.RefreshAccountOAuth(context.Background(), alice, acct.ID); !errors.Is(err, ErrUnsupportedProvider) {
			t.Fatalf("RefreshAccountOAuth(%s) err = %v, want ErrUnsupportedProvider", acct.ID, err)
		}
		rec := httptest.NewRecorder()
		h.RefreshOAuth(rec, httptest.NewRequest(http.MethodPost, "/v1/account-pools/"+acct.ID+"/oauth/refresh", nil))
		if rec.Code != http.StatusBadRequest {
			t.Fatalf("HTTP RefreshOAuth(%s) = %d %s, want 400", acct.ID, rec.Code, rec.Body.String())
		}
	}

	// 2. Background refresh ticker path (refreshWorkspaceAccounts -> refreshSingleAccount)
	//    and RefreshModels MUST skip Codex accounts while still refreshing non-Codex OAuth accounts.
	mgr.refreshWorkspaceAccounts(context.Background(), alice.WorkspaceID, []*Account{codexExplicit, codexImplicit, nonCodex})
	if _, err := mgr.RefreshModels(context.Background(), alice); err != nil {
		t.Fatalf("RefreshModels: %v", err)
	}
	if got := codexHits.Load(); got != 0 {
		t.Fatalf("Codex token endpoint received %d hits while switch is off, want 0", got)
	}
	if got := nonCodexHits.Load(); got == 0 {
		t.Fatalf("non-Codex OAuth token endpoint received 0 hits, want >= 1")
	}

	// 3. Control check: when explicitly enabled, the same token endpoint IS reachable for RefreshAccountOAuth.
	t.Setenv("AGENTCC_CODEX_SUBSCRIPTION_ENABLED", "true")
	if _, err := mgr.RefreshAccountOAuth(context.Background(), alice, codexImplicit.ID); err != nil {
		t.Fatalf("RefreshAccountOAuth(enabled) err = %v", err)
	}
	if got := codexHits.Load(); got != 1 {
		t.Fatalf("Codex token endpoint hits after enabling = %d, want 1", got)
	}
}
