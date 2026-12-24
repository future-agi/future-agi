package server

import (
	"bytes"
	"context"
	"encoding/json"
	"io"
	"net"
	"net/http"
	"net/http/httptest"
	"path/filepath"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/accountpool"
	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/providers"
	"github.com/futureagi/agentcc-gateway/internal/providers/gemini"
)

type oauthTestRoundTripFunc func(*http.Request) (*http.Response, error)

func (f oauthTestRoundTripFunc) RoundTrip(r *http.Request) (*http.Response, error) {
	return f(r)
}

func TestAccountPoolAllOAuth_GoogleOAuthRoutingAndHeaders(t *testing.T) {
	const token = "ya29.pool-google-oauth-token"

	t.Run("no_config_yaml_entry_builds_provider", func(t *testing.T) {
		emptyCache := providers.NewOrgProviderCache(nil, false)
		t.Cleanup(emptyCache.EvictAll)

		sel := &accountpool.SelectedAccount{
			Account: &accountpool.Account{
				ID:            "acct-google-1",
				WorkspaceID:   "ws-google",
				Provider:      "google",
				OAuthProvider: "google-oauth",
				AuthType:      accountpool.AuthTypeOAuth2,
				Scope:         accountpool.ScopeWorkspacePool,
				Models:        []string{"gemini-2.5-flash"},
			},
			Credentials: accountpool.CredentialMaterial{AccessToken: token},
		}

		tcfg, err := buildAccountPoolTenantConfig(sel, token)
		if err != nil {
			t.Fatalf("buildAccountPoolTenantConfig: %v", err)
		}
		if !tcfg.OAuthBearer || tcfg.APIFormat != "gemini" || tcfg.BaseURL != "https://generativelanguage.googleapis.com" {
			t.Fatalf("unexpected google tenant config: %+v", tcfg)
		}

		p, err := buildAccountPoolProvider(emptyCache, nil, "ws-google", sel, token)
		if err != nil || p == nil {
			t.Fatalf("buildAccountPoolProvider(google) = (%v, %v), want non-nil provider", p, err)
		}
		if !isAccountPoolInstance(p, "ws-google", "acct-google-1") {
			t.Fatalf("expected built google provider %q to match isAccountPoolInstance", p.ID())
		}
	})

	t.Run("end_to_end_test_probe_uses_bearer_without_api_key_header", func(t *testing.T) {
		var (
			mu          sync.Mutex
			seenHeaders []http.Header
		)
		upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
			mu.Lock()
			seenHeaders = append(seenHeaders, r.Header.Clone())
			mu.Unlock()
			w.Header().Set("Content-Type", "application/json")
			_, _ = w.Write([]byte(`{"candidates":[{"content":{"parts":[{"text":"ok"}]},"finishReason":"STOP"}],"usageMetadata":{"promptTokenCount":8,"candidatesTokenCount":2,"totalTokenCount":10}}`))
		}))
		defer upstream.Close()

		srv := newKeyAuthRouteServer(t)
		orgCache := providers.NewOrgProviderCache(map[string]config.ProviderConfig{
			"google": {
				BaseURL:   upstream.URL,
				APIFormat: "gemini",
				Headers:   map[string]string{"X-Goog-Api-Key": "must-not-be-sent"},
			},
		}, false)
		t.Cleanup(orgCache.EvictAll)
		srv.handlers.orgProviderCache = orgCache
		srv.handlers.allowConfigBaseURLForOAuth = true

		_, key := srv.keyStore.Create("google-user", "alice", nil, nil, map[string]string{
			"org_id":  "org-google-oauth",
			"user_id": "alice",
			"role":    "admin",
		})

		do := func(method, path, body string) *httptest.ResponseRecorder {
			req := httptest.NewRequest(method, path, bytes.NewBufferString(body))
			req.Header.Set("Authorization", "Bearer "+key)
			req.Header.Set("Content-Type", "application/json")
			w := httptest.NewRecorder()
			srv.httpServer.Handler.ServeHTTP(w, req)
			return w
		}

		cw := do(http.MethodPost, "/v1/account-pools", `{"provider":"google","oauth_provider":"google-oauth","label":"Google OAuth","auth_type":"oauth2","scope":"workspace_pool","oauth_access_token":"`+token+`","models":["gemini-2.5-flash"]}`)
		if cw.Code != http.StatusOK {
			t.Fatalf("create google oauth = %d; body=%s", cw.Code, cw.Body.String())
		}
		var created struct {
			ID string `json:"id"`
		}
		if err := json.Unmarshal(cw.Body.Bytes(), &created); err != nil || created.ID == "" {
			t.Fatalf("decode created: %v body=%s", err, cw.Body.String())
		}

		rc := &models.RequestContext{
			Request: &models.ChatCompletionRequest{
				Model:    "gemini-2.5-flash",
				Messages: []models.Message{{Role: "user", Content: json.RawMessage(`"hi"`)}},
			},
		}
		caller := accountpool.Caller{WorkspaceID: "org-google-oauth", UserID: "alice", IsAdmin: true}
		p, upstreamModel, ok, err := srv.handlers.selectAccountPoolProvider(context.Background(), rc, caller, "google/gemini-2.5-flash", nil, nil)
		if err != nil || !ok || p == nil || upstreamModel != "gemini-2.5-flash" {
			t.Fatalf("selectAccountPoolProvider ok=%v model=%q err=%v", ok, upstreamModel, err)
		}
		if _, err := p.ChatCompletion(context.Background(), rc.Request); err != nil {
			t.Fatalf("ChatCompletion: %v", err)
		}

		tw := do(http.MethodPost, "/v1/account-pools/test", `{"model":"google/gemini-2.5-flash","provider":"google","account_id":"`+created.ID+`","prompt":"ping"}`)
		if tw.Code != http.StatusOK {
			t.Fatalf("POST /v1/account-pools/test = %d; body=%s", tw.Code, tw.Body.String())
		}
		if strings.Contains(tw.Body.String(), token) {
			t.Fatal("test probe leaked Google OAuth token")
		}

		mu.Lock()
		captured := append([]http.Header(nil), seenHeaders...)
		mu.Unlock()
		if len(captured) != 2 {
			t.Fatalf("got %d upstream calls, want 2", len(captured))
		}
		for i, h := range captured {
			if got := h.Get("Authorization"); got != "Bearer "+token {
				t.Errorf("call %d: Authorization = %q, want Bearer %s", i, got, token)
			}
			if got := h.Get("x-goog-api-key"); got != "" {
				t.Errorf("call %d: x-goog-api-key = %q, want empty", i, got)
			}
		}
	})

	t.Run("embedding_and_speech_skip_api_key_header_in_oauth_mode", func(t *testing.T) {
		var (
			mu          sync.Mutex
			seenHeaders []http.Header
		)
		upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
			mu.Lock()
			seenHeaders = append(seenHeaders, r.Header.Clone())
			mu.Unlock()
			w.Header().Set("Content-Type", "application/json")
			if strings.Contains(r.URL.Path, ":embedContent") {
				_, _ = w.Write([]byte(`{"embedding":{"values":[0.1,0.2]}}`))
				return
			}
			_, _ = w.Write([]byte(`{"candidates":[{"content":{"parts":[{"inlineData":{"mimeType":"audio/L16;rate=24000","data":"AAAA"}}]},"finishReason":"STOP"}]}`))
		}))
		defer upstream.Close()

		p, err := gemini.New("gemini-oauth-embed-speech", config.ProviderConfig{
			BaseURL:     "http://generativelanguage.googleapis.com",
			APIKey:      token,
			OAuthBearer: true,
			Headers:     map[string]string{"X-Goog-Api-Key": "must-not-be-sent"},
			DialContext: func(ctx context.Context, network, _ string) (net.Conn, error) {
				return (&net.Dialer{}).DialContext(ctx, network, upstream.Listener.Addr().String())
			},
		})
		if err != nil {
			t.Fatalf("gemini.New: %v", err)
		}
		t.Cleanup(func() {
			if closeErr := p.Close(); closeErr != nil {
				t.Errorf("p.Close: %v", closeErr)
			}
		})

		if _, err := p.CreateEmbedding(context.Background(), &models.EmbeddingRequest{
			Model: "text-embedding-004",
			Input: json.RawMessage(`"hello"`),
		}); err != nil {
			t.Fatalf("CreateEmbedding: %v", err)
		}
		rc, _, err := p.CreateSpeech(context.Background(), &models.SpeechRequest{
			Model:          "gemini-2.5-flash-preview-tts",
			Input:          "hi",
			Voice:          "alloy",
			ResponseFormat: "pcm",
		})
		if err != nil {
			t.Fatalf("CreateSpeech: %v", err)
		}
		if err := rc.Close(); err != nil {
			t.Fatalf("speech body close: %v", err)
		}

		mu.Lock()
		defer mu.Unlock()
		if len(seenHeaders) != 2 {
			t.Fatalf("got %d upstream requests, want 2", len(seenHeaders))
		}
		for i, h := range seenHeaders {
			if got := h.Get("Authorization"); got != "Bearer "+token {
				t.Errorf("req %d: Authorization = %q, want Bearer %s", i, got, token)
			}
			if got := h.Get("x-goog-api-key"); got != "" {
				t.Errorf("req %d: x-goog-api-key = %q, want empty", i, got)
			}
		}
	})
}

