package server

import (
	"context"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/auth"
	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
	authplugin "github.com/futureagi/agentcc-gateway/internal/plugins/auth"
	"github.com/futureagi/agentcc-gateway/internal/providers"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

func providerACLServer(t *testing.T, upstreamURL string) *Server {
	t.Helper()
	cfg := config.DefaultConfig()
	cfg.Auth.Enabled = true
	org := map[string]string{"org_id": "org-acl"}
	cfg.Auth.Keys = []config.AuthKeyConfig{
		{Name: "text only", Key: "test-org-text", Metadata: org, Providers: []string{"org-text"}},
		{Name: "messages only", Key: "test-org-messages", Metadata: org, Providers: []string{"org-messages"}},
		{Name: "unrestricted", Key: "test-unrestricted", Metadata: org},
		{Name: "internal restricted", Key: "test-internal-restricted", KeyType: "internal", Metadata: org, Providers: []string{"other-provider"}},
		{Name: "internal unrestricted", Key: "test-internal-unrestricted", KeyType: "internal", Metadata: org},
	}
	cfg.Providers = map[string]config.ProviderConfig{
		"org-text":     {BaseURL: upstreamURL, APIFormat: "openai", APIKey: "test-provider-key"},
		"org-messages": {BaseURL: upstreamURL, APIFormat: "anthropic", APIKey: "test-provider-key"},
	}
	store := tenant.NewStore()
	store.Set("org-acl", &tenant.OrgConfig{Providers: map[string]*tenant.ProviderConfig{
		"org-text":     {Enabled: true, APIKey: "test-org-key", Models: []string{"gpt-4o", "embedding-model"}},
		"org-messages": {Enabled: true, APIKey: "test-org-key", Models: []string{"claude-sonnet-5-5"}},
	}})
	registry, err := providers.NewRegistry(cfg)
	if err != nil {
		t.Fatal(err)
	}
	keys := auth.NewKeyStore(cfg.Auth)
	engine := pipeline.NewEngine(authplugin.New(keys, true))
	srv := New(cfg, "", registry, engine, keys, nil, nil, nil, testModelDBPtr(), store, nil)
	srv.ready.Store(true)
	t.Cleanup(func() { srv.Shutdown(context.Background()) })
	return srv
}

func TestRoutesApplyKeyProviderList(t *testing.T) {
	up := &dialectUpstream{reply: "ok"}
	upstream := httptest.NewServer(up)
	t.Cleanup(upstream.Close)
	srv := providerACLServer(t, upstream.URL)

	for _, route := range []struct {
		streamRoute
		provider string
	}{
		{streamRoute{"embeddings", "/v1/embeddings", `{"model":"embedding-model","input":"hi"}`}, "org-text"},
		{nonStreaming(responsesRoute), "org-text"},
		{responsesRoute, "org-text"},
		{nonStreaming(translatedRoute), "org-text"},
		{translatedRoute, "org-text"},
		{nonStreaming(nativeRoute), "org-messages"},
		{nativeRoute, "org-messages"},
		{streamRoute{"count tokens", "/v1/messages/count_tokens", `{"model":"claude-sonnet-5-5","messages":[{"role":"user","content":"hi"}]}`}, "org-messages"},
	} {
		for _, key := range []string{"org-text", "org-messages", "unrestricted", "internal-restricted", "internal-unrestricted"} {
			t.Run(route.name+"/"+key, func(t *testing.T) {
				req := httptest.NewRequest(http.MethodPost, route.path, strings.NewReader(route.body))
				req.Header.Set("Content-Type", "application/json")
				req.Header.Set("Authorization", "Bearer test-"+key)
				w := httptest.NewRecorder()
				before := up.served()
				srv.httpServer.Handler.ServeHTTP(w, req)
				calls := up.served() - before
				if key == route.provider || key == "unrestricted" || key == "internal-unrestricted" {
					if w.Code != http.StatusOK || calls != 1 {
						t.Fatalf("status %d, provider calls %d; want 200 and one call: %s", w.Code, calls, w.Body.String())
					}
					return
				}
				if w.Code != http.StatusForbidden || calls != 0 {
					t.Fatalf("status %d, provider calls %d; want 403 and no calls: %s", w.Code, calls, w.Body.String())
				}
				var body struct {
					Type  string             `json:"type"`
					Error models.ErrorDetail `json:"error"`
				}
				if err := json.Unmarshal(w.Body.Bytes(), &body); err != nil {
					t.Fatal(err)
				}
				wantType := ""
				if strings.HasPrefix(route.path, "/v1/messages") {
					wantType = "error"
				}
				if body.Type != wantType || body.Error.Type != "permission_error" || body.Error.Code != "permission_denied" ||
					body.Error.Message != "API key does not have access to provider: "+route.provider {
					t.Errorf("unexpected provider permission response: %s", w.Body.String())
				}
			})
		}
	}
}
