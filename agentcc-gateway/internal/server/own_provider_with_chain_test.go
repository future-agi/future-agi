package server

import (
	"net/http"
	"strings"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/auth"
	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
	authplugin "github.com/futureagi/agentcc-gateway/internal/plugins/auth"
	"github.com/futureagi/agentcc-gateway/internal/providers"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

// An organization's own provider answers its model, also when the organization has saved a
// fallback chain and the gateway serves a model of that name at providers of its own. A
// customer's key may not use those: they are not called.
func TestAnOwnProviderAnswersWithAChainSaved(t *testing.T) {
	const org, key = "org-own", "sk-own-chain"
	for name, chains := range map[string]map[string][]string{
		"no chain": nil, "a chain of another model": {"other": {"spare"}}, "a chain of this model": {"shared": {"spare"}},
	} {
		for _, stream := range []string{"", `"stream":true,`} {
			for _, api := range []struct{ path, body string }{
				{"/v1/chat/completions", `"messages":[{"role":"user","content":"hi"}]`},
				{"/v1/messages", `"max_tokens":9,"messages":[{"role":"user","content":"hi"}]`},
				{"/v1/responses", `"input":"hi"`},
			} {
				for _, model := range []string{"shared", "mine/shared", "spare"} {
					t.Run(strings.Join([]string{name, stream, api.path, model}, "/"), func(t *testing.T) {
						mine, first, second, off := startFailoverHost(t, http.StatusOK), startFailoverHost(t, http.StatusOK), startFailoverHost(t, http.StatusOK), false
						cfg := config.DefaultConfig()
						for id, host := range map[string]*failoverHost{"gateway-a": first, "gateway-b": second} {
							cfg.Providers[id] = config.ProviderConfig{APIFormat: "openai", BaseURL: host.URL, APIKey: "k", Models: []string{"shared"}, AutoDiscover: &off}
						}
						cfg.Routing.Targets = map[string][]config.RoutingTargetConfig{"shared": {{Provider: "gateway-a"}, {Provider: "gateway-b"}}}
						cfg.Auth.Enabled = true
						cfg.Auth.Keys = []config.AuthKeyConfig{{Name: "own", Key: key, Owner: "o", KeyType: "byok", Metadata: map[string]string{"org_id": org}}}
						registry, err := providers.NewRegistry(cfg)
						if err != nil {
							t.Fatal(err)
						}
						orgs := tenant.NewStore()
						orgs.Set(org, &tenant.OrgConfig{
							Providers: map[string]*tenant.ProviderConfig{"mine": {Enabled: true, APIKey: "own", APIFormat: "openai", Models: []string{"shared", "spare"}}},
							Routing:   &tenant.RoutingConfig{ModelFallbacks: chains},
						})
						keys := auth.NewKeyStore(cfg.Auth)
						srv := New(cfg, "", registry, pipeline.NewEngine(authplugin.New(keys, true)), keys, nil, nil, nil, testModelDBPtr(), orgs, nil)
						releaseTestServer(t, srv)
						own := providers.NewOrgProviderCache(map[string]config.ProviderConfig{"mine": {BaseURL: mine.URL, APIFormat: "openai", Models: []string{"shared", "spare"}}}, false)
						t.Cleanup(own.EvictAll)
						srv.handlers.orgProviderCache = own
						srv.ready.Store(true)
						w := orgPolicyPost(srv, key, api.path, `{"model":"`+model+`",`+stream+api.body+`}`)
						asked := strings.TrimPrefix(model, "mine/")
						if w.Code != http.StatusOK || len(mine.calls()) != 1 || len(first.calls())+len(second.calls()) != 0 || !strings.Contains(w.Body.String(), `"model":"`+asked+`"`) {
							t.Errorf("HTTP %d after %d calls of the own provider and %d of the gateway's: %.300s", w.Code, len(mine.calls()), len(first.calls())+len(second.calls()), w.Body)
						}
					})
				}
			}
		}
	}
}
