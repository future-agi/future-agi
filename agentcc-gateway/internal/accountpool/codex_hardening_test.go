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
