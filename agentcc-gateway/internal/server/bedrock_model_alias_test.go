package server

import (
	"context"
	"encoding/json"
	"fmt"
	"net/http"
	"net/http/httptest"
	"slices"
	"strings"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/auth"
	budgetpkg "github.com/futureagi/agentcc-gateway/internal/budget"
	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/modeldb"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
	authplugin "github.com/futureagi/agentcc-gateway/internal/plugins/auth"
	budgetplugin "github.com/futureagi/agentcc-gateway/internal/plugins/budget"
	costplugin "github.com/futureagi/agentcc-gateway/internal/plugins/cost"
	loggingplugin "github.com/futureagi/agentcc-gateway/internal/plugins/logging"
	"github.com/futureagi/agentcc-gateway/internal/providers"
	"github.com/futureagi/agentcc-gateway/internal/routing"
)

const (
	bedrockAliasProvider = "bedrock-eu"
	bedrockAliasOld      = "bedrock/arn:aws:bedrock:us-east-1:000000000000:inference-profile/us.old-fixture"
	bedrockAliasARN      = "arn:aws:bedrock:eu-west-1:000000000000:inference-profile/eu.new-fixture"
	bedrockAliasNew      = "bedrock/" + bedrockAliasARN
	bedrockAliasCall     = "/model/{id}/converse " + bedrockAliasARN
	bedrockAliasCostUSD  = 0.005 // 1,000 input and 1,000 output tokens at $2/M and $3/M.
)

var bedrockAliasMechanisms = []struct {
	name      string
	configure func(*config.RoutingConfig)
}{
	{"targets", func(c *config.RoutingConfig) {
		c.Targets = map[string][]config.RoutingTargetConfig{
			bedrockAliasOld: {{Provider: bedrockAliasProvider, ModelOverride: bedrockAliasNew}},
		}
	}},
	{"conditional_routes", func(c *config.RoutingConfig) {
		c.ConditionalRoutes = []config.ConditionalRouteConfig{{
			Name:      "bedrock-retired-profile",
			Condition: config.ConditionConfig{Field: "model", Op: routing.OpEq, Value: bedrockAliasOld},
			Action:    config.RouteActionConfig{Provider: bedrockAliasProvider, ModelOverride: bedrockAliasNew},
		}}
	}},
}

func newBedrockAliasGateway(t *testing.T, route func(*config.RoutingConfig), setup func(*config.Config), extra ...pipeline.Plugin) (*Server, *okHost) {
	t.Helper()
	up := startOKHost(t, bedrockAliasProvider, []string{bedrockAliasARN})
	cfg := config.DefaultConfig()
	off := false
	cfg.Providers[bedrockAliasProvider] = config.ProviderConfig{
		APIFormat: "bedrock", BaseURL: up.URL, Models: []string{bedrockAliasNew},
		AWSRegion: "eu-west-1", AWSAccessKeyID: "fixture-access-id", AWSSecretAccessKey: "fixture-signing-material",
		AutoDiscover: &off, Local: &off,
	}
	if setup != nil {
		setup(cfg)
	}
	if !cfg.Auth.Enabled {
		// Without a key store, a sole provider is the fallback for unknown names.
		// A second provider keeps the keyless unknown-model control meaningful.
		cfg.Providers["other"] = config.ProviderConfig{
			APIFormat: "openai", BaseURL: up.URL, Models: []string{"other-model"}, AutoDiscover: &off, Local: &off,
		}
	}
	route(&cfg.Routing)

	input, output, oldRate := 2e-6, 3e-6, 9e-6
	cfg.ModelDatabase.Overrides = map[string]config.ModelOverrideConfig{
		bedrockAliasNew: {Mode: "chat", Provider: bedrockAliasProvider, Pricing: &config.PricingOverrideConfig{InputPerToken: &input, OutputPerToken: &output}},
		bedrockAliasOld: {Mode: "chat", Provider: bedrockAliasProvider, Pricing: &config.PricingOverrideConfig{InputPerToken: &oldRate, OutputPerToken: &oldRate}},
	}
	mdb := testModelDBPtr()
	mdb.Store(modeldb.New(nil, ConvertModelOverrides(cfg.ModelDatabase.Overrides)))
	registry, err := providers.NewRegistry(cfg)
	if err != nil {
		t.Fatalf("registry: %v", err)
	}
	t.Cleanup(func() { registry.Close() })
	var keyStore *auth.KeyStore
	plugins := []pipeline.Plugin{costplugin.New(true, mdb.Load, nil, nil)}
	if cfg.Auth.Enabled {
		keyStore = auth.NewKeyStore(cfg.Auth)
		plugins = append(plugins, authplugin.New(keyStore, true))
	}
	srv := New(cfg, "", registry, pipeline.NewEngine(append(plugins, extra...)...), keyStore, nil, nil, nil, mdb, nil, nil)
	releaseTestServer(t, srv)
	srv.ready.Store(true)
	return srv, up
}

