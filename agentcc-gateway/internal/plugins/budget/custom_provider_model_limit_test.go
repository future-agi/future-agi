package budget

import (
	"context"
	"fmt"
	"os"
	"slices"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"time"

	budgetpkg "github.com/futureagi/agentcc-gateway/internal/budget"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/redisstate"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

func testTenantStoreWithProviders(orgID string, budgets *tenant.BudgetsConfig, providers ...string) *tenant.Store {
	store := tenant.NewStore()
	provMap := make(map[string]*tenant.ProviderConfig, len(providers))
	for _, name := range providers {
		provMap[name] = &tenant.ProviderConfig{Enabled: true, APIKey: "made-up"}
	}
	store.Set(orgID, &tenant.OrgConfig{
		Providers: provMap,
		Budgets:   budgets,
	})
	return store
}

type modelSpendRedisStub struct {
	mu     sync.Mutex
	total  map[string]float64
	models map[string]map[string]float64
}

func newModelSpendRedisStub() *modelSpendRedisStub {
	return &modelSpendRedisStub{
		total:  make(map[string]float64),
		models: make(map[string]map[string]float64),
	}
}

func (s *modelSpendRedisStub) bucket(org, level, key, period string) string {
	return org + "|" + level + "|" + key + "|" + period
}

func (s *modelSpendRedisStub) GetSpends(org string, levels []budgetpkg.SpendLevel) []budgetpkg.SpendReading {
	return readEach(s.GetSpend, org, levels)
}

func (s *modelSpendRedisStub) Available() bool { return true }

func (s *modelSpendRedisStub) RecordSpend(org, level, key, period, model string, cost float64) (float64, bool) {
	s.mu.Lock()
	defer s.mu.Unlock()
	b := s.bucket(org, level, key, period)
	s.total[b] += cost
	if model != "" {
		if s.models[b] == nil {
			s.models[b] = make(map[string]float64)
		}
		s.models[b][model] += cost
	}
	return s.total[b], true
}

func (s *modelSpendRedisStub) GetSpend(org, level, key, period string) (float64, map[string]float64, bool) {
	s.mu.Lock()
	defer s.mu.Unlock()
	b := s.bucket(org, level, key, period)
	out := make(map[string]float64, len(s.models[b]))
	for m, v := range s.models[b] {
		out[m] = v
	}
	return s.total[b], out, true
}

func TestOrgPerModelLimitMatchesCustomConnectionAcrossLevels(t *testing.T) {
	const orgID = "org-custom-conn"
	levelCases := []struct {
		name     string
		makeCfg  func(lc *tenant.BudgetLevelConfig) *tenant.BudgetsConfig
		metadata map[string]string
		reqTags  []string
	}{
		{
			name: "key",
			makeCfg: func(lc *tenant.BudgetLevelConfig) *tenant.BudgetsConfig {
				return &tenant.BudgetsConfig{Enabled: true, DefaultPeriod: "monthly", Keys: map[string]*tenant.BudgetLevelConfig{"k1": lc}}
			},
			metadata: map[string]string{tenant.MetadataKeyOrgID: orgID, "auth_key_name": "k1"},
		},
		{
			name: "team",
			makeCfg: func(lc *tenant.BudgetLevelConfig) *tenant.BudgetsConfig {
				return &tenant.BudgetsConfig{Enabled: true, DefaultPeriod: "monthly", Teams: map[string]*tenant.BudgetLevelConfig{"eng": lc}}
			},
			metadata: map[string]string{tenant.MetadataKeyOrgID: orgID, "key_team": "eng"},
		},
		{
			name: "user",
			makeCfg: func(lc *tenant.BudgetLevelConfig) *tenant.BudgetsConfig {
				return &tenant.BudgetsConfig{Enabled: true, DefaultPeriod: "monthly", Users: map[string]*tenant.BudgetLevelConfig{"alice": lc}}
			},
			metadata: map[string]string{tenant.MetadataKeyOrgID: orgID, "auth_key_owner": "alice"},
		},
		{
			name: "tag",
			makeCfg: func(lc *tenant.BudgetLevelConfig) *tenant.BudgetsConfig {
				return &tenant.BudgetsConfig{Enabled: true, DefaultPeriod: "monthly", Tags: map[string]*tenant.BudgetLevelConfig{"env:prod": lc}}
			},
			metadata: map[string]string{tenant.MetadataKeyOrgID: orgID, "tag:env": "prod"},
		},
		{
			name: "request_tag",
			makeCfg: func(lc *tenant.BudgetLevelConfig) *tenant.BudgetsConfig {
				cp := *lc
				cp.RequestTags = true
				return &tenant.BudgetsConfig{Enabled: true, DefaultPeriod: "monthly", Tags: map[string]*tenant.BudgetLevelConfig{"env:prod": &cp}}
			},
			metadata: map[string]string{tenant.MetadataKeyOrgID: orgID},
			reqTags:  []string{"env:prod"},
		},
	}

	spellings := []struct {
		name      string
		providers []string
		limitKey  string
		callModel string
	}{
		{"bare limit, custom-prefixed call", []string{"my-connection"}, "m1", "my-connection/m1"},
		{"custom-prefixed limit, bare call", []string{"my-connection"}, "my-connection/m1", "m1"},
		{"case-insensitive custom connection", []string{"My-Connection"}, "m1", "my-connection/m1"},
		{"mixed-case call against lowercase connection", []string{"my-connection"}, "m1", "My-Connection/m1"},
		{"custom connection with suffix", []string{"openai-2"}, "m1", "openai-2/m1"},
	}

	for _, lc := range levelCases {
		for _, ownLimit := range []float64{100, 0} {
			for _, sp := range spellings {
				t.Run(lc.name+"/"+sp.name, func(t *testing.T) {
					cfg := lc.makeCfg(&tenant.BudgetLevelConfig{
						Limit:         ownLimit,
						Action:        tenant.BudgetActionBlock,
						PerModel:      map[string]float64{sp.limitKey: 5},
						PerModelAlone: ownLimit == 0,
					})
					p := New(nil, testPricing(), false, testTenantStoreWithProviders(orgID, cfg, sp.providers...))
					mk := func() *models.RequestContext {
						rc := makeRC(sp.callModel, sp.providers[0], copyMeta(lc.metadata))
						rc.Agent.Tags = lc.reqTags
						return rc
					}

					first := mk()
					if res := p.ProcessRequest(context.Background(), first); res.Error != nil {
						t.Fatalf("first request (own=%v) unexpectedly refused: %v", ownLimit, res.Error)
					}
					first.Metadata["cost"] = "6"
					first.Response = &models.ChatCompletionResponse{}
					p.ProcessResponse(context.Background(), first)

					second := mk()
					if res := p.ProcessRequest(context.Background(), second); res.Error == nil {
						t.Fatalf("second request (own=%v) was admitted after spending $6 against $5 limit", ownLimit)
					}
				})
			}
		}
	}

	// Throttle action must also enforce custom-prefixed calls against bare limits.
	t.Run("throttle action", func(t *testing.T) {
		cfg := &tenant.BudgetsConfig{
			Enabled:       true,
			DefaultPeriod: "monthly",
			Keys: map[string]*tenant.BudgetLevelConfig{
				"k1": {Limit: 100, Action: tenant.BudgetActionThrottle, ThrottleRPM: 1, PerModel: map[string]float64{"m1": 5}},
			},
		}
		p := New(nil, testPricing(), false, testTenantStoreWithProviders(orgID, cfg, "my-connection"))
		mk := func() *models.RequestContext {
			return makeRC("my-connection/m1", "my-connection", map[string]string{tenant.MetadataKeyOrgID: orgID, "auth_key_name": "k1"})
		}
		first := mk()
		if res := p.ProcessRequest(context.Background(), first); res.Error != nil {
			t.Fatalf("first request refused: %v", res.Error)
		}
		first.Metadata["cost"] = "6"
		first.Response = &models.ChatCompletionResponse{}
		p.ProcessResponse(context.Background(), first)

		// First call past the limit takes the 1 RPM throttle slot.
		if res := p.ProcessRequest(context.Background(), mk()); res.Error != nil {
			t.Fatalf("first throttled slot refused: %v", res.Error)
		}
		// Second call in the same minute must be throttled.
		if res := p.ProcessRequest(context.Background(), mk()); res.Error == nil || res.Error.Code != "budget_throttled" {
			t.Fatalf("second throttled call = %v, want budget_throttled", res.Error)
		}
	})

	// Alternating plain and custom-prefixed calls with limits under both names share one counter.
	t.Run("alternating plain and prefixed share one counter", func(t *testing.T) {
		cfg := &tenant.BudgetsConfig{
			Enabled:       true,
			DefaultPeriod: "monthly",
			Keys: map[string]*tenant.BudgetLevelConfig{
				"k1": {Limit: 100, Action: tenant.BudgetActionBlock, PerModel: map[string]float64{"m1": 5, "my-connection/m1": 5}},
			},
		}
		p := New(nil, testPricing(), false, testTenantStoreWithProviders(orgID, cfg, "my-connection"))
		admitted := 0
		for i := 0; i < 6; i++ {
			model := "m1"
			if i%2 == 1 {
				model = "my-connection/m1"
			}
			rc := makeRC(model, "my-connection", map[string]string{tenant.MetadataKeyOrgID: orgID, "auth_key_name": "k1"})
			if res := p.ProcessRequest(context.Background(), rc); res.Error != nil {
				continue
			}
			admitted++
			rc.Metadata["cost"] = "2"
			rc.Response = &models.ChatCompletionResponse{}
			p.ProcessResponse(context.Background(), rc)
		}
		if admitted != 3 {
			t.Fatalf("admitted %d calls ($2 each under $5 shared limit), want 3", admitted)
		}
	})
}

func TestOrgPerModelLimitPreservesTwoSlashAndMakerSeparation(t *testing.T) {
	const orgID = "org-routers"
	cases := []struct {
		name        string
		providers   []string
		limitKey    string
		callModel   string
		wantRefused bool
	}{
		{"known router two-slash matches maker/model", []string{"openrouter"}, "meta-llama/m1", "openrouter/meta-llama/m1", true},
		{"known router limit matches maker/model call", []string{"openrouter"}, "openrouter/meta-llama/m1", "meta-llama/m1", true},
		{"custom router two-slash matches maker/model", []string{"my-router"}, "meta-llama/m1", "my-router/meta-llama/m1", true},
		{"custom router limit matches maker/model call", []string{"my-router"}, "my-router/meta-llama/m1", "meta-llama/m1", true},
		{"distinct makers stay separate under custom router", []string{"my-router"}, "meta-llama/m1", "my-router/other-maker/m1", false},
		{"distinct makers stay separate directly", []string{"openrouter"}, "meta-llama/m1", "other-maker/m1", false},
		// Bare m1 does not match unconfigured maker namespace meta-llama/m1 so
		// distinct makers' models with the same leaf name do not collide.
		{"bare limit does not match unconfigured maker prefix", []string{"openrouter"}, "m1", "meta-llama/m1", false},
		{"bare limit does not match maker behind custom router", []string{"my-router"}, "m1", "my-router/meta-llama/m1", false},
	}

	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			cfg := &tenant.BudgetsConfig{
				Enabled:       true,
				DefaultPeriod: "monthly",
				Keys: map[string]*tenant.BudgetLevelConfig{
					"k1": {Limit: 100, Action: tenant.BudgetActionBlock, PerModel: map[string]float64{tc.limitKey: 5}},
				},
			}
			p := New(nil, testPricing(), false, testTenantStoreWithProviders(orgID, cfg, tc.providers...))
			mk := func() *models.RequestContext {
				return makeRC(tc.callModel, tc.providers[0], map[string]string{tenant.MetadataKeyOrgID: orgID, "auth_key_name": "k1"})
			}
			first := mk()
			if res := p.ProcessRequest(context.Background(), first); res.Error != nil {
				t.Fatalf("first call refused: %v", res.Error)
			}
			first.Metadata["cost"] = "6"
			first.Response = &models.ChatCompletionResponse{}
			p.ProcessResponse(context.Background(), first)

			gotRefused := p.ProcessRequest(context.Background(), mk()).Error != nil
			if gotRefused != tc.wantRefused {
				t.Fatalf("limit %q, call %q: refused = %v, want %v", tc.limitKey, tc.callModel, gotRefused, tc.wantRefused)
			}
		})
	}
}

