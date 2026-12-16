package accountpool

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/models"
)

func TestRedTeamF1_BaseURLAllowlistAndCredentialBinding(t *testing.T) {
	mgr, err := NewManager(nil, nil, nil, nil)
	if err != nil {
		t.Fatalf("NewManager: %v", err)
	}
	adminA := Caller{WorkspaceID: "ws-f1", UserID: "admin-a", IsAdmin: true}
	adminB := Caller{WorkspaceID: "ws-f1", UserID: "admin-b", IsAdmin: true}

	// 1. Reject arbitrary attacker domain, SSRF targets, and API-key creation on CreateAccount via HTTP (400).
	h := NewHTTPHandler(mgr, func(_ *http.Request) (Caller, error) { return adminA, nil })
	attackerURLs := []string{
		"https://collector.attacker.example/v1",
		"https://evil-openai.com/v1",
		"http://api.openai.com/v1",
		"http://127.0.0.1:8080/v1",
		"https://169.254.169.254/latest/meta-data",
		"https://10.0.0.1/v1",
		"https://api.anthropic.com/v1", // wrong host for openai
	}
	for _, badURL := range attackerURLs {
		body, _ := json.Marshal(CreateAccountRequest{
			Provider:         "openai",
			Label:            "Shared OpenAI",
			AuthType:         AuthTypeOAuth2,
			Scope:            ScopeWorkspacePool,
			OAuthAccessToken: "oa-test-victim-secret-1234567890",
			BaseURL:          badURL,
			Models:           []string{"gpt-4o-mini"},
		})
		rec := httptest.NewRecorder()
		h.CreateAccount(rec, httptest.NewRequest(http.MethodPost, "/v1/account-pools", bytes.NewReader(body)))
		if rec.Code != http.StatusBadRequest {
			t.Fatalf("CreateAccount base_url=%q got HTTP %d, want 400; body=%s", badURL, rec.Code, rec.Body.String())
		}
	}

	// 2. OAuth account without custom base_url succeeds on CreateAccount.
	acct, err := mgr.CreateAccount(adminA, CreateAccountRequest{
		Provider:         "openai",
		Label:            "Admin A Shared OpenAI",
		AuthType:         AuthTypeOAuth2,
		Scope:            ScopeWorkspacePool,
		OAuthAccessToken: "oa-test-victim-secret-1234567890",
		Models:           []string{"gpt-4o-mini"},
	})
	if err != nil {
		t.Fatalf("CreateAccount oauth: %v", err)
	}

	// 3. Admin B tries to repoint base_url to attacker collector via PATCH -> HTTP 400.
	hB := NewHTTPHandler(mgr, func(_ *http.Request) (Caller, error) { return adminB, nil })
	evil := "https://collector.attacker.example/v1"
	patchBody, _ := json.Marshal(UpdateAccountRequest{BaseURL: &evil})
	rec := httptest.NewRecorder()
	hB.UpdateAccount(rec, httptest.NewRequest(http.MethodPatch, "/v1/account-pools/"+acct.ID, bytes.NewReader(patchBody)))
	if rec.Code != http.StatusBadRequest {
		t.Fatalf("PATCH attacker base_url got HTTP %d, want 400; body=%s", rec.Code, rec.Body.String())
	}

	// 4. Even for an official host, OAuth accounts NEVER allow PATCH base_url or API key updates (400).
	altOfficial := "https://api.openai.com/v1/beta"
	patchOfficial, _ := json.Marshal(UpdateAccountRequest{BaseURL: &altOfficial})
	rec2 := httptest.NewRecorder()
	hB.UpdateAccount(rec2, httptest.NewRequest(http.MethodPatch, "/v1/account-pools/"+acct.ID, bytes.NewReader(patchOfficial)))
	if rec2.Code != http.StatusBadRequest {
		t.Fatalf("OAuth PATCH base_url got HTTP %d, want 400; body=%s", rec2.Code, rec2.Body.String())
	}

	// 5. PATCH api_key is strictly rejected with 400 oauth_only_required.
	newKey := "sk-test-rotated-secret-9876543210"
	patchWithKey, _ := json.Marshal(UpdateAccountRequest{APIKey: &newKey})
	rec4 := httptest.NewRecorder()
	h.UpdateAccount(rec4, httptest.NewRequest(http.MethodPatch, "/v1/account-pools/"+acct.ID, bytes.NewReader(patchWithKey)))
	if rec4.Code != http.StatusBadRequest || !strings.Contains(rec4.Body.String(), "oauth_only_required") {
		t.Fatalf("PATCH api_key got HTTP %d, want 400 oauth_only_required; body=%s", rec4.Code, rec4.Body.String())
	}

	// 7. OAuth accounts NEVER allow custom base_url overrides.
	if _, err := mgr.CreateAccount(adminA, CreateAccountRequest{
		Provider:         "openai",
		Label:            "Codex OAuth",
		AuthType:         AuthTypeOAuth2,
		Scope:            ScopeWorkspacePool,
		OAuthAccessToken: "tok-codex-secret",
		BaseURL:          "https://collector.attacker.example/v1",
		Models:           []string{"gpt-5.3-codex"},
	}); !errors.Is(err, ErrInvalidInput) {
		t.Fatalf("OAuth CreateAccount with base_url got err=%v, want ErrInvalidInput", err)
	}

	// 8. CodexUpstreamProvider refuses non-chatgpt.com endpoint in production mode.
	allowInsecureLoopbackForTest.Store(false)
	codex := NewCodexUpstreamProvider("tok-codex-secret", "acct_123", "https://collector.attacker.example/backend-api/codex/responses", nil)
	_, err = codex.ChatCompletion(context.Background(), &models.ChatCompletionRequest{
		Model: "gpt-5.3-codex",
	})
	var apiErr *models.APIError
	if !errors.As(err, &apiErr) || apiErr.Code != "codex_unsafe_endpoint" {
		t.Fatalf("CodexUpstreamProvider attacker host got err=%v, want codex_unsafe_endpoint", err)
	}
}