func bedrockAliasChat(srv *Server, key, model string) *httptest.ResponseRecorder {
	body := fmt.Sprintf(`{"model":%q,"messages":[{"role":"user","content":"hi"}]}`, model)
	r := httptest.NewRequest(http.MethodPost, "/v1/chat/completions", strings.NewReader(body))
	r.Header.Set("Content-Type", "application/json")
	if key != "" {
		r.Header.Set("Authorization", "Bearer "+key)
	}
	w := httptest.NewRecorder()
	srv.httpServer.Handler.ServeHTTP(w, r)
	return w
}

func TestBedrockOldModelAliasRouting(t *testing.T) {
	for _, mechanism := range bedrockAliasMechanisms {
		t.Run(mechanism.name, func(t *testing.T) {
			// Keyless global routing emits the log entry; internal keys are
			// intentionally excluded from request logs.
			sink := startR7LogSink(t)
			flusher := loggingplugin.NewLogFlusher(sink.URL, "", time.Hour, 100)
			logger := loggingplugin.New(config.RequestLoggingConfig{Enabled: true}, nil)
			logger.SetFlusher(flusher)
			t.Cleanup(logger.Close)
			srv, up := newBedrockAliasGateway(t, mechanism.configure, nil, logger)

			for _, model := range []string{bedrockAliasOld, bedrockAliasNew} {
				w := bedrockAliasChat(srv, "", model)
				if w.Code != http.StatusOK {
					t.Fatalf("chat for %q: status %d, want 200: %s", model, w.Code, w.Body)
				}
				if got := w.Header().Get("x-agentcc-provider"); got != bedrockAliasProvider {
					t.Errorf("provider for %q = %q, want %q", model, got, bedrockAliasProvider)
				}
				if got := w.Header().Get("x-agentcc-model-used"); got != bedrockAliasARN {
					t.Errorf("model used for %q = %q, want %q", model, got, bedrockAliasARN)
				}
				var resp models.ChatCompletionResponse
				if err := json.Unmarshal(w.Body.Bytes(), &resp); err != nil {
					t.Fatal(err)
				}
				if resp.Model != bedrockAliasARN || !usageIs(resp.Usage, 1000, 1000, 2000) {
					t.Errorf("response for %q: model = %q, usage = %+v; want resolved ARN and 1000/1000/2000 tokens", model, resp.Model, resp.Usage)
				}
			}
			w := bedrockAliasChat(srv, "", "bedrock/arn:aws:bedrock:eu-west-1:000000000000:inference-profile/eu.unknown-fixture")
			if w.Code != http.StatusNotFound || r7Code(w) != "model_not_found" {
				t.Errorf("unknown model: status %d, want 404 model_not_found: %s", w.Code, w.Body)
			}
			if seen, _ := up.calls(); !slices.Equal(seen, []string{bedrockAliasCall, bedrockAliasCall}) {
				t.Errorf("upstream calls = %q, want two Converse calls for the new ARN only", seen)
			}

			ctx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
			defer cancel()
			flusher.Close(ctx)
			sink.mu.Lock()
			defer sink.mu.Unlock()
			served := 0
			for _, row := range sink.entries {
				if row["status_code"] != float64(http.StatusOK) {
					continue
				}
				served++
				if row["resolved_model"] != bedrockAliasARN || row["provider"] != bedrockAliasProvider ||
					row["total_tokens"] != float64(2000) || row["cost"] != bedrockAliasCostUSD {
					t.Errorf("served log: model=%v resolved_model=%v provider=%v tokens=%v cost=%v; want new ARN, Bedrock, 2000 tokens and $%.3f", row["model"], row["resolved_model"], row["provider"], row["total_tokens"], row["cost"], bedrockAliasCostUSD)
				}
			}
			if served != 2 {
				t.Errorf("served request logs = %d, want 2", served)
			}
		})
	}
}

