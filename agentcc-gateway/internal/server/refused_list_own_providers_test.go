package server

import (
	"context"
	"errors"
	"fmt"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/accountpool"
	"github.com/futureagi/agentcc-gateway/internal/auth"
	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

// No provider serves the model, and each entry of the list that the caller sent is
// refused. A key that may use only the providers of its organization gets the first
// refusal, as a key gets it that may use the gateway's own. Without a list, the
// fallback that the organization has configured does not change the error.
func TestARefusedListAnswersTheSameOnTheOrganizationsOwnProviders(t *testing.T) {
	var keys []config.AuthKeyConfig
	budgets := map[string]config.BudgetLevelConfig{}
	for _, keyType := range []string{"internal", "user"} {
		spent, denied := o1057Key("spent-"+keyType, nil, o1057X, o1057Y), o1057Key("denied-"+keyType, nil, o1057X)
		spent.KeyType, denied.KeyType = keyType, keyType
		keys = append(keys, spent, denied)
		budgets[spent.Name] = config.BudgetLevelConfig{Limit: 1, PerModel: map[string]float64{o1057Y: 0.004}}
	}
	g := newCFO1057Gateway(t, cfO1057Setup{source: "org", resolution: true, keys: keys,
		budget: &config.BudgetsConfig{Enabled: true, DefaultPeriod: "total", Keys: budgets}})
	if err := g.srv.handlers.tenantStore.Set(cfO1057Org, &tenant.OrgConfig{Providers: map[string]*tenant.ProviderConfig{
		"own-provider": {Enabled: true, APIKey: "fixture", BaseURL: "https://api.openai.com/v1", APIFormat: "openai", Models: []string{o1057Y, o1057Z}},
	}, Routing: &tenant.RoutingConfig{FallbackEnabled: true, ModelFallbacks: map[string][]string{o1057X: {o1057Y}}}}); err != nil {
		t.Fatal(err)
	}
	for name := range budgets {
		g.tracker.RecordSpendUsers("", []string{"fixture-owner"}, name, o1057Y, nil, cfO1057CostUSD)
	}
	for _, tc := range []struct {
		key    string
		list   []string
		status int
		code   string
	}{
		{"spent", nil, http.StatusNotFound, "model_not_found"},
		{"spent", []string{"o1057-no-such-model"}, http.StatusNotFound, "model_not_found"},
		{"spent", []string{o1057Y}, http.StatusTooManyRequests, "budget_exceeded"},
		{"spent", []string{o1057Y, "o1057-no-such-model"}, http.StatusTooManyRequests, "budget_exceeded"},
		{"spent", []string{o1057Y, o1057Z}, http.StatusTooManyRequests, "budget_exceeded"},
		{"spent", []string{o1057Z, o1057Y}, http.StatusForbidden, codeModelNotPermitted},
		{"denied", []string{o1057Y}, http.StatusForbidden, codeModelNotPermitted},
	} {
		for _, keyType := range []string{"internal", "user"} {
			for _, stream := range []bool{false, true} {
				t.Run(fmt.Sprintf("%s/%s/%v/stream=%t", keyType, tc.key, tc.list, stream), func(t *testing.T) {
					list := ""
					if tc.list != nil {
						list = fmt.Sprintf(`"models":["%s"],`, strings.Join(tc.list, `","`))
					}
					r := httptest.NewRequest(http.MethodPost, "/v1/chat/completions", strings.NewReader(fmt.Sprintf(
						`{"model":%q,%s"stream":%t,"messages":[{"role":"user","content":"hi"}]}`, o1057X, list, stream)))
					r.Header.Set("Content-Type", "application/json")
					r.Header.Set("Authorization", "Bearer fixture-"+tc.key+"-"+keyType)
					w := httptest.NewRecorder()
					g.srv.httpServer.Handler.ServeHTTP(w, r)
					if w.Code != tc.status || r7Code(w) != tc.code {
						t.Errorf("HTTP %d %s, want %d %s: %.300s", w.Code, r7Code(w), tc.status, tc.code, w.Body)
					}
				})
			}
		}
	}
}

// A provider of the organization that cannot be set up says more about the call than a
// refused model of its list: its error stays.
func TestARefusedListLeavesTheErrorOfAProviderThatCannotBeSetUp(t *testing.T) {
	cfg := config.DefaultConfig()
	key := o1057Key("scoped", nil)
	key.KeyType, key.Providers = "user", []string{"another-provider"}
	cfg.Auth.Keys = []config.AuthKeyConfig{key}
	srv, _ := adaptiveServer(t, cfg)
	orgCfg := &tenant.OrgConfig{Providers: map[string]*tenant.ProviderConfig{
		"own-provider": {Enabled: true, APIKey: "fixture", BaseURL: "https://api.openai.com/v1", APIFormat: "openai", Models: []string{o1057Y}},
	}}
	store := tenant.NewStore()
	if err := store.Set(cfO1057Org, orgCfg); err != nil {
		t.Fatal(err)
	}
	srv.handlers.tenantStore, srv.handlers.keyStore = store, auth.NewKeyStore(cfg.Auth)
	resolve := func(ctx context.Context) error {
		rc := &models.RequestContext{Model: o1057X, Request: &models.ChatCompletionRequest{Model: o1057X},
			Metadata: map[string]string{"org_id": cfO1057Org, "key_type": "user", "authorization": "Bearer " + key.Key}}
		rc.Routing.Models = []string{o1057Y}
		_, _, err := srv.handlers.resolveProviderFor(ctx, rc, orgCfg, orgCfg, o1057X)
		return err
	}
	var refused *models.APIError
	if err := resolve(context.Background()); !errors.As(err, &refused) || refused.Status != http.StatusForbidden {
		t.Errorf("the list is not refused: %v", err)
	}
	setup := errors.New("fixture setup failure")
	if err := resolve(withOrgBuildError(context.Background(), setup)); !errors.Is(err, setup) {
		t.Errorf("the answer is %v, want that of the provider", err)
	}
}

// Connected accounts for the model that only rest answer in place of a refused list, also
// when the caller names the model with a routing suffix.
func TestARefusedListLeavesTheAnswerOfAccountsThatRest(t *testing.T) {
	g := newRestingGateway(t, &tenant.OrgConfig{Providers: restingOwnProvider()})
	id := g.connect(t, "admin", accountpool.ScopeWorkspacePool, nil)
	key := g.key(t, "alice", nil, []string{"xai"}) // not the provider of the list
	g.rest(id, 90*time.Second)
	for field, list := range map[string]string{
		"models":    `{"models":["` + restingOwnModel + `"],`,
		"fallbacks": `{"fallbacks":[{"model":"` + restingOwnModel + `"}],`,
	} {
		post := func(model string) *httptest.ResponseRecorder {
			return g.post(key, "/v1/chat/completions", strings.Replace(restingChat(model), "{", list, 1))
		}
		t.Run(field, func(t *testing.T) {
			if w := post("no-such-model"); w.Code != http.StatusForbidden {
				t.Errorf("a model without accounts = %d, want the refusal of the list: %.300s", w.Code, w.Body)
			}
			for _, suffix := range []string{"", ":nitro"} {
				g.wantResting(t, post(restingModel+suffix), 80, 90)
			}
		})
	}
}