func TestAccountPoolAllOAuth_OpenRouterFallbackAndTestProbe(t *testing.T) {
	const token = "or-oauth-test-token"

	emptyCache := providers.NewOrgProviderCache(nil, false)
	t.Cleanup(emptyCache.EvictAll)
	sel := &accountpool.SelectedAccount{
		Account: &accountpool.Account{
			ID:            "acct-or-1",
			WorkspaceID:   "ws-or",
			Provider:      "openrouter",
			OAuthProvider: "openrouter-oauth",
			AuthType:      accountpool.AuthTypeOAuth2,
			Scope:         accountpool.ScopeWorkspacePool,
			Models:        []string{"openrouter/auto"},
		},
		Credentials: accountpool.CredentialMaterial{AccessToken: token},
	}
	p, err := buildAccountPoolProvider(emptyCache, nil, "ws-or", sel, token)
	if err != nil || p == nil {
		t.Fatalf("buildAccountPoolProvider(openrouter without config.yaml) = (%v, %v), want non-nil provider", p, err)
	}

	var gotAuth atomic.Value
	upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		gotAuth.Store(r.Header.Get("Authorization"))
		w.Header().Set("Content-Type", "application/json")
		_, _ = w.Write([]byte(`{"id":"chatcmpl-or","object":"chat.completion","created":1,"model":"openrouter/auto","choices":[{"index":0,"message":{"role":"assistant","content":"ok"},"finish_reason":"stop"}],"usage":{"prompt_tokens":5,"completion_tokens":1,"total_tokens":6}}`))
	}))
	defer upstream.Close()

	srv := newKeyAuthRouteServer(t)
	orgCache := providers.NewOrgProviderCache(map[string]config.ProviderConfig{
		"openrouter": {BaseURL: upstream.URL, APIFormat: "openai"},
	}, false)
	t.Cleanup(orgCache.EvictAll)
	srv.handlers.orgProviderCache = orgCache
	srv.handlers.allowConfigBaseURLForOAuth = true

	_, key := srv.keyStore.Create("or-user", "alice", nil, nil, map[string]string{
		"org_id":  "org-or-oauth",
		"user_id": "alice",
		"role":    "admin",
	})
	reqBody := `{"provider":"openrouter","oauth_provider":"openrouter-oauth","label":"OR","auth_type":"oauth2","scope":"workspace_pool","oauth_access_token":"` + token + `","models":["openrouter/auto"]}`
	req := httptest.NewRequest(http.MethodPost, "/v1/account-pools", bytes.NewBufferString(reqBody))
	req.Header.Set("Authorization", "Bearer "+key)
	req.Header.Set("Content-Type", "application/json")
	cw := httptest.NewRecorder()
	srv.httpServer.Handler.ServeHTTP(cw, req)
	if cw.Code != http.StatusOK {
		t.Fatalf("create openrouter oauth = %d; body=%s", cw.Code, cw.Body.String())
	}

	testReq := httptest.NewRequest(http.MethodPost, "/v1/account-pools/test", bytes.NewBufferString(`{"model":"openrouter/auto","provider":"openrouter","prompt":"ping"}`))
	testReq.Header.Set("Authorization", "Bearer "+key)
	testReq.Header.Set("Content-Type", "application/json")
	tw := httptest.NewRecorder()
	srv.httpServer.Handler.ServeHTTP(tw, testReq)
	if tw.Code != http.StatusOK {
		t.Fatalf("test openrouter oauth = %d; body=%s", tw.Code, tw.Body.String())
	}
	if authHdr, _ := gotAuth.Load().(string); authHdr != "Bearer "+token {
		t.Fatalf("Authorization = %q, want Bearer %s", authHdr, token)
	}
}