func TestOrgPerModelLimitCustomConnectionNamedLikeMakerOrKnownProvider(t *testing.T) {
	const orgID = "org-collision"
	cases := []struct {
		name        string
		providers   []string
		limitKey    string
		callModel   string
		wantRefused bool
	}{
		{"custom connection named meta-llama matches bare limit", []string{"meta-llama", "openrouter"}, "m1", "meta-llama/m1", true},
		{"openrouter/meta-llama/m1 still matches meta-llama/m1 when meta-llama is a connection", []string{"meta-llama", "openrouter"}, "meta-llama/m1", "openrouter/meta-llama/m1", true},
		{"meta-llama/m1 still matches openrouter/meta-llama/m1 when meta-llama is a connection", []string{"meta-llama", "openrouter"}, "openrouter/meta-llama/m1", "meta-llama/m1", true},
		{"other maker stays distinct even when meta-llama is a connection", []string{"meta-llama", "openrouter"}, "meta-llama/m1", "openrouter/other-maker/m1", false},
		{"custom connection colliding with known provider openai", []string{"openai"}, "m1", "openai/m1", true},
		{"custom connection colliding with known provider mixed case", []string{"OpenAI"}, "m1", "OpenAI/m1", true},
	}

	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			cfg := &tenant.BudgetsConfig{
				Enabled:       true,
				DefaultPeriod: "monthly",
				Keys: map[string]*tenant.BudgetLevelConfig{
					"k1": {Limit: 100, Action: tenant.BudgetActionBlock, PerModel: map[string]float64{tc.limitKey: 5}},
				},
			}
			p := New(nil, testPricing(), false, testTenantStoreWithProviders(orgID, cfg, tc.providers...))
			mk := func() *models.RequestContext {
				return makeRC(tc.callModel, tc.providers[0], map[string]string{tenant.MetadataKeyOrgID: orgID, "auth_key_name": "k1"})
			}
			first := mk()
			if res := p.ProcessRequest(context.Background(), first); res.Error != nil {
				t.Fatalf("first call refused: %v", res.Error)
			}
			first.Metadata["cost"] = "6"
			first.Response = &models.ChatCompletionResponse{}
			p.ProcessResponse(context.Background(), first)

			gotRefused := p.ProcessRequest(context.Background(), mk()).Error != nil
			if gotRefused != tc.wantRefused {
				t.Fatalf("providers=%v limit=%q call=%q: refused = %v, want %v", tc.providers, tc.limitKey, tc.callModel, gotRefused, tc.wantRefused)
			}
		})
	}
}