func TestBedrockOldModelAliasPolicy(t *testing.T) {
	for _, mechanism := range bedrockAliasMechanisms {
		t.Run(mechanism.name, func(t *testing.T) {
			const scoped = "fixture-old-name-only"
			const entitled = "fixture-unrestricted"
			budgetCfg := config.BudgetsConfig{
				Enabled:       true,
				DefaultPeriod: "total",
				Org:           &config.BudgetLevelConfig{Limit: 1, PerModel: map[string]float64{bedrockAliasNew: 0.004}},
			}
			newGateway := func(t *testing.T) (*Server, *okHost, *budgetpkg.Tracker) {
				t.Helper()
				tracker := budgetpkg.NewTracker(budgetCfg)
				budget := budgetplugin.New(tracker, budgetplugin.NewPricingLookup(nil), true, nil)
				srv, up := newBedrockAliasGateway(t, mechanism.configure, func(c *config.Config) {
					c.Auth.Enabled = true
					c.Auth.Keys = []config.AuthKeyConfig{
						{Name: "old-only", Key: scoped, Owner: "fixture", KeyType: "internal", Metadata: map[string]string{"access_groups": "old-only"}},
						{Name: "unrestricted", Key: entitled, Owner: "fixture", KeyType: "internal"},
					}
					c.Routing.AccessGroups = config.AccessGroupsConfig{"old-only": {Models: []string{bedrockAliasOld}}}
				}, budget)
				return srv, up, tracker
			}

			t.Run("access_group", func(t *testing.T) {
				srv, up, tracker := newGateway(t)
				for _, name := range []string{bedrockAliasNew, bedrockAliasOld} {
					w := bedrockAliasChat(srv, scoped, name)
					if w.Code != http.StatusForbidden || r7Code(w) != "permission_denied" {
						t.Errorf("old-name-only key requesting %q: status %d, want 403 permission_denied", name, w.Code)
					}
				}
				if seen, _ := up.calls(); len(seen) != 0 {
					t.Errorf("refused requests made %d upstream calls, want none", len(seen))
				}
				if total, _ := tracker.GetSpend("org", ""); total != 0 {
					t.Errorf("refused requests recorded $%.6f spend, want zero", total)
				}
			})

			t.Run("resolved_price_and_budget", func(t *testing.T) {
				srv, up, tracker := newGateway(t)
				w := bedrockAliasChat(srv, entitled, bedrockAliasOld)
				if w.Code != http.StatusOK {
					t.Fatalf("entitled caller: status %d, want 200: %s", w.Code, w.Body)
				}
				if got := w.Header().Get("x-agentcc-cost"); got != "0.005000" {
					t.Errorf("cost = %q, want $0.005000 at the new name's rates, not $0.018000 at the old name's rates", got)
				}
				total, perModel := tracker.GetSpend("org", "")
				if got, want := models.SpendMicros(total), models.SpendMicros(bedrockAliasCostUSD); got != want {
					t.Errorf("budget amount = %d micros, want %d at the new name's rates", got, want)
				}
				if len(perModel) != 1 || models.SpendMicros(perModel[bedrockAliasNew]) != models.SpendMicros(bedrockAliasCostUSD) {
					t.Errorf("per-model budget spend = %v, want $%.6f under the new name only", perModel, bedrockAliasCostUSD)
				}
				// The first request had a positive balance when admitted, but
				// its actual cost exhausted the resolved model's $0.004 budget.
				w = bedrockAliasChat(srv, entitled, bedrockAliasOld)
				if w.Code != http.StatusTooManyRequests || r7Code(w) != "budget_exceeded" {
					t.Errorf("next alias request: status %d, want 429 budget_exceeded", w.Code)
				}
				if seen, _ := up.calls(); !slices.Equal(seen, []string{bedrockAliasCall}) {
					t.Errorf("upstream calls = %q, want only the first Converse call for the new ARN", seen)
				}
			})
		})
	}
}