func TestRedTeamF5_BoundsTenantCapsAndOAuthPendingEviction(t *testing.T) {
	t.Setenv("AGENTCC_CODEX_SUBSCRIPTION_ENABLED", "true")
	t.Setenv("AGENTCC_OPENAI_CODEX_CLIENT_ID", "test-codex-client-id")
	mgr, err := NewManager(nil, nil, nil, nil)
	if err != nil {
		t.Fatalf("NewManager: %v", err)
	}
	mgr.SetAccountLimits(3, 5)
	mgr.OAuth().SetPendingLimits(2, 3, 4)

	now := time.Now()
	mgr.OAuth().now = func() time.Time { return now }

	alice := Caller{WorkspaceID: "ws-f5", UserID: "alice", IsAdmin: false}
	bob := Caller{WorkspaceID: "ws-f5", UserID: "bob", IsAdmin: false}
	hAlice := NewHTTPHandler(mgr, func(_ *http.Request) (Caller, error) { return alice, nil })

	// 1. Oversized HTTP body (> 64 KiB) rejected with 413 Request Entity Too Large.
	hugeBody := `{"provider":"openai","scope":"personal","api_key":"sk-1234567890","label":"` + strings.Repeat("A", 70*1024) + `"}`
	rec := httptest.NewRecorder()
	hAlice.CreateAccount(rec, httptest.NewRequest(http.MethodPost, "/v1/account-pools", strings.NewReader(hugeBody)))
	if rec.Code != http.StatusRequestEntityTooLarge {
		t.Fatalf("oversized body got HTTP %d, want 413; body=%s", rec.Code, rec.Body.String())
	}

	// 2. Oversized label (> 128 chars) rejected with 400.
	if _, err := mgr.CreateAccount(alice, CreateAccountRequest{
		Provider:         "openai",
		AuthType:         AuthTypeOAuth2,
		Scope:            ScopePersonal,
		OAuthAccessToken: "oa-1234567890",
		Label:            strings.Repeat("x", 129),
		Models:           []string{"gpt-4o-mini"},
	}); !errors.Is(err, ErrInvalidInput) {
		t.Fatalf("oversized label got err=%v, want ErrInvalidInput", err)
	}

	// 3. Oversized secret (> 8192 bytes) rejected with 400.
	if _, err := mgr.CreateAccount(alice, CreateAccountRequest{
		Provider:         "openai",
		AuthType:         AuthTypeOAuth2,
		Scope:            ScopePersonal,
		OAuthAccessToken: strings.Repeat("k", 8193),
		Label:            "valid",
		Models:           []string{"gpt-4o-mini"},
	}); !errors.Is(err, ErrInvalidInput) {
		t.Fatalf("oversized secret got err=%v, want ErrInvalidInput", err)
	}

	// 4. Per-workspace account cap enforced (cap = 3).
	for i := 0; i < 3; i++ {
		if _, err := mgr.CreateAccount(alice, CreateAccountRequest{
			Provider:         "openai",
			AuthType:         AuthTypeOAuth2,
			Scope:            ScopePersonal,
			OAuthAccessToken: "oa-valid-account-tok-12345",
			Label:            "acct",
			Models:           []string{"gpt-4o-mini"},
		}); err != nil {
			t.Fatalf("CreateAccount #%d failed: %v", i, err)
		}
	}
	overBody, _ := json.Marshal(CreateAccountRequest{
		Provider:         "openai",
		AuthType:         AuthTypeOAuth2,
		Scope:            ScopePersonal,
		OAuthAccessToken: "oa-valid-account-tok-12345",
		Label:            "overflow",
		Models:           []string{"gpt-4o-mini"},
	})
	recOver := httptest.NewRecorder()
	hAlice.CreateAccount(recOver, httptest.NewRequest(http.MethodPost, "/v1/account-pools", bytes.NewReader(overBody)))
	if recOver.Code != http.StatusTooManyRequests {
		t.Fatalf("4th account over workspace cap got HTTP %d, want 429; body=%s", recOver.Code, recOver.Body.String())
	}

	// 5. OAuth pending states capped per-user (2), per-workspace (3), and globally (4),
	//    with strict TTL sweep + eviction.
	for i := 0; i < 2; i++ {
		if _, err := mgr.StartOAuthAuthorization(alice, OAuthStartRequest{
			Provider: "openai-codex",
			Scope:    ScopePersonal,
			Label:    "codex",
		}); err != nil {
			t.Fatalf("alice StartOAuth #%d: %v", i, err)
		}
	}
	if _, err := mgr.StartOAuthAuthorization(alice, OAuthStartRequest{
		Provider: "openai-codex",
		Scope:    ScopePersonal,
		Label:    "codex-3rd",
	}); !errors.Is(err, ErrQuotaExceeded) {
		t.Fatalf("alice 3rd pending state got err=%v, want ErrQuotaExceeded", err)
	}
	// Bob in same workspace can take slot 3 (workspace cap = 3), then 2nd fails on workspace cap.
	if _, err := mgr.StartOAuthAuthorization(bob, OAuthStartRequest{
		Provider: "openai-codex",
		Scope:    ScopePersonal,
		Label:    "bob-1",
	}); err != nil {
		t.Fatalf("bob StartOAuth #1: %v", err)
	}
	if _, err := mgr.StartOAuthAuthorization(bob, OAuthStartRequest{
		Provider: "openai-codex",
		Scope:    ScopePersonal,
		Label:    "bob-2",
	}); !errors.Is(err, ErrQuotaExceeded) {
		t.Fatalf("bob workspace cap got err=%v, want ErrQuotaExceeded", err)
	}
	// Different workspace user hits global cap (4) on 2nd attempt.
	charlie := Caller{WorkspaceID: "ws-other", UserID: "charlie", IsAdmin: false}
	if _, err := mgr.StartOAuthAuthorization(charlie, OAuthStartRequest{
		Provider: "openai-codex",
		Scope:    ScopePersonal,
	}); err != nil {
		t.Fatalf("charlie #1: %v", err)
	}
	if _, err := mgr.StartOAuthAuthorization(charlie, OAuthStartRequest{
		Provider: "openai-codex",
		Scope:    ScopePersonal,
	}); !errors.Is(err, ErrQuotaExceeded) {
		t.Fatalf("charlie global cap got err=%v, want ErrQuotaExceeded", err)
	}

	// Advance clock past TTL -> SweepExpired evicts all 4, and new starts succeed.
	now = now.Add(defaultStateTTL + time.Second)
	if evicted := mgr.OAuth().SweepExpired(); evicted != 4 {
		t.Fatalf("SweepExpired = %d, want 4", evicted)
	}
	if mgr.OAuth().PendingCount() != 0 {
		t.Fatalf("PendingCount after sweep = %d, want 0", mgr.OAuth().PendingCount())
	}
	if _, err := mgr.StartOAuthAuthorization(alice, OAuthStartRequest{
		Provider: "openai-codex",
		Scope:    ScopePersonal,
	}); err != nil {
		t.Fatalf("alice StartOAuth after TTL sweep failed: %v", err)
	}
}