func TestOrgPerModelLimitSpendKeyContinuity(t *testing.T) {
	const orgID = "org-continuity"
	newPlugin := func(redis *modelSpendRedisStub, limitKey string, limit float64) *Plugin {
		cfg := &tenant.BudgetsConfig{
			Enabled:       true,
			DefaultPeriod: "monthly",
			Keys: map[string]*tenant.BudgetLevelConfig{
				"k1": {Limit: 100, Action: tenant.BudgetActionBlock, PerModel: map[string]float64{limitKey: limit}},
			},
		}
		p := New(nil, testPricing(), false, testTenantStoreWithProviders(orgID, cfg, "my-connection"))
		p.SetRedisBudget(redis)
		return p
	}

	t.Run("finds existing bare-model spend recorded before upgrade", func(t *testing.T) {
		redis := newModelSpendRedisStub()
		redis.RecordSpend(orgID, "key", "k1", "monthly", "m1", 5.5)
		p := newPlugin(redis, "m1", 5)

		rc := makeRC("my-connection/m1", "my-connection", map[string]string{tenant.MetadataKeyOrgID: orgID, "auth_key_name": "k1"})
		if res := p.ProcessRequest(context.Background(), rc); res.Error == nil {
			t.Fatal("call to my-connection/m1 admitted despite $5.50 bare spend in Redis")
		}
	})

	t.Run("combines legacy unstripped and canonical spend in Redis", func(t *testing.T) {
		redis := newModelSpendRedisStub()
		redis.RecordSpend(orgID, "key", "k1", "monthly", "my-connection/m1", 3)
		redis.RecordSpend(orgID, "key", "k1", "monthly", "m1", 2.5)
		p := newPlugin(redis, "m1", 5)

		for _, callModel := range []string{"my-connection/m1", "m1"} {
			rc := makeRC(callModel, "my-connection", map[string]string{tenant.MetadataKeyOrgID: orgID, "auth_key_name": "k1"})
			if res := p.ProcessRequest(context.Background(), rc); res.Error == nil {
				t.Fatalf("call to %q admitted despite $5.50 combined spend in Redis", callModel)
			}
		}
	})

	t.Run("does not double count local and Redis canonical spend", func(t *testing.T) {
		redis := newModelSpendRedisStub()
		p := newPlugin(redis, "m1", 5)

		for i := 0; i < 2; i++ {
			rc := makeRC("my-connection/m1", "my-connection", map[string]string{tenant.MetadataKeyOrgID: orgID, "auth_key_name": "k1"})
			if res := p.ProcessRequest(context.Background(), rc); res.Error != nil {
				t.Fatalf("call %d unexpectedly refused: %v", i+1, res.Error)
			}
			rc.Metadata["cost"] = "2"
			rc.Response = &models.ChatCompletionResponse{}
			p.ProcessResponse(context.Background(), rc)
		}

		// After $4 spent (< $5), third call must still be admitted.
		rc3 := makeRC("my-connection/m1", "my-connection", map[string]string{tenant.MetadataKeyOrgID: orgID, "auth_key_name": "k1"})
		if res := p.ProcessRequest(context.Background(), rc3); res.Error != nil {
			t.Fatalf("third call at $4 of $5 refused: %v", res.Error)
		}
		rc3.Metadata["cost"] = "2"
		rc3.Response = &models.ChatCompletionResponse{}
		p.ProcessResponse(context.Background(), rc3)

		// After $6 spent (>= $5), fourth call must be refused.
		rc4 := makeRC("my-connection/m1", "my-connection", map[string]string{tenant.MetadataKeyOrgID: orgID, "auth_key_name": "k1"})
		if res := p.ProcessRequest(context.Background(), rc4); res.Error == nil {
			t.Fatal("fourth call at $6 of $5 admitted")
		}
	})
}

