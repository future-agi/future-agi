package accountpool

import (
	"bytes"
	"context"
	"crypto/sha256"
	"encoding/base64"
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

func makeTestJWT(t *testing.T, claims map[string]any) string {
	t.Helper()
	hdr := base64.RawURLEncoding.EncodeToString([]byte(`{"alg":"RS256","typ":"JWT"}`))
	raw, err := json.Marshal(claims)
	if err != nil {
		t.Fatalf("marshal claims: %v", err)
	}
	payload := base64.RawURLEncoding.EncodeToString(raw)
	return hdr + "." + payload + ".sig"
}

func TestCodexOAuth_AuthorizeURLAndAliases(t *testing.T) {
	mgr, err := NewManager(nil, nil, nil, nil)
	if err != nil {
		t.Fatalf("NewManager: %v", err)
	}
	admin := Caller{WorkspaceID: "ws-codex", UserID: "founder", IsAdmin: true}

	for _, alias := range []string{"openai", "codex", "chatgpt", "openai-codex", "openai-oidc"} {
		resp, err := mgr.StartOAuthAuthorization(admin, OAuthStartRequest{
			Provider: alias,
			Scope:    ScopeWorkspacePool,
		})
		if err != nil {
			t.Fatalf("StartOAuthAuthorization(%s): %v", alias, err)
		}
		if resp.Provider != "openai-codex" {
			t.Fatalf("alias %s: got provider=%q, want openai-codex", alias, resp.Provider)
		}
		if !resp.NeedsManualCallback {
			t.Fatalf("alias %s: expected NeedsManualCallback=true", alias)
		}
		u, err := url.Parse(resp.AuthorizationURL)
		if err != nil {
			t.Fatalf("parse authorize url: %v", err)
		}
		if u.Scheme != "https" || u.Host != "auth.openai.com" || u.Path != "/oauth/authorize" {
			t.Fatalf("unexpected authorize url base: %s", resp.AuthorizationURL)
		}
		q := u.Query()
		if q.Get("client_id") != DefaultOpenAICodexClientID {
			t.Fatalf("client_id=%q, want %q", q.Get("client_id"), DefaultOpenAICodexClientID)
		}
		if q.Get("redirect_uri") != OpenAICodexDefaultRedirectURI {
			t.Fatalf("redirect_uri=%q, want %q", q.Get("redirect_uri"), OpenAICodexDefaultRedirectURI)
		}
		if q.Get("code_challenge_method") != "S256" || q.Get("code_challenge") == "" {
			t.Fatalf("missing PKCE S256 challenge")
		}
		if q.Get("id_token_add_organizations") != "true" {
			t.Fatalf("missing id_token_add_organizations=true")
		}
		if q.Get("codex_cli_simplified_flow") != "true" {
			t.Fatalf("missing codex_cli_simplified_flow=true")
		}
		if q.Get("originator") != "codex_cli_rs" {
			t.Fatalf("missing originator=codex_cli_rs")
		}
		if q.Get("scope") != "openid profile email offline_access" {
			t.Fatalf("unexpected scope: %q", q.Get("scope"))
		}
	}

	// Custom org client_id can use a hosted HTTPS callback URL.
	customResp, err := mgr.StartOAuthAuthorization(admin, OAuthStartRequest{
		Provider:    "openai-codex",
		ClientID:    "app_custom_org_client",
		RedirectURI: "https://app.example.com/agentcc/account-pools/oauth/callback",
		Scope:       ScopePersonal,
	})
	if err != nil {
		t.Fatalf("custom client start: %v", err)
	}
	if customResp.NeedsManualCallback {
		t.Fatalf("custom hosted redirect should not require manual callback")
	}
	cu, _ := url.Parse(customResp.AuthorizationURL)
	if cu.Query().Get("client_id") != "app_custom_org_client" ||
		cu.Query().Get("redirect_uri") != "https://app.example.com/agentcc/account-pools/oauth/callback" {
		t.Fatalf("unexpected custom client authorize params: %s", customResp.AuthorizationURL)
	}
}

func TestCodexOAuth_ExchangeCallbackAndRefresh(t *testing.T) {
	allowInsecureLoopbackForTest.Store(true)
	defer allowInsecureLoopbackForTest.Store(false)

	idToken := makeTestJWT(t, map[string]any{
		"email": "founder@futureagi.com",
		"https://api.openai.com/auth": map[string]any{
			"chatgpt_account_id": "acct_chatgpt_pro_42",
			"chatgpt_plan_type":  "pro",
		},
	})

	var sawAuthCode, sawRefresh bool
	tokenSrv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if err := r.ParseForm(); err != nil {
			http.Error(w, "bad form", http.StatusBadRequest)
			return
		}
		w.Header().Set("Content-Type", "application/json")
		switch r.Form.Get("grant_type") {
		case "authorization_code":
			sawAuthCode = true
			if r.Form.Get("client_id") != DefaultOpenAICodexClientID {
				t.Errorf("exchange client_id=%q", r.Form.Get("client_id"))
			}
			if r.Form.Get("client_secret") != "" {
				t.Errorf("public Codex PKCE exchange must not send client_secret")
			}
			if r.Form.Get("redirect_uri") != OpenAICodexDefaultRedirectURI {
				t.Errorf("exchange redirect_uri=%q", r.Form.Get("redirect_uri"))
			}
			if r.Form.Get("code_verifier") == "" {
				t.Errorf("missing PKCE code_verifier")
			}
			_ = json.NewEncoder(w).Encode(map[string]any{
				"access_token":  "codex-access-token-v1",
				"refresh_token": "codex-refresh-token-v1",
				"token_type":    "Bearer",
				"id_token":      idToken,
				"expires_in":    3600,
			})
		case "refresh_token":
			sawRefresh = true
			if r.Form.Get("client_id") != DefaultOpenAICodexClientID {
				t.Errorf("refresh client_id=%q", r.Form.Get("client_id"))
			}
			if r.Form.Get("client_secret") != "" {
				t.Errorf("public Codex PKCE refresh must not send client_secret")
			}
			if r.Form.Get("refresh_token") != "codex-refresh-token-v1" {
				t.Errorf("unexpected refresh_token=%q", r.Form.Get("refresh_token"))
			}
			_ = json.NewEncoder(w).Encode(map[string]any{
				"access_token":  "codex-access-token-v2",
				"refresh_token": "codex-refresh-token-v2",
				"token_type":    "Bearer",
				"expires_in":    3600,
			})
		default:
			http.Error(w, "unsupported grant", http.StatusBadRequest)
		}
	}))
	defer tokenSrv.Close()

	oauthMgr := NewOAuthManager(tokenSrv.Client())
	oauthMgr.RegisterProvider(OAuthProviderSpec{
		ID:                 "openai-codex",
		DisplayName:        "OpenAI Codex (ChatGPT Plus / Pro)",
		TargetProvider:     "openai",
		AuthURL:            tokenSrv.URL + "/oauth/authorize",
		TokenURL:           tokenSrv.URL + "/oauth/token",
		DefaultClientID:    DefaultOpenAICodexClientID,
		DefaultRedirectURI: OpenAICodexDefaultRedirectURI,
		DefaultScopes:      []string{"openid", "profile", "email", "offline_access"},
		SupportsPKCE:       true,
	})
	mgr, err := NewManager(nil, nil, oauthMgr, nil)
	if err != nil {
		t.Fatalf("NewManager: %v", err)
	}
	admin := Caller{WorkspaceID: "ws-1", UserID: "user-1", IsAdmin: true}
	other := Caller{WorkspaceID: "ws-1", UserID: "user-2", IsAdmin: true}

	startResp, err := mgr.StartOAuthAuthorization(admin, OAuthStartRequest{
		Provider: "codex",
		Scope:    ScopeWorkspacePool,
		Label:    "Founder Codex Pro",
	})
	if err != nil {
		t.Fatalf("start: %v", err)
	}

	pastedURL := OpenAICodexDefaultRedirectURI + "?code=authcode_xyz&state=" + url.QueryEscape(startResp.State)

	// Different user cannot hijack pending state.
	if _, _, err := mgr.OAuth().ExchangeCallback(context.Background(), other, OAuthExchangeRequest{
		CallbackURL: pastedURL,
	}); !errors.Is(err, ErrForbidden) {
		t.Fatalf("wrong user exchange: got %v, want ErrForbidden", err)
	}

	// Complete via HTTP handler POST /-/account-pools/oauth/exchange.
	h := NewHTTPHandler(mgr, func(_ *http.Request) (Caller, error) { return admin, nil })
	body, _ := json.Marshal(OAuthExchangeRequest{CallbackURL: pastedURL})
	req := httptest.NewRequest(http.MethodPost, "/-/account-pools/oauth/exchange", bytes.NewReader(body))
	rec := httptest.NewRecorder()
	h.ExchangeOAuth(rec, req)
	if rec.Code != http.StatusOK {
		t.Fatalf("ExchangeOAuth status=%d body=%s", rec.Code, rec.Body.String())
	}
	var exResp OAuthCallbackResult
	if err := json.Unmarshal(rec.Body.Bytes(), &exResp); err != nil {
		t.Fatalf("decode exchange resp: %v", err)
	}
	if !sawAuthCode {
		t.Fatalf("expected authorization_code token exchange")
	}
	if exResp.Account == nil {
		t.Fatalf("expected created account")
	}
	if exResp.Account.ChatGPTAccountID != "acct_chatgpt_pro_42" {
		t.Fatalf("chatgpt_account_id=%q, want acct_chatgpt_pro_42", exResp.Account.ChatGPTAccountID)
	}
	if exResp.Account.PlanType != "pro" || exResp.Account.Email != "founder@futureagi.com" {
		t.Fatalf("unexpected metadata: plan=%q email=%q", exResp.Account.PlanType, exResp.Account.Email)
	}
	if len(exResp.Account.Models) == 0 || exResp.Account.Models[0] != "gpt-5.3-codex" {
		t.Fatalf("expected Codex default models, got %v", exResp.Account.Models)
	}

	// Replay must fail (single-use state deletion).
	rec2 := httptest.NewRecorder()
	h.ExchangeOAuth(rec2, httptest.NewRequest(http.MethodPost, "/-/account-pools/oauth/exchange", bytes.NewReader(body)))
	if rec2.Code != http.StatusBadRequest {
		t.Fatalf("replay status=%d, want 400", rec2.Code)
	}

	// Refresh token works with zero client_secret.
	refreshed, err := mgr.RefreshAccountOAuth(context.Background(), admin, exResp.Account.ID)
	if err != nil {
		t.Fatalf("RefreshAccountOAuth: %v", err)
	}
	if !sawRefresh {
		t.Fatalf("expected refresh_token request")
	}
	if refreshed.ID != exResp.Account.ID {
		t.Fatalf("unexpected refreshed account id")
	}
}