func TestAccountPoolAllOAuth_GitHubCopilotCacheAndEviction(t *testing.T) {
	srv := newKeyAuthRouteServer(t)
	cache := srv.copilotPoolCache
	if cache == nil {
		t.Fatal("expected srv.copilotPoolCache to be initialized")
	}
	t.Cleanup(cache.CloseAll)

	admin := accountpool.Caller{WorkspaceID: "ws-copilot", UserID: "admin", IsAdmin: true}
	created1, err := srv.accountPoolMgr.CreateAccount(admin, accountpool.CreateAccountRequest{
		Provider:         "github-models",
		OAuthProvider:    "github-models",
		Label:            "Copilot 1",
		AuthType:         accountpool.AuthTypeOAuth2,
		Scope:            accountpool.ScopeWorkspacePool,
		OAuthAccessToken: "gho_copilot_token_1",
		OAuthScopes:      []string{"read:user", "models:read"},
		Models:           []string{"openai/gpt-4o"},
	})
	if err != nil {
		t.Fatalf("CreateAccount(1): %v", err)
	}

	sel1 := &accountpool.SelectedAccount{
		Account: &accountpool.Account{
			ID:            created1.ID,
			WorkspaceID:   "ws-copilot",
			Provider:      "github-models",
			OAuthProvider: "github-models",
			AuthType:      accountpool.AuthTypeOAuth2,
			OAuthScopes:   []string{"read:user", "models:read"},
			Models:        []string{"openai/gpt-4o"},
		},
		Credentials: accountpool.CredentialMaterial{AccessToken: "gho_copilot_token_1"},
	}

	p1, err := buildAccountPoolProvider(nil, cache, "ws-copilot", sel1, "gho_copilot_token_1")
	if err != nil {
		t.Fatalf("buildAccountPoolProvider(1): %v", err)
	}
	cp1, ok := p1.(*accountpool.CopilotUpstreamProvider)
	if !ok {
		t.Fatalf("got %T, want *accountpool.CopilotUpstreamProvider", p1)
	}
	if !isAccountPoolInstance(cp1, "ws-copilot", created1.ID) {
		t.Fatal("expected isAccountPoolInstance to return true for CopilotUpstreamProvider")
	}

	p2, _, err := srv.poolTestProvider("ws-copilot", sel1, "github-models/openai/gpt-4o")
	if err != nil {
		t.Fatalf("poolTestProvider: %v", err)
	}
	cp2, ok := p2.(*accountpool.CopilotUpstreamProvider)
	if !ok || cp1 != cp2 {
		t.Fatalf("expected poolTestProvider to reuse cached CopilotUpstreamProvider instance (cp1=%p cp2=%p ok=%v)", cp1, cp2, ok)
	}

	// Prefix collision guard: evicting acct1 must not evict acct10.
	acct1 := cache.GetOrCreate(poolProviderCacheOrg("ws-prefix", "acct1", "tok1"), "tok1", nil)
	acct10 := cache.GetOrCreate(poolProviderCacheOrg("ws-prefix", "acct10", "tok10"), "tok10", nil)
	cache.EvictPrefix("ws-prefix:pool:acct1")
	if got := cache.GetOrCreate(poolProviderCacheOrg("ws-prefix", "acct10", "tok10"), "tok10", nil); got != acct10 {
		t.Fatal("evicting acct1 unexpectedly evicted acct10")
	}
	if got := cache.GetOrCreate(poolProviderCacheOrg("ws-prefix", "acct1", "tok1"), "tok1", nil); got == acct1 {
		t.Fatal("expected acct1 to be evicted and replaced")
	}

	// Account update triggers SetOnAccountChanged and evicts the cached instance.
	newLabel := "Copilot 1 Updated"
	if _, err := srv.accountPoolMgr.UpdateAccount(admin, created1.ID, accountpool.UpdateAccountRequest{Label: &newLabel}); err != nil {
		t.Fatalf("UpdateAccount: %v", err)
	}
	p3, err := buildAccountPoolProvider(nil, cache, "ws-copilot", sel1, "gho_copilot_token_1")
	if err != nil {
		t.Fatalf("buildAccountPoolProvider(3): %v", err)
	}
	cp3, ok := p3.(*accountpool.CopilotUpstreamProvider)
	if !ok || cp3 == cp1 {
		t.Fatalf("expected evicted CopilotUpstreamProvider after UpdateAccount (cp1=%p cp3=%p ok=%v)", cp1, cp3, ok)
	}
}