func TestOrgPerModelLimitCheckHopAndFallbackHoldWithCustomConnection(t *testing.T) {
	const orgID = "org-hops"

	t.Run("CheckHop refuses custom-prefixed fallback when bare limit spent", func(t *testing.T) {
		cfg := &tenant.BudgetsConfig{
			Enabled:       true,
			DefaultPeriod: "monthly",
			Keys: map[string]*tenant.BudgetLevelConfig{
				"k1": {Limit: 100, Action: tenant.BudgetActionBlock, PerModel: map[string]float64{"m1": 5}},
			},
		}
		p := New(nil, testPricing(), false, testTenantStoreWithProviders(orgID, cfg, "my-connection"))
		spendRC := makeRC("my-connection/m1", "my-connection", map[string]string{tenant.MetadataKeyOrgID: orgID, "auth_key_name": "k1", "cost": "6"})
		spendRC.Response = &models.ChatCompletionResponse{}
		p.ProcessResponse(context.Background(), spendRC)

		hopRC := makeRC("primary", "openai", map[string]string{tenant.MetadataKeyOrgID: orgID, "auth_key_name": "k1"})
		if err := p.CheckHop(context.Background(), hopRC, "my-connection", "my-connection/m1"); err == nil {
			t.Fatal("CheckHop(my-connection/m1) admitted despite spent bare limit")
		}
		if err := p.AdmitModel(context.Background(), hopRC, "my-connection/m1"); err == nil {
			t.Fatal("AdmitModel(my-connection/m1) admitted despite spent bare limit")
		}
	})

	t.Run("CheckHop refuses bare fallback when custom-prefixed limit spent", func(t *testing.T) {
		cfg := &tenant.BudgetsConfig{
			Enabled:       true,
			DefaultPeriod: "monthly",
			Keys: map[string]*tenant.BudgetLevelConfig{
				"k1": {Limit: 100, Action: tenant.BudgetActionBlock, PerModel: map[string]float64{"my-connection/m1": 5}},
			},
		}
		p := New(nil, testPricing(), false, testTenantStoreWithProviders(orgID, cfg, "my-connection"))
		spendRC := makeRC("m1", "my-connection", map[string]string{tenant.MetadataKeyOrgID: orgID, "auth_key_name": "k1", "cost": "6"})
		spendRC.Response = &models.ChatCompletionResponse{}
		p.ProcessResponse(context.Background(), spendRC)

		hopRC := makeRC("primary", "openai", map[string]string{tenant.MetadataKeyOrgID: orgID, "auth_key_name": "k1"})
		if err := p.CheckHop(context.Background(), hopRC, "my-connection", "m1"); err == nil {
			t.Fatal("CheckHop(m1) admitted despite spent custom-prefixed limit")
		}
	})

	t.Run("concurrent in-flight holds share one bucket across plain and custom-prefixed calls", func(t *testing.T) {
		cfg := &tenant.BudgetsConfig{
			Enabled:       true,
			DefaultPeriod: "monthly",
			Keys: map[string]*tenant.BudgetLevelConfig{
				"k1": {Limit: 100, Action: tenant.BudgetActionBlock, PerModel: map[string]float64{"m1": 5}},
			},
		}
		p := New(nil, testPricing(), false, testTenantStoreWithProviders(orgID, cfg, "my-connection"))
		p.SetAdmissionEstimator(func(_ context.Context, _ *models.RequestContext, _ Attempt) CallEstimate {
			return CallEstimate{State: Estimated, USD: 3}
		})

		first := makeRC("my-connection/m1", "my-connection", map[string]string{tenant.MetadataKeyOrgID: orgID, "auth_key_name": "k1"})
		if res := p.ProcessRequest(context.Background(), first); res.Error != nil {
			t.Fatalf("first concurrent call refused: %v", res.Error)
		}
		defer first.RunFinalizers()

		second := makeRC("m1", "my-connection", map[string]string{tenant.MetadataKeyOrgID: orgID, "auth_key_name": "k1"})
		if res := p.ProcessRequest(context.Background(), second); res.Error == nil {
			t.Fatal("second concurrent call ($3 + $3 > $5) admitted across custom-prefixed and plain model names")
		}
	})

	t.Run("HoldAttempt on custom-prefixed fallback enforces limit and preserves refusal wording", func(t *testing.T) {
		cfg := &tenant.BudgetsConfig{
			Enabled:           true,
			DefaultPeriod:     "monthly",
			AdmissionEstimate: true,
			Keys: map[string]*tenant.BudgetLevelConfig{
				"k1": {Limit: 100, Action: tenant.BudgetActionBlock, PerModel: map[string]float64{"m1": 5}},
			},
		}
		p := New(nil, testPricing(), false, testTenantStoreWithProviders(orgID, cfg, "my-connection"))
		p.SetAdmissionEstimator(func(_ context.Context, _ *models.RequestContext, a Attempt) CallEstimate {
			if a.Model == "my-connection/m1" && (a.Kind == models.AttemptModelFallback || a.Kind == models.AttemptFailover) {
				return CallEstimate{State: Estimated, USD: 6, Model: a.Model}
			}
			return CallEstimate{State: Estimated, USD: 1, Model: a.Model}
		})

		// Aliased call moving to custom-prefixed target names requested alias "as routed".
		aliased := makeRC("alias-model", "openai", map[string]string{tenant.MetadataKeyOrgID: orgID, "auth_key_name": "k1"})
		if res := p.ProcessRequest(context.Background(), aliased); res.Error != nil {
			t.Fatalf("aliased primary refused: %v", res.Error)
		}
		defer aliased.RunFinalizers()
		aliased.FallbackModel = "my-connection/m1"
		err := p.HoldAttempt(context.Background(), aliased, models.AttemptModelFallback, "my-connection", "my-connection/m1")
		if err == nil {
			t.Fatal("HoldAttempt to custom-prefixed fallback exceeding limit was admitted")
		}
		if !strings.Contains(err.Message, "model 'alias-model' as routed") || strings.Contains(err.Message, "my-connection/m1") {
			t.Fatalf("aliased refusal = %q, want requested model 'alias-model' as routed without target leak", err.Message)
		}

		// Direct custom-prefixed call moving to another attempt of the same model does not say "as routed".
		direct := makeRC("my-connection/m1", "my-connection", map[string]string{tenant.MetadataKeyOrgID: orgID, "auth_key_name": "k1"})
		if res := p.ProcessRequest(context.Background(), direct); res.Error != nil {
			t.Fatalf("direct primary refused: %v", res.Error)
		}
		defer direct.RunFinalizers()
		err = p.HoldAttempt(context.Background(), direct, models.AttemptFailover, "my-connection-backup", "my-connection/m1")
		if err == nil {
			t.Fatal("HoldAttempt on direct custom-prefixed model exceeding limit was admitted")
		}
		if strings.Contains(err.Message, "as routed") {
			t.Fatalf("direct refusal = %q, must not say 'as routed'", err.Message)
		}
	})
}