func TestCodexUpstream_ChatAndStreamTranslation(t *testing.T) {
	allowInsecureLoopbackForTest.Store(true)
	defer allowInsecureLoopbackForTest.Store(false)

	var gotHeaders http.Header
	var gotBody CodexResponsesRequest

	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		gotHeaders = r.Header.Clone()
		if err := json.NewDecoder(r.Body).Decode(&gotBody); err != nil {
			http.Error(w, "bad body", http.StatusBadRequest)
			return
		}
		w.Header().Set("Content-Type", "text/event-stream")
		flusher, _ := w.(http.Flusher)
		events := []string{
			`{"type":"response.created","response":{"id":"resp_codex_1","model":"gpt-5.3-codex"}}`,
			`{"type":"response.output_text.delta","delta":"Hello "}`,
			`{"type":"response.output_text.delta","delta":"Codex!"}`,
			`{"type":"response.output_item.added","item":{"id":"fc_1","type":"function_call","call_id":"call_abc","name":"run_tests","arguments":""}}`,
			`{"type":"response.function_call_arguments.delta","item_id":"fc_1","delta":"{\"pkg\":\"./...\"}"}`,
			`{"type":"response.completed","response":{"id":"resp_codex_1","model":"gpt-5.3-codex","usage":{"input_tokens":120,"output_tokens":30,"total_tokens":150,"input_tokens_details":{"cached_tokens":80}}}}`,
		}
		for _, ev := range events {
			_, _ = w.Write([]byte("data: " + ev + "\n\n"))
			if flusher != nil {
				flusher.Flush()
			}
		}
	}))
	defer srv.Close()

	provider := NewCodexUpstreamProvider("tok-codex-secret", "acct_chatgpt_pro_42", srv.URL, srv.Client())

	sysContent, _ := json.Marshal("You are a Go expert.")
	userContent, _ := json.Marshal("Say hello and run tests.")
	chatReq := &models.ChatCompletionRequest{
		Model: "openai/gpt-5.3-codex",
		Messages: []models.Message{
			{Role: "system", Content: sysContent},
			{Role: "user", Content: userContent},
		},
		Tools: []models.Tool{
			{
				Type: "function",
				Function: models.ToolFunction{
					Name:        "run_tests",
					Description: "Run Go unit tests",
					Parameters:  json.RawMessage(`{"type":"object","properties":{"pkg":{"type":"string"}}}`),
				},
			},
		},
	}

	// Non-streaming ChatCompletion
	resp, err := provider.ChatCompletion(context.Background(), chatReq)
	if err != nil {
		t.Fatalf("ChatCompletion: %v", err)
	}
	if gotHeaders.Get("Authorization") != "Bearer tok-codex-secret" {
		t.Fatalf("unexpected Authorization header")
	}
	if gotHeaders.Get("ChatGPT-Account-Id") != "acct_chatgpt_pro_42" {
		t.Fatalf("unexpected ChatGPT-Account-Id=%q", gotHeaders.Get("ChatGPT-Account-Id"))
	}
	if gotHeaders.Get("OpenAI-Beta") != "responses=experimental" {
		t.Fatalf("unexpected OpenAI-Beta=%q", gotHeaders.Get("OpenAI-Beta"))
	}
	if gotHeaders.Get("originator") != "codex_cli_rs" {
		t.Fatalf("unexpected originator=%q", gotHeaders.Get("originator"))
	}
	if gotBody.Model != "gpt-5.3-codex" || gotBody.Instructions != "You are a Go expert." || gotBody.Store || !gotBody.Stream {
		t.Fatalf("unexpected translated Codex payload: %+v", gotBody)
	}
	if len(resp.Choices) != 1 || resp.Choices[0].FinishReason != "tool_calls" {
		t.Fatalf("unexpected choices: %+v", resp.Choices)
	}
	var text string
	_ = json.Unmarshal(resp.Choices[0].Message.Content, &text)
	if text != "Hello Codex!" {
		t.Fatalf("text=%q, want Hello Codex!", text)
	}
	if len(resp.Choices[0].Message.ToolCalls) != 1 || resp.Choices[0].Message.ToolCalls[0].Function.Name != "run_tests" {
		t.Fatalf("unexpected tool calls: %+v", resp.Choices[0].Message.ToolCalls)
	}
	if resp.Usage == nil || resp.Usage.PromptTokens != 120 || resp.Usage.CompletionTokens != 30 || resp.Usage.PromptDetails.CachedTokens != 80 {
		t.Fatalf("unexpected usage: %+v", resp.Usage)
	}

	// Streaming StreamChatCompletion
	ctx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
	defer cancel()
	chunks, errCh := provider.StreamChatCompletion(ctx, chatReq)
	var streamed strings.Builder
	var sawToolDelta, sawFinish bool
	for ch := range chunks {
		if len(ch.Choices) > 0 {
			if ch.Choices[0].Delta.Content != nil {
				streamed.WriteString(*ch.Choices[0].Delta.Content)
			}
			if len(ch.Choices[0].Delta.ToolCalls) > 0 {
				sawToolDelta = true
			}
			if ch.Choices[0].FinishReason != nil && *ch.Choices[0].FinishReason == "tool_calls" {
				sawFinish = true
			}
		}
	}
	if err := <-errCh; err != nil {
		t.Fatalf("StreamChatCompletion err: %v", err)
	}
	if streamed.String() != "Hello Codex!" || !sawToolDelta || !sawFinish {
		t.Fatalf("unexpected stream result: text=%q tool=%v finish=%v", streamed.String(), sawToolDelta, sawFinish)
	}

	// ListModels
	list, err := provider.ListModels(context.Background())
	if err != nil || len(list) == 0 || list[0].ID != "gpt-5.3-codex" {
		t.Fatalf("unexpected ListModels: %v err=%v", list, err)
	}
}

