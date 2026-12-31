package server

import (
	"context"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/accountpool"
	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/providers"
	"github.com/futureagi/agentcc-gateway/internal/routing"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

// sharedAccountModel is listed by its vendor's account and by an OpenRouter
// account, as "openai/gpt-6.3-astra" is by a ChatGPT and an OpenRouter one. (A
// ChatGPT account only ever calls OpenAI's own host, so xAI stands in for it.)
const sharedAccountModel = "xai/" + restingModel

type servedCall struct{ token, model string }

// sharedModelGateway has an xAI and an OpenRouter account that both list
// sharedAccountModel, and answers with the calls that reached a provider.
func sharedModelGateway(t *testing.T) (*restingGateway, map[string]string, func() []servedCall) {
	t.Helper()
	g := newRestingGateway(t, &tenant.OrgConfig{})
	g.srv.handlers.accessGroupChecker = routing.NewAccessGroupChecker(config.AccessGroupsConfig{
		"internal": {Models: []string{"*"}},
		"other":    {Models: []string{"anthropic/*"}},
	})
	var mu sync.Mutex
	var calls []servedCall
	up := &poolUpstream{calls: map[string]int{}}
	upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if !strings.HasSuffix(r.URL.Path, "/chat/completions") {
			up.ServeHTTP(w, r)
			return
		}
		var body struct {
			Model string `json:"model"`
		}
		_ = json.NewDecoder(r.Body).Decode(&body)
		mu.Lock()
		calls = append(calls, servedCall{strings.TrimPrefix(r.Header.Get("Authorization"), "Bearer "), body.Model})
		mu.Unlock()
		up.ServeHTTP(w, r)
	}))
	t.Cleanup(upstream.Close)
	mock := config.ProviderConfig{BaseURL: upstream.URL, APIFormat: "openai"}
	cache := providers.NewOrgProviderCache(map[string]config.ProviderConfig{"xai": mock, "openrouter": mock}, false)
	t.Cleanup(cache.EvictAll)
	g.srv.handlers.orgProviderCache = cache

	ids := map[string]string{}
	for provider, model := range map[string]string{"xai": restingModel, "openrouter": sharedAccountModel} {
		ids[provider] = g.connect(t, "alice", accountpool.ScopePersonal, func(r *accountpool.CreateAccountRequest) {
			r.Provider, r.OAuthAccessToken, r.Models = provider, "oa-"+provider, []string{model}
		})
	}
	return g, ids, func() []servedCall {
		mu.Lock()
		defer mu.Unlock()
		return append([]servedCall(nil), calls...)
	}
}

func groupKey(g *restingGateway, group string) string {
	_, key := g.srv.keyStore.Create("grouped", "alice", nil, nil, map[string]string{
		"org_id": "org-m", "user_id": "alice", "access_groups": group,
	})
	return key
}

func conversation(turns ...string) string {
	messages := []map[string]string{{"role": "system", "content": "You help."}}
	for i, text := range turns {
		role := "user"
		if i%2 == 1 {
			role = "assistant"
		}
		messages = append(messages, map[string]string{"role": role, "content": text})
	}
	body, _ := json.Marshal(map[string]any{"model": sharedAccountModel, "max_tokens": 8, "messages": messages})
	return string(body)
}

// Whichever connected account of a caller serves a model, a key whose access
// groups hold it may use it: OpenRouter lists other vendors' models under their
// own names, so the name's prefix is not the account's provider.
func TestAccessGroupKeyUsesAModelOfAnyConnectedAccount(t *testing.T) {
	for provider, want := range map[string]servedCall{
		"xai":        {"oa-xai", restingModel},
		"openrouter": {"oa-openrouter", sharedAccountModel},
	} {
		for name, model := range map[string]string{
			"as listed":                   sharedAccountModel,
			"with the account's provider": "openrouter/" + sharedAccountModel,
		} {
			if provider == "xai" && model != sharedAccountModel {
				continue
			}
			t.Run(provider+" "+name, func(t *testing.T) {
				g, ids, calls := sharedModelGateway(t)
				for other, id := range ids {
					if other != provider {
						g.srv.accountPoolMgr.MarkReauthRequired(id, true)
					}
				}
				w := g.post(groupKey(g, "internal"), "/v1/chat/completions", restingChat(model))
				if got := calls(); w.Code != http.StatusOK || len(got) != 1 || got[0] != want {
					t.Fatalf("status = %d, calls = %v, want %v; body=%s", w.Code, got, want, w.Body.String())
				}
			})
		}
	}
}

// A chat's later turns stay on the account of its first turn, where its prompt
// is cached and whose owner pays for it.
func TestChatStaysOnTheAccountOfItsFirstTurn(t *testing.T) {
	g, _, calls := sharedModelGateway(t)
	key := groupKey(g, "internal")
	// Another chat first, so that the two accounts do not start out equal.
	for _, body := range []string{
		conversation("another chat"),
		conversation("helllo"),
		conversation("helllo", "Hello!", "what can you do"),
		conversation("helllo", "Hello!", "what can you do", "Much.", "hello?"),
	} {
		if w := g.post(key, "/v1/chat/completions", body); w.Code != http.StatusOK {
			t.Fatalf("status = %d for %s: %s", w.Code, body, w.Body.String())
		}
	}
	got := calls()
	if len(got) != 4 {
		t.Fatalf("calls = %v, want 4", got)
	}
	if got[0] == got[1] {
		t.Errorf("both chats went to %v, want one on each account", got[0])
	}
	if got[2] != got[1] || got[3] != got[1] {
		t.Errorf("the chat's turns went to %v", got[1:])
	}
}

// A connected account does not widen what a key may use.
func TestConnectedAccountDoesNotWidenAccessGroups(t *testing.T) {
	g, ids, calls := sharedModelGateway(t)
	if w := g.post(groupKey(g, "other"), "/v1/chat/completions", restingChat(sharedAccountModel)); w.Code != http.StatusForbidden {
		t.Errorf("a model outside the key's groups: status = %d, want 403; body=%s", w.Code, w.Body.String())
	}
	if got := calls(); len(got) != 0 {
		t.Errorf("a refused request reached %v", got)
	}

	for name, tc := range map[string]struct {
		provider, model, account string
		want                     bool
	}{
		"the account's own model":     {"openrouter", sharedAccountModel, ids["openrouter"], true},
		"a model it does not list":    {"openrouter", "xai/grok-unlisted", ids["openrouter"], false},
		"another provider was chosen": {"operator", sharedAccountModel, ids["openrouter"], false},
		"an unknown account":          {"openrouter", sharedAccountModel, "pool_missing", false},
		"no account":                  {"openrouter", sharedAccountModel, "", false},
	} {
		rc := models.AcquireRequestContext()
		rc.Model, rc.Provider = tc.model, tc.provider
		rc.Metadata["key_access_groups"] = "internal"
		rc.Metadata["account_pool_id"] = tc.account
		if got := g.srv.handlers.enforceQualifiedModelAccess(httptest.NewRecorder(), context.Background(), rc, nil, tc.model); got != tc.want {
			t.Errorf("%s: allowed = %v, want %v", name, got, tc.want)
		}
		rc.Release()
	}
}