func TestOrgPerModelLimitLateBookingWithCustomConnection(t *testing.T) {
	const orgID = "org-late"
	cfg := &tenant.BudgetsConfig{
		Enabled:       true,
		DefaultPeriod: "monthly",
		Keys: map[string]*tenant.BudgetLevelConfig{
			"k1": {Limit: 100, Action: tenant.BudgetActionBlock, PerModel: map[string]float64{"m1": 5}},
		},
	}
	p := New(nil, testPricing(), false, testTenantStoreWithProviders(orgID, cfg, "my-connection"))

	rc := makeRC("my-connection/m1", "my-connection", map[string]string{tenant.MetadataKeyOrgID: orgID, "auth_key_name": "k1"})
	if res := p.ProcessRequest(context.Background(), rc); res.Error != nil {
		t.Fatalf("first call refused: %v", res.Error)
	}
	raw, err := p.Booking(rc)
	if err != nil {
		t.Fatalf("Booking failed: %v", err)
	}
	rc.RunFinalizers()
	if err := p.Book(context.Background(), "late-1", false, raw, 6_000_000); err != nil {
		t.Fatalf("Book failed: %v", err)
	}

	for _, callModel := range []string{"m1", "my-connection/m1"} {
		next := makeRC(callModel, "my-connection", map[string]string{tenant.MetadataKeyOrgID: orgID, "auth_key_name": "k1"})
		if res := p.ProcessRequest(context.Background(), next); res.Error == nil {
			t.Fatalf("call to %q admitted after late booking spent $6 of $5 limit", callModel)
		}
	}
}