func TestGeneratePKCE(t *testing.T) {
	pair, err := GeneratePKCE()
	if err != nil {
		t.Fatalf("GeneratePKCE failed: %v", err)
	}
	if pair.Method != "S256" {
		t.Fatalf("expected S256 method, got %q", pair.Method)
	}
	sum := sha256.Sum256([]byte(pair.Verifier))
	wantChallenge := base64.RawURLEncoding.EncodeToString(sum[:])
	if pair.Challenge != wantChallenge {
		t.Fatalf("challenge mismatch: got %q want %q", pair.Challenge, wantChallenge)
	}
}

func TestBuildCodexAuthorizeURL(t *testing.T) {
	raw, err := BuildCodexAuthorizeURL(CodexAuthorizeParams{
		ClientID:      "app_codex_test",
		RedirectURI:   "https://app.example.com/oauth/callback",
		State:         "state_123",
		CodeChallenge: "chal_abc",
	})
	if err != nil {
		t.Fatalf("BuildCodexAuthorizeURL failed: %v", err)
	}
	u, err := url.Parse(raw)
	if err != nil {
		t.Fatalf("invalid url: %v", err)
	}
	if u.Host != "auth.openai.com" || u.Path != "/oauth/authorize" {
		t.Fatalf("unexpected base URL: %s", raw)
	}
	q := u.Query()
	if q.Get("client_id") != "app_codex_test" || q.Get("code_challenge_method") != "S256" {
		t.Fatalf("missing expected PKCE query params: %v", q)
	}
	if q.Get("codex_cli_simplified_flow") != "" {
		t.Fatalf("expected codex_cli_simplified_flow to be omitted by default, got %q", q.Get("codex_cli_simplified_flow"))
	}

	optIn, err := BuildCodexAuthorizeURL(CodexAuthorizeParams{
		ClientID:       "app_codex_test",
		RedirectURI:    "https://app.example.com/oauth/callback",
		State:          "state_123",
		CodeChallenge:  "chal_abc",
		SimplifiedFlow: true,
	})
	if err != nil {
		t.Fatalf("BuildCodexAuthorizeURL(SimplifiedFlow) failed: %v", err)
	}
	uOpt, _ := url.Parse(optIn)
	if uOpt.Query().Get("codex_cli_simplified_flow") != "true" {
		t.Fatalf("expected codex_cli_simplified_flow=true when opted in, got %q", uOpt.Query().Get("codex_cli_simplified_flow"))
	}
}