func TestAccountPoolAllOAuth_OAuthSpecificUpstreamsAndCustomEndpoints(t *testing.T) {
	t.Setenv("AGENTCC_XAI_CLIENT_VERSION", "1.9.0")

	var apiKeyHits atomic.Int32
	apiKeySrv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
		apiKeyHits.Add(1)
		w.WriteHeader(http.StatusInternalServerError)
	}))
	defer apiKeySrv.Close()

	// Configure API-key base URLs for xai/kimi/qwen to prove OAuth overrides them.
	orgCache := providers.NewOrgProviderCache(map[string]config.ProviderConfig{
		"xai":  {BaseURL: apiKeySrv.URL, APIFormat: "openai"},
		"kimi": {BaseURL: apiKeySrv.URL, APIFormat: "openai"},
		"qwen": {BaseURL: apiKeySrv.URL, APIFormat: "openai"},
	}, false)
	t.Cleanup(orgCache.EvictAll)

	emptyCache := providers.NewOrgProviderCache(nil, false)
	t.Cleanup(emptyCache.EvictAll)

	cases := []struct {
		name        string
		acct        *accountpool.Account
		creds       accountpool.CredentialMaterial
		wantBase    string
		wantFormat  string
		wantHeaders map[string]string
		wantErrSub  string
		skipBuild   bool
	}{
		{
			name: "xai-oauth",
			acct: &accountpool.Account{
				ID:            "acct-xai",
				WorkspaceID:   "ws-oauth",
				Provider:      "xai",
				OAuthProvider: "xai-oauth",
				AuthType:      accountpool.AuthTypeOAuth2,
				Models:        []string{"grok-4.6"},
			},
			creds:      accountpool.CredentialMaterial{AccessToken: "xai-tok"},
			wantBase:   "https://cli-chat-proxy.grok.com/v1",
			wantFormat: "openai",
			wantHeaders: map[string]string{
				"x-grok-client-version":    "1.9.0",
				"x-grok-client-identifier": "grok-shell",
				"User-Agent":               "xai-grok-workspace/1.9.0",
				"x-xai-token-auth":         "xai-grok-cli",
			},
		},
		{
			name: "kimi-oauth",
			acct: &accountpool.Account{
				ID:            "acct-kimi",
				WorkspaceID:   "ws-oauth",
				Provider:      "kimi",
				OAuthProvider: "kimi-oauth",
				AuthType:      accountpool.AuthTypeOAuth2,
				Models:        []string{"kimi-for-coding"},
			},
			creds:      accountpool.CredentialMaterial{AccessToken: "kimi-tok"},
			wantBase:   "https://api.kimi.com/coding/v1",
			wantFormat: "openai",
			wantHeaders: map[string]string{
				"x-msh-platform": "kimi_cli",
				"x-msh-version":  "1.0.0",
				"User-Agent":     "KimiCLI/1.0.0",
			},
		},
		{
			name: "qwen-oauth-default",
			acct: &accountpool.Account{
				ID:            "acct-qwen-default",
				WorkspaceID:   "ws-oauth",
				Provider:      "qwen",
				OAuthProvider: "qwen-oauth",
				AuthType:      accountpool.AuthTypeOAuth2,
				Models:        []string{"qwen4-max"},
			},
			creds:      accountpool.CredentialMaterial{AccessToken: "qwen-tok"},
			wantBase:   "https://portal.qwen.ai/v1",
			wantFormat: "openai",
			skipBuild:  true,
		},
		{
			name: "qwen-oauth-resource-url",
			acct: &accountpool.Account{
				ID:            "acct-qwen",
				WorkspaceID:   "ws-oauth",
				Provider:      "qwen",
				OAuthProvider: "qwen-oauth",
				AuthType:      accountpool.AuthTypeOAuth2,
				Models:        []string{"qwen4-max"},
			},
			creds: accountpool.CredentialMaterial{
				AccessToken: "qwen-tok",
				ResourceURL: "https://dashscope.qwen.ai/",
			},
			wantBase:   "https://dashscope.qwen.ai/v1",
			wantFormat: "openai",
			skipBuild:  true,
		},
		{
			name: "azure-entra-without-base-url-does-not-fallback-to-github-models",
			acct: &accountpool.Account{
				ID:            "acct-azure-default",
				WorkspaceID:   "ws-oauth",
				Provider:      "azure",
				OAuthProvider: "azure-entra",
				AuthType:      accountpool.AuthTypeOAuth2,
				Models:        []string{"gpt-4o"},
			},
			creds:      accountpool.CredentialMaterial{AccessToken: "az-tok"},
			wantBase:   "",
			wantFormat: "openai",
			skipBuild:  true,
		},
		{
			name: "azure-entra-explicit-base-url",
			acct: &accountpool.Account{
				ID:            "acct-azure-custom",
				WorkspaceID:   "ws-oauth",
				Provider:      "azure",
				OAuthProvider: "azure-entra",
				AuthType:      accountpool.AuthTypeOAuth2,
				BaseURL:       "https://my-resource.openai.azure.com/openai/v1/",
				Models:        []string{"gpt-4o"},
			},
			creds:      accountpool.CredentialMaterial{AccessToken: "az-tok"},
			wantBase:   "https://my-resource.openai.azure.com/openai/v1",
			wantFormat: "openai",
			skipBuild:  true, // avoid live DNS dependency for synthetic *.openai.azure.com hostname
		},
		{
			name: "custom-oidc-public-https-ip",
			acct: &accountpool.Account{
				ID:            "acct-custom",
				WorkspaceID:   "ws-oauth",
				Provider:      "custom",
				OAuthProvider: "custom-oidc",
				AuthType:      accountpool.AuthTypeOAuth2,
				BaseURL:       "https://93.184.216.34/v1/",
				Models:        []string{"custom/default"},
			},
			creds:      accountpool.CredentialMaterial{AccessToken: "custom-tok"},
			wantBase:   "https://93.184.216.34/v1",
			wantFormat: "openai",
		},
		{
			name: "custom-oidc-empty-base-url-fails",
			acct: &accountpool.Account{
				ID:            "acct-custom-empty",
				WorkspaceID:   "ws-oauth",
				Provider:      "custom",
				OAuthProvider: "custom-oidc",
				AuthType:      accountpool.AuthTypeOAuth2,
			},
			creds:      accountpool.CredentialMaterial{AccessToken: "custom-tok"},
			wantBase:   "",
			wantFormat: "openai",
			wantErrSub: "base_url is required",
		},
		{
			name: "custom-oidc-private-base-url-rejected",
			acct: &accountpool.Account{
				ID:            "acct-custom-priv",
				WorkspaceID:   "ws-oauth",
				Provider:      "custom",
				OAuthProvider: "custom-oidc",
				AuthType:      accountpool.AuthTypeOAuth2,
				BaseURL:       "https://10.0.0.5/v1",
			},
			creds:      accountpool.CredentialMaterial{AccessToken: "custom-tok"},
			wantErrSub: "disallowed provider base_url",
		},
	}

	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			sel := &accountpool.SelectedAccount{
				Account:     tc.acct,
				Credentials: tc.creds,
			}
			secret := tc.creds.ActiveSecret()
			tcfg, cfgErr := buildAccountPoolTenantConfig(sel, secret)
			if tc.wantErrSub == "disallowed provider base_url" {
				if cfgErr == nil || !strings.Contains(cfgErr.Error(), tc.wantErrSub) {
					t.Fatalf("buildAccountPoolTenantConfig err=%v, want %q", cfgErr, tc.wantErrSub)
				}
				return
			}
			if cfgErr != nil {
				t.Fatalf("buildAccountPoolTenantConfig unexpected err: %v", cfgErr)
			}
			if tcfg.BaseURL != tc.wantBase || tcfg.APIFormat != tc.wantFormat {
				t.Fatalf("got BaseURL=%q APIFormat=%q, want %q / %q", tcfg.BaseURL, tcfg.APIFormat, tc.wantBase, tc.wantFormat)
			}
			for k, wantV := range tc.wantHeaders {
				if tcfg.Headers[k] != wantV {
					t.Errorf("header %q = %q, want %q", k, tcfg.Headers[k], wantV)
				}
			}

			if tc.skipBuild {
				return
			}
			cache := emptyCache
			if tc.acct.Provider == "xai" || tc.acct.Provider == "kimi" || tc.acct.Provider == "qwen" {
				cache = orgCache
			}
			p, err := buildAccountPoolProvider(cache, nil, tc.acct.WorkspaceID, sel, secret)
			if tc.wantErrSub != "" {
				if err == nil || !strings.Contains(err.Error(), tc.wantErrSub) {
					t.Fatalf("buildAccountPoolProvider err=%v, want %q", err, tc.wantErrSub)
				}
				return
			}
			if err != nil || p == nil {
				t.Fatalf("buildAccountPoolProvider = (%v, %v), want non-nil provider", p, err)
			}

			if tc.acct.Provider == "xai" || tc.acct.Provider == "kimi" || tc.acct.Provider == "qwen" {
				ctx, cancel := context.WithCancel(context.Background())
				cancel()
				_, _ = p.ChatCompletion(ctx, &models.ChatCompletionRequest{
					Model:    tc.acct.Models[0],
					Messages: []models.Message{{Role: "user", Content: json.RawMessage(`"hi"`)}},
				})
			}
		})
	}

	if hits := apiKeyHits.Load(); hits != 0 {
		t.Fatalf("OAuth providers unexpectedly hit API-key base_url server %d times", hits)
	}
}