type aliasRecordingHoldBackend struct {
	*modelSpendRedisStub
	mu          sync.Mutex
	lastAliases []string
	modelHolds  map[string]map[string]float64
	holdModels  map[string]string
}

func newAliasRecordingHoldBackend() *aliasRecordingHoldBackend {
	return &aliasRecordingHoldBackend{
		modelSpendRedisStub: newModelSpendRedisStub(),
		modelHolds:          make(map[string]map[string]float64),
		holdModels:          make(map[string]string),
	}
}

func (b *aliasRecordingHoldBackend) ReserveHold(org, level, key, period, model, holdID string, amount, limit, modelLimit float64, _ time.Duration, admitLone bool, modelAliases ...string) (float64, bool, bool) {
	b.mu.Lock()
	defer b.mu.Unlock()
	b.lastAliases = append([]string(nil), modelAliases...)
	bucket := b.bucket(org, level, key, period)

	b.modelSpendRedisStub.mu.Lock()
	spentMap := b.modelSpendRedisStub.models[bucket]
	modelSpent := spentMap[model]
	for _, alias := range modelAliases {
		if alias != "" && alias != model {
			modelSpent += spentMap[alias]
		}
	}
	b.modelSpendRedisStub.mu.Unlock()

	var modelHeld float64
	for hid, amt := range b.modelHolds[bucket] {
		if hid == holdID {
			continue
		}
		hm := b.holdModels[bucket+"|"+hid]
		if hm == model || slices.Contains(modelAliases, hm) {
			modelHeld += amt
		}
	}
	if model != "" && modelLimit > 0 {
		refused := modelSpent+modelHeld+amount > modelLimit+1e-9
		if admitLone {
			refused = modelSpent >= modelLimit-1e-9 || (modelHeld > 0 && modelSpent+modelHeld+amount > modelLimit+1e-9)
		}
		if refused {
			return -1, false, true
		}
	}
	if b.modelHolds[bucket] == nil {
		b.modelHolds[bucket] = make(map[string]float64)
	}
	b.modelHolds[bucket][holdID] = amount
	b.holdModels[bucket+"|"+holdID] = model
	return modelSpent + modelHeld + amount, true, true
}