func TestDefaultCodexModelsDoesNotSeedStaticList(t *testing.T) {
	if models := DefaultCodexModels(); len(models) != 0 {
		t.Fatalf("expected empty default codex models, got %v", models)
	}
}

func TestExtractChatGPTAccountID(t *testing.T) {
	header := base64.RawURLEncoding.EncodeToString([]byte(`{"alg":"RS256"}`))
	payload := base64.RawURLEncoding.EncodeToString([]byte(`{"https://api.openai.com/auth":{"chatgpt_account_id":"acct_codex_99"}}`))
	jwt := header + "." + payload + ".sig"

	if got := ExtractChatGPTAccountID(jwt); got != "acct_codex_99" {
		t.Fatalf("expected acct_codex_99, got %q", got)
	}
	if got := ExtractChatGPTAccountID("not-a-jwt"); got != "" {
		t.Fatalf("expected empty string for invalid token, got %q", got)
	}
}

func TestIsCodexOAuthProviderAndHeaders(t *testing.T) {
	if !IsCodexOAuthProvider("codex", "", "oauth") {
		t.Fatal("expected codex oauth to match")
	}
	if IsCodexOAuthProvider("codex", "", "api_key") {
		t.Fatal("expected api_key auth_type not to match codex oauth")
	}

	req, _ := http.NewRequest(http.MethodPost, DefaultCodexResponsesURL, nil)
	ApplyCodexUpstreamHeaders(req, "tok_abc", "acct_codex_99")
	if req.Header.Get("Authorization") != "Bearer tok_abc" {
		t.Fatalf("unexpected Authorization header: %q", req.Header.Get("Authorization"))
	}
	if req.Header.Get("chatgpt-account-id") != "acct_codex_99" {
		t.Fatalf("unexpected chatgpt-account-id header: %q", req.Header.Get("chatgpt-account-id"))
	}
	if req.Header.Get("originator") != DefaultCodexOriginator {
		t.Fatalf("unexpected originator header: got %q want %q", req.Header.Get("originator"), DefaultCodexOriginator)
	}
	if req.Header.Get("originator") == "codex_cli_rs" {
		t.Fatal("gateway must not impersonate codex_cli_rs by default")
	}

	customReq, _ := http.NewRequest(http.MethodPost, DefaultCodexResponsesURL, nil)
	ApplyCodexUpstreamHeadersWithOriginator(customReq, "tok_abc", "acct_codex_99", "custom-agent")
	if customReq.Header.Get("originator") != "custom-agent" {
		t.Fatalf("unexpected custom originator header: %q", customReq.Header.Get("originator"))
	}
}