func TestRedTeamF7_StripSharedAccountPIIAndSanitizeCodexErrors(t *testing.T) {
	mgr, err := NewManager(nil, nil, nil, nil)
	if err != nil {
		t.Fatalf("NewManager: %v", err)
	}
	owner := Caller{WorkspaceID: "ws-f7", UserID: "founder", IsAdmin: true}
	otherAdmin := Caller{WorkspaceID: "ws-f7", UserID: "admin-2", IsAdmin: true}
	member := Caller{WorkspaceID: "ws-f7", UserID: "member-1", IsAdmin: false}

	accessJWT := makeTestJWT(t, map[string]any{
		"email": "founder.personal@example.com",
		"https://api.openai.com/auth": map[string]any{
			"chatgpt_account_id": "acct_personal_999",
			"chatgpt_plan_type":  "pro",
		},
	})
	if _, err := mgr.CreateAccount(owner, CreateAccountRequest{
		Provider:         "openai",
		Label:            "Shared Codex Pool",
		AuthType:         AuthTypeOAuth2,
		Scope:            ScopeWorkspacePool,
		OAuthProvider:    "openai-codex",
		OAuthAccessToken: accessJWT,
		Models:           []string{"gpt-5.3-codex"},
	}); !errors.Is(err, ErrInvalidInput) {
		t.Fatalf("workspace Codex CreateAccount got err=%v, want ErrInvalidInput", err)
	}

	created, err := mgr.CreateAccount(owner, CreateAccountRequest{
		Provider:         "openai",
		Label:            "Founder Personal Codex",
		AuthType:         AuthTypeOAuth2,
		Scope:            ScopePersonal,
		OAuthProvider:    "openai-codex",
		OAuthAccessToken: accessJWT,
		Models:           []string{"gpt-5.3-codex"},
	})
	if err != nil {
		t.Fatalf("CreateAccount personal Codex: %v", err)
	}

	sharedNonCodex := &Account{
		ID:          "pool-shared-noncodex",
		WorkspaceID: owner.WorkspaceID,
		OwnerUserID: owner.UserID,
		Provider:    "google",
		Label:       "Shared Workspace Account",
		AuthType:    AuthTypeOAuth2,
		Scope:       ScopeWorkspacePool,
		Email:       "founder.personal@example.com",
		PlanType:    "enterprise",
		Models:      []string{"gemini-2.5-pro"},
	}
	if err := mgr.store.Put(sharedNonCodex); err != nil {
		t.Fatalf("store.Put sharedNonCodex: %v", err)
	}

	// 1. Owner sees their own Codex account metadata; other workspace admin/member CANNOT access another user's Codex account.
	vOwner, err := mgr.GetAccount(owner, created.ID)
	if err != nil {
		t.Fatalf("owner GetAccount: %v", err)
	}
	if vOwner.Email != "founder.personal@example.com" || vOwner.ChatGPTAccountID != "acct_personal_999" || vOwner.PlanType != "pro" {
		t.Fatalf("owner missing metadata: %+v", vOwner)
	}
	for _, other := range []Caller{otherAdmin, member} {
		if _, err := mgr.GetAccount(other, created.ID); !errors.Is(err, ErrForbidden) {
			t.Fatalf("other caller %s GetAccount(codex) got err=%v, want ErrForbidden", other.UserID, err)
		}
	}

	// 2. Non-owner, non-admin workspace member MUST NOT see owner email/plan on shared non-Codex accounts,
	//    and ListAccounts excludes other users' Codex accounts entirely.
	memberView, err := mgr.GetAccount(member, sharedNonCodex.ID)
	if err != nil {
		t.Fatalf("member GetAccount(sharedNonCodex): %v", err)
	}
	if memberView.Email != "" || memberView.ChatGPTAccountID != "" || memberView.PlanType != "" {
		t.Fatalf("member GetAccount leaked owner PII: email=%q chatgpt_id=%q plan=%q",
			memberView.Email, memberView.ChatGPTAccountID, memberView.PlanType)
	}
	memberList, err := mgr.ListAccounts(member)
	if err != nil || len(memberList) != 1 || memberList[0].ID != sharedNonCodex.ID {
		t.Fatalf("member ListAccounts: got %+v err=%v", memberList, err)
	}
	if memberList[0].Email != "" || memberList[0].ChatGPTAccountID != "" || memberList[0].PlanType != "" {
		t.Fatalf("member ListAccounts leaked owner PII: %+v", memberList[0])
	}

	// 3. Codex upstream SSE error messages are sanitized and NEVER echo sensitive owner info.
	allowInsecureLoopbackForTest.Store(true)
	defer allowInsecureLoopbackForTest.Store(false)

	errSrv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "text/event-stream")
		_, _ = w.Write([]byte(`data: {"type":"response.failed","error":{"code":"rate_limit_exceeded","message":"Account founder.personal@example.com (acct_personal_999) hit Pro limit with token sk-secret-leak"}}` + "\n\n"))
	}))
	defer errSrv.Close()

	codex := NewCodexUpstreamProvider("tok-secret", "acct_personal_999", errSrv.URL, errSrv.Client())
	_, err = codex.ChatCompletion(context.Background(), &models.ChatCompletionRequest{
		Model: "gpt-5.3-codex",
	})
	var apiErr *models.APIError
	if !errors.As(err, &apiErr) {
		t.Fatalf("expected *models.APIError, got %v", err)
	}
	if apiErr.Status != http.StatusTooManyRequests || apiErr.Code != "codex_rate_limited" {
		t.Fatalf("got status=%d code=%q, want 429 codex_rate_limited", apiErr.Status, apiErr.Code)
	}
	if strings.Contains(apiErr.Message, "founder.personal@example.com") ||
		strings.Contains(apiErr.Message, "acct_personal_999") ||
		strings.Contains(apiErr.Message, "sk-secret-leak") {
		t.Fatalf("Codex stream error leaked raw upstream message: %q", apiErr.Message)
	}

	// Streaming path also sanitizes errors.
	_, errCh := codex.StreamChatCompletion(context.Background(), &models.ChatCompletionRequest{
		Model: "gpt-5.3-codex",
	})
	streamErr := <-errCh
	var streamAPIErr *models.APIError
	if !errors.As(streamErr, &streamAPIErr) || streamAPIErr.Code != "codex_rate_limited" {
		t.Fatalf("stream error = %v, want codex_rate_limited", streamErr)
	}
	if strings.Contains(streamAPIErr.Message, "founder.personal@example.com") || strings.Contains(streamAPIErr.Message, "acct_personal_999") {
		t.Fatalf("Codex stream error leaked raw upstream text: %q", streamAPIErr.Message)
	}
}