func (b *aliasRecordingHoldBackend) ReleaseHold(org, level, key, period, _, holdID string) bool {
	b.mu.Lock()
	defer b.mu.Unlock()
	bucket := b.bucket(org, level, key, period)
	delete(b.modelHolds[bucket], holdID)
	delete(b.holdModels, bucket+"|"+holdID)
	return true
}

func TestOrgPerModelLimitReserveHoldAliases(t *testing.T) {
	const orgID = "org-hold-aliases"
	cases := []struct {
		name      string
		providers []string
		limitKey  string
		callModel string
		want      []string
	}{
		{"known providers only sends zero aliases", []string{"openai", "openrouter"}, "m1", "openai/m1", nil},
		{"single custom provider passes bounded alias", []string{"openai", "my-connection"}, "m1", "m1", []string{"my-connection/m1"}},
		{"mixed-case custom provider passes configured and lowercase aliases", []string{"My-Connection"}, "m1", "m1", []string{"My-Connection/m1", "my-connection/m1"}},
		{"bedrock ARN sends zero aliases", []string{"my-bedrock"}, "my-bedrock/arn:aws:bedrock:us-east-1:123:inference-profile/x", "my-bedrock/arn:aws:bedrock:us-east-1:123:inference-profile/x", nil},
	}

	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			backend := newAliasRecordingHoldBackend()
			cfg := &tenant.BudgetsConfig{
				Enabled:       true,
				DefaultPeriod: "monthly",
				Keys: map[string]*tenant.BudgetLevelConfig{
					"k1": {Limit: 100, Action: tenant.BudgetActionBlock, PerModel: map[string]float64{tc.limitKey: 5}},
				},
			}
			p := New(nil, testPricing(), false, testTenantStoreWithProviders(orgID, cfg, tc.providers...))
			p.SetRedisBudget(backend)
			p.SetAdmissionEstimator(func(_ context.Context, _ *models.RequestContext, _ Attempt) CallEstimate {
				return CallEstimate{State: Estimated, USD: 0.6}
			})
			rc := makeRC(tc.callModel, tc.providers[0], map[string]string{tenant.MetadataKeyOrgID: orgID, "auth_key_name": "k1"})
			if res := p.ProcessRequest(context.Background(), rc); res.Error != nil {
				t.Fatalf("ProcessRequest refused: %v", res.Error)
			}
			rc.RunFinalizers()
			if !slices.Equal(backend.lastAliases, tc.want) {
				t.Fatalf("ReserveHold aliases = %v, want %v", backend.lastAliases, tc.want)
			}
		})
	}
}