// A model that reasons has begun its stream, although the caller gets nothing of
// it. That the answer was accepted says nothing yet.
func TestCodexUpstream_ReasoningBeginsTheStream(t *testing.T) {
	allowInsecureLoopbackForTest.Store(true)
	defer allowInsecureLoopbackForTest.Store(false)
	for name, events := range map[string]string{
		"accepted only": "data: {\"type\":\"response.created\",\"response\":{\"id\":\"resp_1\"}}\n\n",
		"reasoning":     "data: {\"type\":\"response.created\",\"response\":{\"id\":\"resp_1\"}}\n\ndata: {\"type\":\"response.reasoning_text.delta\",\"delta\":\"so\"}\n\n",
	} {
		srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
			w.Header().Set("Content-Type", "text/event-stream")
			_, _ = w.Write([]byte(events))
		}))
		defer srv.Close()
		ctx, cancel := models.WithStreamLimit(t.Context(), time.Minute)
		defer cancel()
		chunks, errs := NewCodexUpstreamProvider("tok", "acct", srv.URL, srv.Client()).StreamChatCompletion(ctx, &models.ChatCompletionRequest{
			Model: "openai/gpt-5.3-codex", Messages: []models.Message{{Role: "user", Content: json.RawMessage(`"hi"`)}}, Stream: true,
		})
		for range chunks {
		}
		for range errs {
		}
		if _, waits := models.StreamStartDeadline(ctx); waits != (name == "accepted only") {
			t.Errorf("%s: the stream still has to begin: %v", name, waits)
		}
	}
}