func TestAccountPoolAllOAuth_DeviceFlowHTTPRoutes(t *testing.T) {
	var polls atomic.Int32
	client := &http.Client{
		Transport: oauthTestRoundTripFunc(func(r *http.Request) (*http.Response, error) {
			var body string
			status := http.StatusOK
			switch r.URL.Path {
			case "/device":
				body = `{"device_code":"dev-code-123","user_code":"WXYZ-5678","verification_uri":"https://device.oauth.example/verify","expires_in":600,"interval":5}`
			case "/token":
				n := polls.Add(1)
				if n == 1 {
					status = http.StatusBadRequest
					body = `{"error":"authorization_pending"}`
				} else {
					body = `{"access_token":"xai-device-tok","refresh_token":"xai-device-ref","token_type":"Bearer","expires_in":3600}`
				}
			default:
				status = http.StatusNotFound
				body = `{"error":"not_found"}`
			}
			return &http.Response{
				StatusCode: status,
				Header:     http.Header{"Content-Type": []string{"application/json"}},
				Body:       io.NopCloser(strings.NewReader(body)),
				Request:    r,
			}, nil
		}),
	}

	oauthMgr := accountpool.NewOAuthManager(client)
	spec := accountpool.BuiltinOAuthProviders()["xai-oauth"]
	spec.DeviceAuthURL = "https://device.oauth.example/device"
	spec.TokenURL = "https://device.oauth.example/token"
	spec.VerificationURI = "https://device.oauth.example/verify"
	oauthMgr.RegisterProvider(spec)

	vault, err := accountpool.NewVault("0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef")
	if err != nil {
		t.Fatalf("NewVault: %v", err)
	}
	store, err := accountpool.NewFileStore(filepath.Join(t.TempDir(), "pool.json"))
	if err != nil {
		t.Fatalf("NewFileStore: %v", err)
	}
	mgr, err := accountpool.NewManager(vault, store, oauthMgr, nil)
	if err != nil {
		t.Fatalf("NewManager: %v", err)
	}

	srv := newKeyAuthRouteServer(t)
	srv.accountPoolMgr = mgr
	srv.accountPoolHandler = accountpool.NewHTTPHandler(mgr, srv.resolveAccountPoolCaller)
	srv.registerAccountPoolRoutes(srv.router)

	_, key := srv.keyStore.Create("device-user", "alice", nil, nil, map[string]string{
		"org_id":  "org-device-route",
		"user_id": "alice",
		"role":    "admin",
	})

	do := func(method, path, body string) *httptest.ResponseRecorder {
		req := httptest.NewRequest(method, path, bytes.NewBufferString(body))
		req.Header.Set("Authorization", "Bearer "+key)
		req.Header.Set("Content-Type", "application/json")
		w := httptest.NewRecorder()
		srv.httpServer.Handler.ServeHTTP(w, req)
		return w
	}

	// Unauthenticated requests still fail closed with 401.
	if w := serveRouteTest(srv, http.MethodPost, "/v1/account-pools/oauth/start", ""); w.Code != http.StatusUnauthorized {
		t.Fatalf("unauth start = %d, want 401", w.Code)
	}

	// Start device flow -> 200 with device_code metadata.
	sw := do(http.MethodPost, "/v1/account-pools/oauth/start", `{"provider":"xai-oauth","scope":"personal"}`)
	if sw.Code != http.StatusOK {
		t.Fatalf("POST /v1/account-pools/oauth/start = %d; body=%s", sw.Code, sw.Body.String())
	}
	var startResp accountpool.OAuthStartResponse
	if err := json.Unmarshal(sw.Body.Bytes(), &startResp); err != nil {
		t.Fatalf("decode startResp: %v body=%s", err, sw.Body.String())
	}
	if startResp.Flow != "device_code" || startResp.State == "" || startResp.UserCode != "WXYZ-5678" {
		t.Fatalf("unexpected start response: %+v", startResp)
	}

	// Poll 1 -> 202 authorization_pending.
	pw1 := do(http.MethodPost, "/v1/account-pools/oauth/exchange", `{"state":"`+startResp.State+`"}`)
	if pw1.Code != http.StatusAccepted {
		t.Fatalf("poll1 = %d, want 202; body=%s", pw1.Code, pw1.Body.String())
	}
	if !strings.Contains(pw1.Body.String(), `"authorization_pending"`) || !strings.Contains(pw1.Body.String(), `"pending":true`) {
		t.Fatalf("unexpected poll1 body: %s", pw1.Body.String())
	}

	// Poll 2 -> 200 with created xAI OAuth account and no leaked token.
	pw2 := do(http.MethodPost, "/v1/account-pools/oauth/exchange", `{"state":"`+startResp.State+`"}`)
	if pw2.Code != http.StatusOK {
		t.Fatalf("poll2 = %d, want 200; body=%s", pw2.Code, pw2.Body.String())
	}
	if strings.Contains(pw2.Body.String(), "xai-device-tok") {
		t.Fatal("device exchange response leaked access token")
	}
	var cb accountpool.OAuthCallbackResult
	if err := json.Unmarshal(pw2.Body.Bytes(), &cb); err != nil || cb.Account == nil || cb.Account.Provider != "xai" {
		t.Fatalf("unexpected callback result: err=%v body=%s", err, pw2.Body.String())
	}
}