func TestOrgPerModelLimitMultiReplicaLegacySpendRealRedis(t *testing.T) {
	addr := os.Getenv("TEST_REDIS_ADDR")
	if addr == "" {
		t.Skip("TEST_REDIS_ADDR not set")
	}
	client, err := redisstate.NewClient(redisstate.Config{Address: addr})
	if err != nil {
		t.Fatalf("redis client: %v", err)
	}
	defer client.Close()

	newReplica := func(orgID string, bs *redisstate.BudgetStore, strict bool, providers ...string) *Plugin {
		cfg := &tenant.BudgetsConfig{
			Enabled:           true,
			DefaultPeriod:     "monthly",
			AdmissionEstimate: strict,
			Keys: map[string]*tenant.BudgetLevelConfig{
				"k1": {Limit: 100, Action: tenant.BudgetActionBlock, PerModel: map[string]float64{"m1": 5.0}},
			},
		}
		p := New(nil, testPricing(), false, testTenantStoreWithProviders(orgID, cfg, providers...))
		p.SetRedisBudget(bs)
		p.SetAdmissionEstimator(func(_ context.Context, _ *models.RequestContext, _ Attempt) CallEstimate {
			return CallEstimate{State: Estimated, USD: 0.6}
		})
		return p
	}

	runTwoReplicas := func(t *testing.T, r1, r2 *Plugin, orgID, m1, m2 string) int32 {
		t.Helper()
		start := make(chan struct{})
		release := make(chan struct{})
		var checked, finished sync.WaitGroup
		var admitted atomic.Int32
		reqs := []struct {
			p     *Plugin
			model string
		}{{r1, m1}, {r2, m2}}
		for _, item := range reqs {
			checked.Add(1)
			finished.Add(1)
			go func(p *Plugin, model string) {
				defer finished.Done()
				rc := makeRC(model, "my-connection", map[string]string{tenant.MetadataKeyOrgID: orgID, "auth_key_name": "k1"})
				<-start
				res := p.ProcessRequest(context.Background(), rc)
				if res.Error == nil {
					admitted.Add(1)
				}
				checked.Done()
				<-release
				if res.Error == nil {
					rc.RunFinalizers()
				}
			}(item.p, item.model)
		}
		close(start)
		checked.Wait()
		got := admitted.Load()
		close(release)
		finished.Wait()
		return got
	}

	cases := []struct {
		name      string
		providers []string
		seed      map[string]float64
		m1, m2    string
		strict    bool
	}{
		{"canonical calls against legacy spend (default)", []string{"my-connection"}, map[string]float64{"my-connection/m1": 4.0}, "m1", "m1", false},
		{"canonical calls against legacy spend (strict)", []string{"my-connection"}, map[string]float64{"my-connection/m1": 4.0}, "m1", "m1", true},
		{"mixed canonical and custom calls against split spend", []string{"my-connection"}, map[string]float64{"my-connection/m1": 2.5, "m1": 1.5}, "m1", "my-connection/m1", false},
		{"mixed-case custom provider against lowercase legacy spend", []string{"My-Connection"}, map[string]float64{"my-connection/m1": 4.0}, "m1", "m1", false},
	}

	for i, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			prefix := fmt.Sprintf("test:custom_mr:%d:%d:", i, time.Now().UnixNano())
			bs1 := redisstate.NewBudgetStore(client, prefix)
			bs2 := redisstate.NewBudgetStore(client, prefix)
			const orgID = "org-mr-redis"
			for model, cost := range tc.seed {
				if _, ok := bs1.RecordSpend(orgID, "key", "k1", "monthly", model, cost); !ok {
					t.Fatalf("seed %s failed", model)
				}
			}
			r1 := newReplica(orgID, bs1, tc.strict, tc.providers...)
			r2 := newReplica(orgID, bs2, tc.strict, tc.providers...)
			if got := runTwoReplicas(t, r1, r2, orgID, tc.m1, tc.m2); got != 1 {
				t.Fatalf("admitted %d concurrent $0.60 calls with $4.00 seeded spend under $5.00 limit, want 1", got)
			}
		})
	}

	t.Run("HoldAttempt fallback across two replicas enforces legacy spend", func(t *testing.T) {
		prefix := fmt.Sprintf("test:custom_mr_hop:%d:", time.Now().UnixNano())
		bs1 := redisstate.NewBudgetStore(client, prefix)
		bs2 := redisstate.NewBudgetStore(client, prefix)
		const orgID = "org-mr-hop"
		if _, ok := bs1.RecordSpend(orgID, "key", "k1", "monthly", "my-connection/m1", 4.0); !ok {
			t.Fatal("seed legacy spend failed")
		}
		r1 := newReplica(orgID, bs1, false, "my-connection")
		r2 := newReplica(orgID, bs2, false, "my-connection")

		rc1 := makeRC("primary", "openai", map[string]string{tenant.MetadataKeyOrgID: orgID, "auth_key_name": "k1"})
		rc2 := makeRC("primary", "openai", map[string]string{tenant.MetadataKeyOrgID: orgID, "auth_key_name": "k1"})
		if res := r1.ProcessRequest(context.Background(), rc1); res.Error != nil {
			t.Fatalf("primary r1 refused: %v", res.Error)
		}
		defer rc1.RunFinalizers()
		if res := r2.ProcessRequest(context.Background(), rc2); res.Error != nil {
			t.Fatalf("primary r2 refused: %v", res.Error)
		}
		defer rc2.RunFinalizers()

		rc1.FallbackModel = "my-connection/m1"
		rc2.FallbackModel = "m1"
		start := make(chan struct{})
		var admitted atomic.Int32
		var wg sync.WaitGroup
		for _, pair := range []struct {
			p     *Plugin
			rc    *models.RequestContext
			model string
		}{{r1, rc1, "my-connection/m1"}, {r2, rc2, "m1"}} {
			wg.Add(1)
			go func(p *Plugin, rc *models.RequestContext, model string) {
				defer wg.Done()
				<-start
				if err := p.HoldAttempt(context.Background(), rc, models.AttemptModelFallback, "my-connection", model); err == nil {
					admitted.Add(1)
				}
			}(pair.p, pair.rc, pair.model)
		}
		close(start)
		wg.Wait()
		if got := admitted.Load(); got != 1 {
			t.Fatalf("admitted %d concurrent fallback HoldAttempt calls against $4.00 legacy spend under $5.00 limit, want 1", got)
		}
	})
}