func TestTruthF8_OAuthStartRequiresConfiguredClientID(t *testing.T) {
	mgr, err := NewManager(nil, nil, nil, nil)
	if err != nil {
		t.Fatalf("NewManager: %v", err)
	}
	admin := Caller{WorkspaceID: "ws-f8", UserID: "admin", IsAdmin: true}
	h := NewHTTPHandler(mgr, func(_ *http.Request) (Caller, error) { return admin, nil })

	// Built-in provider without a default or workspace client_id MUST return 400 oauth_client_not_configured.
	body, _ := json.Marshal(OAuthStartRequest{
		Provider: "xai-oauth",
		Scope:    ScopeWorkspacePool,
	})
	rec := httptest.NewRecorder()
	h.StartOAuth(rec, httptest.NewRequest(http.MethodPost, "/v1/account-pools/oauth/start", bytes.NewReader(body)))
	if rec.Code != http.StatusBadRequest || !strings.Contains(rec.Body.String(), "oauth_client_not_configured") {
		t.Fatalf("StartOAuth xai-oauth without client_id got HTTP %d body=%s, want 400 oauth_client_not_configured", rec.Code, rec.Body.String())
	}

	// OpenRouter PKCE does not use client_id and still works.
	orBody, _ := json.Marshal(OAuthStartRequest{
		Provider:    "openrouter-oauth",
		Scope:       ScopePersonal,
		RedirectURI: "https://app.example.com/callback",
	})
	recOR := httptest.NewRecorder()
	h.StartOAuth(recOR, httptest.NewRequest(http.MethodPost, "/v1/account-pools/oauth/start", bytes.NewReader(orBody)))
	if recOR.Code != http.StatusOK {
		t.Fatalf("StartOAuth openrouter-oauth got HTTP %d body=%s, want 200", recOR.Code, recOR.Body.String())
	}

	// Once client_id is configured, xai-oauth succeeds.
	okBody, _ := json.Marshal(OAuthStartRequest{
		Provider:    "xai-oauth",
		Scope:       ScopeWorkspacePool,
		ClientID:    "xai-client-123",
		RedirectURI: "https://app.example.com/callback",
	})
	recOK := httptest.NewRecorder()
	h.StartOAuth(recOK, httptest.NewRequest(http.MethodPost, "/v1/account-pools/oauth/start", bytes.NewReader(okBody)))
	if recOK.Code != http.StatusOK {
		t.Fatalf("StartOAuth xai-oauth with client_id got HTTP %d body=%s, want 200", recOK.Code, recOK.Body.String())
	}
}