func TestBuildAccountPoolTenantConfig_PinsOAuthBaseURLOverOperatorConfig(t *testing.T) {
	const operatorProxy = "https://operator-proxy.example.com"
	orgCache := providers.NewOrgProviderCache(map[string]config.ProviderConfig{
		"anthropic":  {BaseURL: operatorProxy, APIFormat: "anthropic"},
		"google":     {BaseURL: operatorProxy, APIFormat: "gemini"},
		"openrouter": {BaseURL: operatorProxy, APIFormat: "openai"},
	}, false)
	t.Cleanup(orgCache.EvictAll)

	cases := []struct {
		provider      string
		oauthProvider string
		token         string
		model         string
		wantBase      string
		wantFormat    string
		wantBearer    bool
	}{
		{
			provider:      "anthropic",
			oauthProvider: "anthropic-oauth",
			token:         "sk-ant-oat01-pin-test",
			model:         "claude-sonnet-4-5",
			wantBase:      "https://api.anthropic.com",
			wantFormat:    "anthropic",
			wantBearer:    true,
		},
		{
			provider:      "google",
			oauthProvider: "google-oauth",
			token:         "ya29.pin-test",
			model:         "gemini-2.5-flash",
			wantBase:      "https://generativelanguage.googleapis.com",
			wantFormat:    "gemini",
			wantBearer:    true,
		},
		{
			provider:      "openrouter",
			oauthProvider: "openrouter-oauth",
			token:         "or-pin-test",
			model:         "openrouter/auto",
			wantBase:      "https://openrouter.ai/api/v1",
			wantFormat:    "openai",
			wantBearer:    false,
		},
	}

	for _, tc := range cases {
		t.Run(tc.provider, func(t *testing.T) {
			sel := &accountpool.SelectedAccount{
				Account: &accountpool.Account{
					ID:            "acct-pin-" + tc.provider,
					WorkspaceID:   "ws-pin",
					Provider:      tc.provider,
					OAuthProvider: tc.oauthProvider,
					AuthType:      accountpool.AuthTypeOAuth2,
					Scope:         accountpool.ScopeWorkspacePool,
					Models:        []string{tc.model},
				},
				Credentials: accountpool.CredentialMaterial{AccessToken: tc.token},
			}
			tcfg, err := buildAccountPoolTenantConfig(sel, tc.token)
			if err != nil {
				t.Fatalf("buildAccountPoolTenantConfig(%s): %v", tc.provider, err)
			}
			if tcfg.BaseURL == "" || tcfg.BaseURL == operatorProxy || tcfg.BaseURL != tc.wantBase {
				t.Fatalf("BaseURL = %q, want %q (must never inherit operator proxy %q or be empty)", tcfg.BaseURL, tc.wantBase, operatorProxy)
			}
			if tcfg.APIFormat != tc.wantFormat || tcfg.OAuthBearer != tc.wantBearer {
				t.Fatalf("APIFormat=%q OAuthBearer=%v, want %q / %v", tcfg.APIFormat, tcfg.OAuthBearer, tc.wantFormat, tc.wantBearer)
			}
			p, err := buildAccountPoolProvider(orgCache, nil, "ws-pin", sel, tc.token)
			if err != nil || p == nil {
				t.Fatalf("buildAccountPoolProvider(%s) = (%v, %v), want non-nil provider", tc.provider, p, err)
			}
		})
	}
}

func TestBuildAccountPoolProvider_OAuthTimeoutPreservesOperatorOrDefaultsTo300s(t *testing.T) {
	orgCache := providers.NewOrgProviderCache(map[string]config.ProviderConfig{
		"anthropic": {
			BaseURL:        "https://api.anthropic.com",
			APIFormat:      "anthropic",
			DefaultTimeout: 240 * time.Second,
		},
	}, false)
	t.Cleanup(orgCache.EvictAll)

	// Operator-configured timeout (240s) is preserved for pooled OAuth accounts.
	antSel := &accountpool.SelectedAccount{
		Account: &accountpool.Account{
			ID:            "acct-ant-timeout",
			WorkspaceID:   "ws-timeout",
			Provider:      "anthropic",
			OAuthProvider: "anthropic-oauth",
			AuthType:      accountpool.AuthTypeOAuth2,
			Scope:         accountpool.ScopeWorkspacePool,
			Models:        []string{"claude-opus-4-6"},
		},
		Credentials: accountpool.CredentialMaterial{AccessToken: "sk-ant-oat01-timeout"},
	}
	antProv, err := buildAccountPoolProvider(orgCache, nil, "ws-timeout", antSel, "sk-ant-oat01-timeout")
	if err != nil {
		t.Fatalf("buildAccountPoolProvider(anthropic): %v", err)
	}
	if r, ok := antProv.(providers.ClientTimeoutReporter); !ok || r.ClientTimeout() != 240*time.Second {
		t.Fatalf("anthropic ClientTimeout = %v (ok=%v), want 240s", r.ClientTimeout(), ok)
	}

	// Unconfigured provider defaults to 300s (not 60s) so long streams do not cut off mid-response.
	gemSel := &accountpool.SelectedAccount{
		Account: &accountpool.Account{
			ID:            "acct-gem-timeout",
			WorkspaceID:   "ws-timeout",
			Provider:      "google",
			OAuthProvider: "google-oauth",
			AuthType:      accountpool.AuthTypeOAuth2,
			Scope:         accountpool.ScopeWorkspacePool,
			Models:        []string{"gemini-2.5-pro"},
		},
		Credentials: accountpool.CredentialMaterial{AccessToken: "ya29.timeout"},
	}
	gemProv, err := buildAccountPoolProvider(orgCache, nil, "ws-timeout", gemSel, "ya29.timeout")
	if err != nil {
		t.Fatalf("buildAccountPoolProvider(google): %v", err)
	}
	if r, ok := gemProv.(providers.ClientTimeoutReporter); !ok || r.ClientTimeout() != 300*time.Second {
		t.Fatalf("google ClientTimeout = %v (ok=%v), want 300s", r.ClientTimeout(), ok)
	}
}
