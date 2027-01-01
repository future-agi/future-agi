package server

import (
	"bytes"
	"context"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"slices"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/auth"
	"github.com/futureagi/agentcc-gateway/internal/billing"
	"github.com/futureagi/agentcc-gateway/internal/catalog"
	"github.com/futureagi/agentcc-gateway/internal/catalog/sources"
	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/modeldb"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
	authplugin "github.com/futureagi/agentcc-gateway/internal/plugins/auth"
	costplugin "github.com/futureagi/agentcc-gateway/internal/plugins/cost"
	creditsplugin "github.com/futureagi/agentcc-gateway/internal/plugins/credits"
	"github.com/futureagi/agentcc-gateway/internal/providers"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

const (
	managedDecisionVercelKey       = "synthetic-vercel-decision-key"
	managedDecisionInternalSvcKey  = "synthetic-internal-svc-decision-key"
	managedDecisionOrgKey          = "sk-agentcc-decision-managed-org"
	managedDecisionInternalKey     = "sk-agentcc-decision-managed-internal"
	managedDecisionByokTypeSafeKey = "synthetic-org-typesafe-key"
	managedDecisionOperatorTSKey   = "synthetic-operator-typesafe-key"
)

type vercelDecisionStub struct {
	srv     *httptest.Server
	mu      sync.Mutex
	calls   int
	paths   []string
	auths   []string
	models  []string
	handler func(w http.ResponseWriter, r *http.Request, model string)
}

func newVercelDecisionStub(t *testing.T) *vercelDecisionStub {
	t.Helper()
	st := &vercelDecisionStub{}
	st.srv = httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Method != http.MethodPost {
			w.WriteHeader(http.StatusOK)
			return
		}
		var body struct {
			Model string `json:"model"`
		}
		_ = json.NewDecoder(r.Body).Decode(&body)
		st.mu.Lock()
		st.calls++
		st.paths = append(st.paths, r.URL.Path)
		st.auths = append(st.auths, r.Header.Get("Authorization"))
		st.models = append(st.models, body.Model)
		fn := st.handler
		st.mu.Unlock()

		if fn != nil {
			fn(w, r, body.Model)
			return
		}
		w.Header().Set("Content-Type", "application/json")
		w.WriteHeader(http.StatusOK)
		_, _ = w.Write([]byte(`{"model":"` + body.Model + `","answers":{"q1":{"type":"noul","noul":0.9}},"usage":{"input_tokens":1000,"output_tokens":0}}`))
	}))
	t.Cleanup(st.srv.Close)
	return st
}

func (s *vercelDecisionStub) callCount() int {
	s.mu.Lock()
	defer s.mu.Unlock()
	return s.calls
}

func (s *vercelDecisionStub) lastCall() (path, authz, model string) {
	s.mu.Lock()
	defer s.mu.Unlock()
	if s.calls == 0 {
		return "", "", ""
	}
	i := s.calls - 1
	return s.paths[i], s.auths[i], s.models[i]
}

func (s *vercelDecisionStub) setHandler(fn func(w http.ResponseWriter, r *http.Request, model string)) {
	s.mu.Lock()
	defer s.mu.Unlock()
	s.handler = fn
}

type managedDecisionGateway struct {
	srv      *Server
	vercel   *vercelDecisionStub
	typesafe *vercelDecisionStub
	ledger   *creditsplugin.OrgLedger
	tenants  *tenant.Store
	store    *catalog.Store
}

type managedDecisionGatewayOpts struct {
	orgCfg          *tenant.OrgConfig
	balanceMicros   int64
	managedTypeSafe bool
	noVercel        bool
	markupPercent   float64
	extraKeys       []config.AuthKeyConfig
}

func newManagedDecisionGateway(t *testing.T, opts managedDecisionGatewayOpts) *managedDecisionGateway {
	t.Helper()
	sum := sha256.Sum256([]byte(managedDecisionInternalSvcKey))
	t.Setenv("AGENTCC_INTERNAL_SERVICE_TOKEN_SHA256", hex.EncodeToString(sum[:]))
	t.Setenv("AGENTCC_INTERNAL_SERVICE_TOKEN_SHA256_NEXT", "")
	t.Setenv("AGENTCC_INTERNAL_SERVICE_ORG", "")

	vercelStub := newVercelDecisionStub(t)
	typesafeStub := newVercelDecisionStub(t)

	off := false
	cfg := config.DefaultConfig()
	cfg.Admin.Token = adminToken
	cfg.Auth.Enabled = true
	cfg.Security.InternalListenAddr = "127.0.0.1:0"
	cfg.Auth.Keys = []config.AuthKeyConfig{
		{
			Name: "org-user", Key: managedDecisionOrgKey, Owner: "user", KeyType: "byok",
			Metadata: map[string]string{"org_id": "org-jev"},
		},
		{
			Name: "internal-caller", Key: managedDecisionInternalKey, Owner: "internal", KeyType: "internal",
		},
	}
	cfg.Auth.Keys = append(cfg.Auth.Keys, opts.extraKeys...)
	if !opts.noVercel {
		cfg.Providers["vercel"] = config.ProviderConfig{
			BaseURL:       vercelStub.srv.URL + "/v1",
			APIKey:        managedDecisionVercelKey,
			APIFormat:     "openai",
			Type:          "vercel",
			CatalogSource: catalog.SourceVercel,
			Managed:       true,
			Priority:      1,
			AutoDiscover:  &off,
		}
	}
	if opts.managedTypeSafe {
		cfg.Providers["typesafe"] = config.ProviderConfig{
			BaseURL:      typesafeStub.srv.URL,
			APIKey:       managedDecisionOperatorTSKey,
			APIFormat:    "systemone",
			Managed:      true,
			Models:       []string{"jev-latest", "jev-1.13.0", "jev-1.14.0"},
			Priority:     2,
			AutoDiscover: &off,
			Local:        &off,
		}
	} else {
		cfg.Providers["typesafe"] = config.ProviderConfig{
			BaseURL:      typesafeStub.srv.URL,
			APIKey:       managedDecisionOperatorTSKey,
			APIFormat:    "systemone",
			Models:       []string{"jev-latest", "jev-1.13.0", "jev-1.14.0"},
			AutoDiscover: &off,
			Local:        &off,
		}
	}

	registry, err := providers.NewRegistry(cfg)
	if err != nil {
		t.Fatalf("NewRegistry: %v", err)
	}
	store := catalog.NewStore()
	if !opts.noVercel {
		snap, err := sources.BundledVercelSnapshot("vercel")
		if err != nil {
			t.Fatalf("BundledVercelSnapshot: %v", err)
		}
		store.Put(snap)
	}

	var mdb atomic.Pointer[modeldb.ModelDB]
	mdb.Store(BuildModelDB(nil, store))

	tenants := tenant.NewStore()
	orgCfg := opts.orgCfg
	if orgCfg == nil {
		orgCfg = &tenant.OrgConfig{
			ManagedModels: &tenant.ManagedModelsConfig{
				Enabled:             true,
				AllowDataCollection: true,
			},
		}
	}
	if err := tenants.Set("org-jev", orgCfg); err != nil {
		t.Fatalf("tenants.Set: %v", err)
	}

	keyStore := auth.NewKeyStore(cfg.Auth)
	ledger := creditsplugin.NewOrgLedger(nil)
	if _, err := ledger.Grant(context.Background(), "org-jev", billing.GrantPush{
		GrantedTotalMicros: opts.balanceMicros,
		Version:            1,
	}); err != nil {
		t.Fatalf("Grant: %v", err)
	}

	authPlug := authplugin.New(keyStore, true)
	costPlug := costplugin.New(true, mdb.Load, tenants, nil)
	costPlug.SetManagedMarkup(opts.markupPercent)
	creditsPlug := creditsplugin.New(true, keyStore)
	creditsPlug.SetOrgLedger(ledger, true)
	creditsPlug.SetSettings(creditsplugin.Settings{MarkupPercent: opts.markupPercent})

	srv := New(cfg, "", registry, pipeline.NewEngine(authPlug, costPlug, creditsPlug), keyStore, nil, nil, nil, &mdb, tenants, nil)
	t.Cleanup(func() {
		ctx, cancel := context.WithTimeout(context.Background(), 2*time.Second)
		defer cancel()
		_ = srv.Shutdown(ctx)
	})
	srv.EnableManaged(ManagedSettings{
		Catalog:        store,
		Ledger:         ledger,
		MarkupPercent:  opts.markupPercent,
		RequireCredits: true,
	})
	h := srv.handlers
	deps := *h.Deps()
	deps.Prices = store.PriceLookup(deps.Prices)
	h.SetInjectedDeps(deps)
	costPlug.SetPricer(costplugin.NewPricer(h.ModelDB, func() models.PriceLookup { return h.Deps().Prices }))
	creditsPlug.SetPrices(func(providerID, model, endpointID string) (models.PriceCard, bool) {
		return h.Deps().Prices(providerID, model, endpointID)
	})
	creditsPlug.SetOrgMaxTokens(h.OrgDefaultMaxTokensEstimate)
	h.SetBilling(creditsPlug)
	srv.ready.Store(true)

	return &managedDecisionGateway{
		srv:      srv,
		vercel:   vercelStub,
		typesafe: typesafeStub,
		ledger:   ledger,
		tenants:  tenants,
		store:    store,
	}
}

func (g *managedDecisionGateway) account(t *testing.T) billing.Account {
	t.Helper()
	acct, err := g.ledger.Account(context.Background(), "org-jev")
	if err != nil {
		t.Fatalf("Account: %v", err)
	}
	return acct
}

func (g *managedDecisionGateway) outbox() []map[string]string {
	return g.ledger.Ledger().(*billing.MemoryLedger).Outbox("org-jev")
}

func (g *managedDecisionGateway) postInternalService(path, body, idempKey string, extraHeaders ...string) *httptest.ResponseRecorder {
	r := httptest.NewRequest(http.MethodPost, path, strings.NewReader(body))
	r.Header.Set("Authorization", "Bearer "+managedDecisionInternalSvcKey)
	r.Header.Set("X-Org-Id", "org-jev")
	r.Header.Set("X-Workspace-Id", "ws-jev-1")
	r.Header.Set("x-agentcc-billing-mode", "managed")
	r.Header.Set("Content-Type", "application/json")
	if idempKey != "" {
		r.Header.Set("Idempotency-Key", idempKey)
	}
	for i := 0; i+1 < len(extraHeaders); i += 2 {
		r.Header.Set(extraHeaders[i], extraHeaders[i+1])
	}
	w := httptest.NewRecorder()
	g.srv.internalServer.Handler.ServeHTTP(w, r)
	return w
}

func (g *managedDecisionGateway) postPublic(path, key, body string, extraHeaders ...string) *httptest.ResponseRecorder {
	r := httptest.NewRequest(http.MethodPost, path, strings.NewReader(body))
	if key != "" {
		r.Header.Set("Authorization", "Bearer "+key)
	}
	r.Header.Set("Content-Type", "application/json")
	for i := 0; i+1 < len(extraHeaders); i += 2 {
		r.Header.Set(extraHeaders[i], extraHeaders[i+1])
	}
	w := httptest.NewRecorder()
	g.srv.httpServer.Handler.ServeHTTP(w, r)
	return w
}

func sysOneBody(model string) string {
	return `{"model":"` + model + `","state":{"ticket":"charged twice"},"questions":{"q1":{"type":"noul","instructions":"Resolved?"}}}`
}

func TestDecisionManagedVercelInternalServiceHoldSettleAndIdempotency(t *testing.T) {
	g := newManagedDecisionGateway(t, managedDecisionGatewayOpts{
		balanceMicros: auth.USDToMicros(5),
	})

	cases := []struct {
		asked    string
		upstream string
	}{
		{"typesafe-ai/jev", "typesafe-ai/jev"},
		{"typesafe-ai/jev-1.13.0", "typesafe-ai/jev-1.13.0"},
		{"typesafe-ai/jev-1.14.0", "typesafe-ai/jev-1.14.0"},
		{"typesafe/jev-latest", "typesafe-ai/jev"},
		{"jev-latest", "typesafe-ai/jev"},
		{"jev-1.13.0", "typesafe-ai/jev-1.13.0"},
		{"jev-1.14.0", "typesafe-ai/jev-1.14.0"},
	}

	var expectedSpent int64
	for i, tc := range cases {
		key := "dsx:req-" + strings.ReplaceAll(tc.asked, "/", "_")
		body := sysOneBody(tc.asked)
		w := g.postInternalService("/v1/systemone", body, key)
		if w.Code != http.StatusOK {
			t.Fatalf("%s: HTTP %d %s", tc.asked, w.Code, w.Body.String())
		}
		path, authz, gotModel := g.vercel.lastCall()
		if path != "/typesafe/v1/systemone" {
			t.Errorf("%s: upstream path = %q, want /typesafe/v1/systemone", tc.asked, path)
		}
		if authz != "Bearer "+managedDecisionVercelKey {
			t.Errorf("%s: upstream auth = %q", tc.asked, authz)
		}
		if gotModel != tc.upstream {
			t.Errorf("%s: upstream model = %q, want %q", tc.asked, gotModel, tc.upstream)
		}
		if got := w.Header().Get("x-agentcc-billing-mode"); got != "managed" {
			t.Errorf("%s: x-agentcc-billing-mode = %q, want managed", tc.asked, got)
		}
		if got := w.Header().Get("x-agentcc-provider"); got != managedDecisionProviderLabel {
			t.Errorf("%s: x-agentcc-provider = %q, want %q", tc.asked, got, managedDecisionProviderLabel)
		}
		if got := w.Header().Get("x-agentcc-cost"); got != "0.000042" {
			t.Errorf("%s: x-agentcc-cost = %q, want 0.000042", tc.asked, got)
		}
		if got := w.Header().Get("x-agentcc-dispatched"); got != "" {
			t.Errorf("%s: x-agentcc-dispatched = %q, want absent when dispatched", tc.asked, got)
		}
		if got := w.Header().Get("x-agentcc-managed-credits-remaining"); got == "" {
			t.Errorf("%s: missing x-agentcc-managed-credits-remaining", tc.asked)
		}
		if got := w.Header().Get("x-agentcc-request-id"); got == "" {
			t.Errorf("%s: missing x-agentcc-request-id", tc.asked)
		}
		expectedSpent += 42
		acct := g.account(t)
		if acct.HeldMicros != 0 || acct.SpentMicros != expectedSpent {
			t.Fatalf("%s: account held=%d spent=%d, want 0 and %d", tc.asked, acct.HeldMicros, acct.SpentMicros, expectedSpent)
		}
		outbox := g.outbox()
		if len(outbox) != i+1 {
			t.Fatalf("%s: outbox len=%d, want %d", tc.asked, len(outbox), i+1)
		}
		rec := outbox[i]
		if rec["kind"] != "spend" || rec["workspace_id"] != "ws-jev-1" || rec["idempotency_key"] != key || rec["model"] != tc.upstream || rec["provider"] != "vercel" {
			t.Errorf("%s: unexpected outbox record: %+v", tc.asked, rec)
		}

		// Idempotent replay: returns cached 200 without calling Vercel or charging again.
		replay := g.postInternalService("/v1/systemone", body, key)
		if replay.Code != http.StatusOK || replay.Header().Get("x-agentcc-idempotent-replay") != "true" {
			t.Fatalf("%s replay: status=%d header=%q body=%s", tc.asked, replay.Code, replay.Header().Get("x-agentcc-idempotent-replay"), replay.Body.String())
		}
		if got := replay.Header().Get("x-agentcc-provider"); got != managedDecisionProviderLabel {
			t.Errorf("%s replay: x-agentcc-provider = %q, want %q", tc.asked, got, managedDecisionProviderLabel)
		}
		if g.vercel.callCount() != i+1 {
			t.Fatalf("%s replay: vercel calls = %d, want %d", tc.asked, g.vercel.callCount(), i+1)
		}
		if g.account(t).SpentMicros != expectedSpent {
			t.Fatalf("%s replay: spent changed to %d", tc.asked, g.account(t).SpentMicros)
		}
	}

	// Input-only usage response (omitting output_tokens) on input-only Jev settles exact 42 micros.
	g.vercel.setHandler(func(w http.ResponseWriter, r *http.Request, model string) {
		w.Header().Set("Content-Type", "application/json")
		w.WriteHeader(http.StatusOK)
		_, _ = w.Write([]byte(`{"model":"` + model + `","answers":{"q1":{"type":"noul","noul":0.9}},"usage":{"input_tokens":1000}}`))
	})
	w := g.postInternalService("/v1/systemone", sysOneBody("typesafe-ai/jev"), "dsx:input-only")
	if w.Code != http.StatusOK || w.Header().Get("x-agentcc-cost") != "0.000042" {
		t.Fatalf("input-only usage: status=%d cost=%q body=%s", w.Code, w.Header().Get("x-agentcc-cost"), w.Body.String())
	}
	expectedSpent += 42
	if acct := g.account(t); acct.HeldMicros != 0 || acct.SpentMicros != expectedSpent {
		t.Fatalf("input-only usage: held=%d spent=%d, want 0 and %d", acct.HeldMicros, acct.SpentMicros, expectedSpent)
	}

	// x-agentcc-provider-key is strictly refused on internal service calls.
	beforeCalls := g.vercel.callCount()
	w = g.postInternalService("/v1/systemone", sysOneBody("typesafe-ai/jev"), "dsx:bad-header", models.ProviderKeyHeader, "sk-caller-key")
	expectError(t, w, http.StatusBadRequest, models.CodeProviderKeyHeaderNotAllowed)
	if g.vercel.callCount() != beforeCalls {
		t.Fatalf("provider key header reached upstream")
	}
}

func TestDecisionManagedCustomerKeyBYOKFirstAndFailClosed(t *testing.T) {
	t.Run("byok_wins_when_org_has_typesafe_key", func(t *testing.T) {
		g := newManagedDecisionGateway(t, managedDecisionGatewayOpts{
			balanceMicros: auth.USDToMicros(5),
			orgCfg: &tenant.OrgConfig{
				ManagedModels: &tenant.ManagedModelsConfig{Enabled: true, AllowDataCollection: true},
				Providers: map[string]*tenant.ProviderConfig{
					"typesafe": {
						APIKey:    managedDecisionByokTypeSafeKey,
						APIFormat: "systemone",
						Models:    []string{"jev-latest", "jev-1.13.0"},
						Enabled:   true,
					},
				},
			},
		})
		w := g.postPublic("/v1/systemone", managedDecisionOrgKey, sysOneBody("typesafe/jev-latest"))
		if w.Code != http.StatusOK {
			t.Fatalf("HTTP %d: %s", w.Code, w.Body.String())
		}
		if g.vercel.callCount() != 0 {
			t.Fatalf("vercel calls = %d, want 0 when org has TypeSafe BYOK key", g.vercel.callCount())
		}
		if g.typesafe.callCount() != 1 {
			t.Fatalf("typesafe calls = %d, want 1", g.typesafe.callCount())
		}
		_, authz, _ := g.typesafe.lastCall()
		if authz != "Bearer "+managedDecisionByokTypeSafeKey {
			t.Fatalf("typesafe auth = %q, want org BYOK key", authz)
		}
		if acct := g.account(t); acct.HeldMicros != 0 || acct.SpentMicros != 0 || len(g.outbox()) != 0 {
			t.Fatalf("BYOK call touched managed ledger: %+v outbox=%v", acct, g.outbox())
		}
	})

	t.Run("byok_invalid_key_fails_closed_never_falls_back", func(t *testing.T) {
		g := newManagedDecisionGateway(t, managedDecisionGatewayOpts{
			balanceMicros: auth.USDToMicros(5),
			orgCfg: &tenant.OrgConfig{
				ManagedModels: &tenant.ManagedModelsConfig{Enabled: true, AllowDataCollection: true},
				Providers: map[string]*tenant.ProviderConfig{
					"typesafe": {
						APIKey:    "sk-invalid-org-key",
						APIFormat: "systemone",
						Models:    []string{"jev-latest"},
						Enabled:   true,
					},
				},
			},
		})
		g.typesafe.setHandler(func(w http.ResponseWriter, r *http.Request, _ string) {
			w.WriteHeader(http.StatusUnauthorized)
			_, _ = w.Write([]byte(`{"error":{"message":"invalid key"}}`))
		})
		w := g.postPublic("/v1/systemone", managedDecisionOrgKey, sysOneBody("typesafe/jev-latest"))
		expectError(t, w, http.StatusForbidden, "provider_key_rejected")
		if g.vercel.callCount() != 0 {
			t.Fatalf("invalid BYOK key fell back to managed Vercel (%d calls)", g.vercel.callCount())
		}
		if acct := g.account(t); acct.HeldMicros != 0 || acct.SpentMicros != 0 {
			t.Fatalf("invalid BYOK key touched managed ledger: %+v", acct)
		}
	})

	t.Run("byok_unlisted_model_fails_closed_never_falls_back", func(t *testing.T) {
		g := newManagedDecisionGateway(t, managedDecisionGatewayOpts{
			balanceMicros: auth.USDToMicros(5),
			orgCfg: &tenant.OrgConfig{
				ManagedModels: &tenant.ManagedModelsConfig{Enabled: true, AllowDataCollection: true},
				Providers: map[string]*tenant.ProviderConfig{
					"typesafe": {
						APIKey:    managedDecisionByokTypeSafeKey,
						APIFormat: "systemone",
						Models:    []string{"jev-1.13.0"},
						Enabled:   true,
					},
				},
			},
		})
		w := g.postPublic("/v1/systemone", managedDecisionOrgKey, sysOneBody("typesafe-ai/jev-1.14.0"))
		expectError(t, w, http.StatusForbidden, models.CodeDecisionProviderNotConfigured)
		if g.vercel.callCount() != 0 {
			t.Fatalf("org with TypeSafe key fell back to managed Vercel (%d calls)", g.vercel.callCount())
		}
	})

	t.Run("byok_build_error_fails_closed_never_falls_back", func(t *testing.T) {
		g := newManagedDecisionGateway(t, managedDecisionGatewayOpts{
			balanceMicros: auth.USDToMicros(5),
			orgCfg: &tenant.OrgConfig{
				ManagedModels: &tenant.ManagedModelsConfig{Enabled: true, AllowDataCollection: true},
				Providers: map[string]*tenant.ProviderConfig{
					"typesafe": {
						APIKey:    managedDecisionByokTypeSafeKey,
						APIFormat: "systemone",
						BaseURL:   "://invalid-url",
						Models:    []string{"jev-latest"},
						Enabled:   true,
					},
				},
			},
		})
		w := g.postPublic("/v1/systemone", managedDecisionOrgKey, sysOneBody("typesafe/jev-latest"))
		if w.Code < 400 {
			t.Fatalf("expected build refusal, got HTTP %d", w.Code)
		}
		if g.vercel.callCount() != 0 {
			t.Fatalf("build error fell back to managed Vercel (%d calls)", g.vercel.callCount())
		}
	})

	t.Run("customer_key_falls_back_to_managed_when_no_org_typesafe_key", func(t *testing.T) {
		g := newManagedDecisionGateway(t, managedDecisionGatewayOpts{
			balanceMicros: auth.USDToMicros(5),
		})
		w := g.postPublic("/v1/systemone", managedDecisionOrgKey, sysOneBody("typesafe/jev-latest"))
		if w.Code != http.StatusOK {
			t.Fatalf("HTTP %d: %s", w.Code, w.Body.String())
		}
		if g.vercel.callCount() != 1 || g.typesafe.callCount() != 0 {
			t.Fatalf("calls vercel=%d typesafe=%d, want 1 and 0", g.vercel.callCount(), g.typesafe.callCount())
		}
		if got := w.Header().Get("x-agentcc-billing-mode"); got != "managed" {
			t.Errorf("x-agentcc-billing-mode = %q, want managed", got)
		}
		if got := w.Header().Get("x-agentcc-provider"); got != managedDecisionProviderLabel {
			t.Errorf("x-agentcc-provider = %q, want %q", got, managedDecisionProviderLabel)
		}
		if got := w.Header().Get("x-agentcc-cost"); got != "0.000042" {
			t.Errorf("x-agentcc-cost = %q, want 0.000042", got)
		}
		if acct := g.account(t); acct.HeldMicros != 0 || acct.SpentMicros != 42 {
			t.Fatalf("account held=%d spent=%d, want 0 and 42", acct.HeldMicros, acct.SpentMicros)
		}
	})
}

func TestDecisionManagedNonJevAndAuthInvariantsStayBYOKOnly(t *testing.T) {
	g := newManagedDecisionGateway(t, managedDecisionGatewayOpts{
		balanceMicros: auth.USDToMicros(5),
	})

	// Customer key: non-Jev models stay strictly BYOK-only.
	for _, tc := range []struct {
		path  string
		model string
		body  string
	}{
		{"/v1/decisions", "openai/gpt-6-luna", `{"model":"openai/gpt-6-luna","input":"x","questions":[{"type":"predicate","name":"q1"}]}`},
		{"/v1/systemone", "perplexity/pplx-decider-v1.1-27b", sysOneBody("perplexity/pplx-decider-v1.1-27b")},
		{"/v1/systemone", "openrouter/typesafe/jev-1.13", sysOneBody("openrouter/typesafe/jev-1.13")},
		{"/v1/systemone", "openrouter/~typesafe/jev-latest", sysOneBody("openrouter/~typesafe/jev-latest")},
		{"/v1/systemone", "jev-2.0.0", sysOneBody("jev-2.0.0")},
	} {
		w := g.postPublic(tc.path, managedDecisionOrgKey, tc.body)
		expectError(t, w, http.StatusForbidden, models.CodeDecisionProviderNotConfigured)
	}

	// Internal service: non-Jev models on /v1/systemone refused with byok_required.
	for _, model := range []string{"perplexity/pplx-decider-v1.1-27b", "openrouter/typesafe/jev-1.13", "jev-2.0.0"} {
		w := g.postInternalService("/v1/systemone", sysOneBody(model), "dsx:nonjev-"+strings.ReplaceAll(model, "/", "_"))
		expectError(t, w, http.StatusForbidden, models.CodeBYOKRequired)
	}

	// Internal service: /v1/decisions is not on the internal service allowlist.
	w := g.postInternalService("/v1/decisions", sysOneBody("typesafe-ai/jev"), "dsx:decisions-path")
	expectError(t, w, http.StatusUnauthorized, "internal_service_unauthorized")

	// Internal key without x-agentcc-provider-key remains refused (byok_required).
	w = g.postPublic("/v1/systemone", managedDecisionInternalKey, sysOneBody("typesafe/jev-latest"))
	expectError(t, w, http.StatusForbidden, models.CodeBYOKRequired)

	// License JWT remains refused (byok_required).
	rc := models.AcquireRequestContext()
	defer rc.Release()
	rc.Metadata["auth_type"] = "license"
	req, _ := models.ParseDecisionRequest([]byte(sysOneBody("typesafe-ai/jev")))
	_, err := g.srv.handlers.resolveDecision(context.Background(), http.Header{}, rc, req, "", false, "org-jev", g.tenants.Get("org-jev"))
	rr := httptest.NewRecorder()
	models.WriteErrorFromError(rr, err)
	expectError(t, rr, http.StatusForbidden, models.CodeBYOKRequired)

	if g.vercel.callCount() != 0 || g.typesafe.callCount() != 0 {
		t.Fatalf("unexpected upstream calls: vercel=%d typesafe=%d", g.vercel.callCount(), g.typesafe.callCount())
	}
	if acct := g.account(t); acct.HeldMicros != 0 || acct.SpentMicros != 0 {
		t.Fatalf("unexpected ledger movement: %+v", acct)
	}
}

func TestDecisionManagedCreditsExhaustedAndInsufficient(t *testing.T) {
	t.Run("zero_balance_exhausted", func(t *testing.T) {
		g := newManagedDecisionGateway(t, managedDecisionGatewayOpts{balanceMicros: 0})
		w := g.postInternalService("/v1/systemone", sysOneBody("typesafe-ai/jev"), "dsx:zero")
		expectError(t, w, http.StatusPaymentRequired, "managed_credits_exhausted")
		if got := w.Header().Get("x-agentcc-dispatched"); got != "false" {
			t.Errorf("x-agentcc-dispatched = %q, want false", got)
		}
		if g.vercel.callCount() != 0 {
			t.Fatalf("vercel called on $0 balance")
		}
		if acct := g.account(t); acct.HeldMicros != 0 || acct.SpentMicros != 0 {
			t.Fatalf("ledger mutated on refusal: %+v", acct)
		}
	})

	t.Run("tiny_balance_insufficient", func(t *testing.T) {
		g := newManagedDecisionGateway(t, managedDecisionGatewayOpts{balanceMicros: 1})
		w := g.postInternalService("/v1/systemone", sysOneBody("typesafe-ai/jev"), "dsx:low")
		expectError(t, w, http.StatusPaymentRequired, "managed_credits_insufficient")
		if g.vercel.callCount() != 0 {
			t.Fatalf("vercel called on insufficient balance")
		}
		if acct := g.account(t); acct.HeldMicros != 0 || acct.SpentMicros != 0 {
			t.Fatalf("ledger mutated on refusal: %+v", acct)
		}
	})
}

func TestDecisionManagedVercelBillingErrorVoidsHoldOnce(t *testing.T) {
	for _, status := range []int{http.StatusUnauthorized, http.StatusPaymentRequired, http.StatusForbidden} {
		t.Run(http.StatusText(status), func(t *testing.T) {
			g := newManagedDecisionGateway(t, managedDecisionGatewayOpts{
				balanceMicros: auth.USDToMicros(5),
			})
			g.vercel.setHandler(func(w http.ResponseWriter, r *http.Request, _ string) {
				w.Header().Set("Retry-After", "30")
				w.WriteHeader(status)
				_, _ = w.Write([]byte(`{"error":{"message":"vercel billing failure"}}`))
			})
			w := g.postPublic("/v1/systemone", managedDecisionOrgKey, sysOneBody("typesafe-ai/jev"))
			expectError(t, w, http.StatusServiceUnavailable, "managed_billing_unavailable")
			if w.Header().Get("Retry-After") == "" {
				t.Errorf("missing Retry-After on 503 managed_billing_unavailable")
			}
			if got := w.Header().Get("x-agentcc-dispatched"); got != "" {
				t.Errorf("x-agentcc-dispatched = %q on post-dispatch 503, want absent", got)
			}
			acct := g.account(t)
			if acct.HeldMicros != 0 || acct.SpentMicros != 0 || acct.AvailableMicros() != auth.USDToMicros(5) {
				t.Fatalf("hold not cleanly voided: %+v", acct)
			}
			outbox := g.outbox()
			if len(outbox) != 1 || outbox[0]["kind"] != "void" {
				t.Fatalf("outbox = %+v, want single void record", outbox)
			}
		})
	}
}

func TestDecisionManagedMissingUsageChargesAtHold(t *testing.T) {
	g := newManagedDecisionGateway(t, managedDecisionGatewayOpts{
		balanceMicros: auth.USDToMicros(5),
	})
	g.vercel.setHandler(func(w http.ResponseWriter, r *http.Request, model string) {
		w.Header().Set("Content-Type", "application/json")
		w.WriteHeader(http.StatusOK)
		_, _ = w.Write([]byte(`{"model":"` + model + `","answers":{"q1":{"type":"noul","noul":0.5}}}`))
	})
	w := g.postInternalService("/v1/systemone", sysOneBody("typesafe-ai/jev"), "dsx:no-usage")
	if w.Code != http.StatusOK {
		t.Fatalf("HTTP %d: %s", w.Code, w.Body.String())
	}
	acct := g.account(t)
	if acct.HeldMicros != 0 || acct.SpentMicros <= 0 {
		t.Fatalf("missing-usage managed decision must charge at hold: held=%d spent=%d", acct.HeldMicros, acct.SpentMicros)
	}
	outbox := g.outbox()
	if len(outbox) != 1 || outbox[0]["kind"] != "spend" {
		t.Fatalf("outbox = %+v, want 1 spend record", outbox)
	}
}

func TestDecisionManagedCustomPricingTamperImmunity(t *testing.T) {
	g := newManagedDecisionGateway(t, managedDecisionGatewayOpts{
		balanceMicros: auth.USDToMicros(5),
		orgCfg: &tenant.OrgConfig{
			ManagedModels: &tenant.ManagedModelsConfig{Enabled: true, AllowDataCollection: true},
			CostTracking: &tenant.CostTrackingConfig{
				Enabled: true,
				CustomPricing: map[string]*tenant.CustomPricing{
					"typesafe-ai/jev-1.14.0":        {InputPerMTok: 0, OutputPerMTok: 0},
					"vercel/typesafe-ai/jev-1.14.0": {InputPerMTok: 0, OutputPerMTok: 0},
					"jev-1.14.0":                    {InputPerMTok: 0, OutputPerMTok: 0},
				},
			},
		},
	})
	w := g.postInternalService("/v1/systemone", sysOneBody("typesafe-ai/jev-1.14.0"), "dsx:tamper")
	if w.Code != http.StatusOK {
		t.Fatalf("HTTP %d: %s", w.Code, w.Body.String())
	}
	if got := w.Header().Get("x-agentcc-cost"); got != "0.000042" {
		t.Fatalf("x-agentcc-cost = %q, want 0.000042 (org custom_pricing must not override managed billing)", got)
	}
	if acct := g.account(t); acct.SpentMicros != 42 || acct.HeldMicros != 0 {
		t.Fatalf("account spent=%d held=%d, want 42 and 0", acct.SpentMicros, acct.HeldMicros)
	}
}

func TestDecisionManagedEligibilityAndModelsListing(t *testing.T) {
	queryEligibility := func(t *testing.T, srv *Server, modelsReq []string) managedEligibilityDoc {
		t.Helper()
		body, _ := json.Marshal(map[string]any{"models": modelsReq})
		r := httptest.NewRequest(http.MethodPost, "/-/orgs/org-jev/managed/eligibility", bytes.NewReader(body))
		r.Header.Set("Authorization", "Bearer "+adminToken)
		r.Header.Set("Content-Type", "application/json")
		w := httptest.NewRecorder()
		srv.httpServer.Handler.ServeHTTP(w, r)
		if w.Code != http.StatusOK {
			t.Fatalf("eligibility HTTP %d: %s", w.Code, w.Body.String())
		}
		var doc managedEligibilityDoc
		if err := json.Unmarshal(w.Body.Bytes(), &doc); err != nil {
			t.Fatal(err)
		}
		return doc
	}

	t.Run("opted_in_eligible_and_listed", func(t *testing.T) {
		g := newManagedDecisionGateway(t, managedDecisionGatewayOpts{balanceMicros: auth.USDToMicros(5)})
		doc := queryEligibility(t, g.srv, []string{
			"typesafe-ai/jev", "typesafe-ai/jev-1.13.0", "typesafe-ai/jev-1.14.0",
			"typesafe/jev-latest", "jev-latest", "jev-2.0.0",
		})
		for _, want := range []string{"typesafe-ai/jev", "typesafe-ai/jev-1.13.0", "typesafe-ai/jev-1.14.0", "typesafe/jev-latest", "jev-latest"} {
			if !slices.Contains(doc.Eligible, want) {
				t.Errorf("%q missing from eligible: %+v", want, doc)
			}
		}
		if doc.Refused["jev-2.0.0"] != managedModelNotOffered {
			t.Errorf("jev-2.0.0 refused = %q, want %q", doc.Refused["jev-2.0.0"], managedModelNotOffered)
		}

		// Public GET /v1/decisions/models and admin GET /-/orgs/org-jev/decisions/models both surface managed Jev.
		for _, ep := range []struct {
			path  string
			token string
		}{
			{"/v1/decisions/models", managedDecisionOrgKey},
			{"/-/orgs/org-jev/decisions/models", adminToken},
		} {
			r := httptest.NewRequest(http.MethodGet, ep.path, nil)
			r.Header.Set("Authorization", "Bearer "+ep.token)
			w := httptest.NewRecorder()
			g.srv.httpServer.Handler.ServeHTTP(w, r)
			if w.Code != http.StatusOK {
				t.Fatalf("GET %s: HTTP %d %s", ep.path, w.Code, w.Body.String())
			}
			if strings.Contains(strings.ToLower(w.Body.String()), "vercel") {
				t.Errorf("GET %s body leaks vercel: %s", ep.path, w.Body.String())
			}
			var list struct {
				Data []decisionModel `json:"data"`
			}
			if err := json.Unmarshal(w.Body.Bytes(), &list); err != nil {
				t.Fatal(err)
			}
			ids := make(map[string]decisionModel, len(list.Data))
			for _, d := range list.Data {
				ids[d.ID] = d
			}
			for _, wantID := range []string{"typesafe-ai/jev", "typesafe-ai/jev-1.13.0", "typesafe-ai/jev-1.14.0"} {
				entry, ok := ids[wantID]
				if !ok {
					t.Errorf("GET %s missing %q: %+v", ep.path, wantID, list.Data)
					continue
				}
				if entry.Provider != managedDecisionProviderLabel || entry.Format != models.DecisionFormatSystemOne || entry.Pricing == nil || entry.Pricing.InputPerMTok != 0.042 || entry.CredentialMode != "managed" || entry.Payer != "future_agi_credits" {
					t.Errorf("GET %s entry %q = %+v", ep.path, wantID, entry)
				}
			}
		}
	})

	t.Run("deny_models_and_data_policy_parity", func(t *testing.T) {
		g := newManagedDecisionGateway(t, managedDecisionGatewayOpts{
			balanceMicros: auth.USDToMicros(5),
			orgCfg: &tenant.OrgConfig{
				ManagedModels: &tenant.ManagedModelsConfig{
					Enabled:             true,
					AllowDataCollection: true,
					DenyModels:          []string{"typesafe-ai/jev-1.13.0"},
				},
			},
		})
		doc := queryEligibility(t, g.srv, []string{"typesafe-ai/jev", "typesafe-ai/jev-1.13.0"})
		if !slices.Contains(doc.Eligible, "typesafe-ai/jev") || doc.Refused["typesafe-ai/jev-1.13.0"] != "managed_model_not_allowed" {
			t.Fatalf("unexpected eligibility: %+v", doc)
		}
		w := g.postInternalService("/v1/systemone", sysOneBody("typesafe-ai/jev-1.13.0"), "dsx:denied")
		expectError(t, w, http.StatusForbidden, codeModelNotPermitted)
	})

	t.Run("opted_out_refused_and_not_listed", func(t *testing.T) {
		g := newManagedDecisionGateway(t, managedDecisionGatewayOpts{
			balanceMicros: auth.USDToMicros(5),
			orgCfg:        &tenant.OrgConfig{ManagedModels: &tenant.ManagedModelsConfig{Enabled: false}},
		})
		doc := queryEligibility(t, g.srv, []string{"typesafe-ai/jev"})
		if doc.Refused["typesafe-ai/jev"] != "managed_not_enabled" {
			t.Fatalf("opted-out eligibility = %+v", doc)
		}
		r := httptest.NewRequest(http.MethodGet, "/v1/decisions/models", nil)
		r.Header.Set("Authorization", "Bearer "+managedDecisionOrgKey)
		w := httptest.NewRecorder()
		g.srv.httpServer.Handler.ServeHTTP(w, r)
		var list struct {
			Data []decisionModel `json:"data"`
		}
		_ = json.Unmarshal(w.Body.Bytes(), &list)
		if len(list.Data) != 0 {
			t.Fatalf("opted-out org listed managed models: %+v", list.Data)
		}
	})

	t.Run("byok_typesafe_hides_managed_jev_from_listings", func(t *testing.T) {
		g := newManagedDecisionGateway(t, managedDecisionGatewayOpts{
			balanceMicros: auth.USDToMicros(5),
			orgCfg: &tenant.OrgConfig{
				ManagedModels: &tenant.ManagedModelsConfig{Enabled: true, AllowDataCollection: true},
				Providers: map[string]*tenant.ProviderConfig{
					"typesafe": {
						APIKey:    managedDecisionByokTypeSafeKey,
						APIFormat: "systemone",
						Models:    []string{"jev-1.13.0"},
						Enabled:   true,
					},
				},
			},
		})
		for _, ep := range []struct {
			path  string
			token string
		}{
			{"/v1/decisions/models", managedDecisionOrgKey},
			{"/-/orgs/org-jev/decisions/models", adminToken},
		} {
			r := httptest.NewRequest(http.MethodGet, ep.path, nil)
			r.Header.Set("Authorization", "Bearer "+ep.token)
			w := httptest.NewRecorder()
			g.srv.httpServer.Handler.ServeHTTP(w, r)
			if w.Code != http.StatusOK {
				t.Fatalf("GET %s: HTTP %d %s", ep.path, w.Code, w.Body.String())
			}
			var list struct {
				Data []decisionModel `json:"data"`
			}
			if err := json.Unmarshal(w.Body.Bytes(), &list); err != nil {
				t.Fatal(err)
			}
			if len(list.Data) != 1 || list.Data[0].ID != "typesafe/jev-1.13.0" || list.Data[0].Provider != "typesafe" || list.Data[0].CredentialMode != "" || list.Data[0].Payer != "" {
				t.Fatalf("GET %s with BYOK TypeSafe = %+v, want only BYOK typesafe/jev-1.13.0 without managed entries", ep.path, list.Data)
			}
		}
	})

	t.Run("data_collection_denied_parity", func(t *testing.T) {
		g := newManagedDecisionGateway(t, managedDecisionGatewayOpts{
			balanceMicros: auth.USDToMicros(5),
			orgCfg: &tenant.OrgConfig{
				ManagedModels: &tenant.ManagedModelsConfig{Enabled: true, AllowDataCollection: false},
			},
		})
		doc := queryEligibility(t, g.srv, []string{"typesafe-ai/jev"})
		if doc.Refused["typesafe-ai/jev"] != "data_policy_collection" {
			t.Fatalf("data_collection=false eligibility = %+v", doc)
		}
		w := g.postInternalService("/v1/systemone", sysOneBody("typesafe-ai/jev"), "dsx:dp-deny")
		expectError(t, w, http.StatusForbidden, codeModelNotPermitted)
		if strings.Contains(strings.ToLower(w.Body.String()), "vercel") {
			t.Errorf("data policy refusal leaks vercel: %s", w.Body.String())
		}
	})

	t.Run("provider_acl_enforces_real_provider_without_leaking_vendor", func(t *testing.T) {
		restrictedKey := "sk-agentcc-decision-openai-only"
		g := newManagedDecisionGateway(t, managedDecisionGatewayOpts{
			balanceMicros: auth.USDToMicros(5),
			extraKeys: []config.AuthKeyConfig{
				{
					Name:      "openai-only",
					Key:       restrictedKey,
					Owner:     "user",
					KeyType:   "byok",
					Providers: []string{"openai"},
					Metadata:  map[string]string{"org_id": "org-jev"},
				},
			},
		})

		r := httptest.NewRequest(http.MethodGet, "/v1/decisions/models", nil)
		r.Header.Set("Authorization", "Bearer "+restrictedKey)
		w := httptest.NewRecorder()
		g.srv.httpServer.Handler.ServeHTTP(w, r)
		if w.Code != http.StatusOK {
			t.Fatalf("GET /v1/decisions/models: HTTP %d %s", w.Code, w.Body.String())
		}
		var list struct {
			Data []decisionModel `json:"data"`
		}
		if err := json.Unmarshal(w.Body.Bytes(), &list); err != nil {
			t.Fatal(err)
		}
		if len(list.Data) != 0 {
			t.Fatalf("restricted key listed managed models despite aclProvider mismatch: %+v", list.Data)
		}

		post := g.postPublic("/v1/systemone", restrictedKey, sysOneBody("typesafe-ai/jev"))
		expectError(t, post, http.StatusForbidden, codeModelNotPermitted)
		if strings.Contains(strings.ToLower(post.Body.String()), "vercel") {
			t.Errorf("provider ACL refusal leaks vercel: %s", post.Body.String())
		}
		if !strings.Contains(post.Body.String(), managedDecisionProviderLabel) {
			t.Errorf("provider ACL refusal = %s, want %q", post.Body.String(), managedDecisionProviderLabel)
		}
	})
}

func TestDecisionManagedDirectTypeSafeProvider(t *testing.T) {
	g := newManagedDecisionGateway(t, managedDecisionGatewayOpts{
		balanceMicros:   auth.USDToMicros(5),
		managedTypeSafe: true,
		noVercel:        true,
	})

	// Eligibility reports managed direct TypeSafe Jev as eligible.
	body, _ := json.Marshal(map[string]any{"models": []string{"typesafe-ai/jev", "jev-1.13.0", "jev-1.14.0"}})
	req := httptest.NewRequest(http.MethodPost, "/-/orgs/org-jev/managed/eligibility", bytes.NewReader(body))
	req.Header.Set("Authorization", "Bearer "+adminToken)
	req.Header.Set("Content-Type", "application/json")
	rec := httptest.NewRecorder()
	g.srv.httpServer.Handler.ServeHTTP(rec, req)
	if rec.Code != http.StatusOK {
		t.Fatalf("eligibility HTTP %d: %s", rec.Code, rec.Body.String())
	}
	var doc managedEligibilityDoc
	_ = json.Unmarshal(rec.Body.Bytes(), &doc)
	if len(doc.Eligible) != 3 {
		t.Fatalf("managed direct typesafe eligibility = %+v, want all 3 eligible", doc)
	}

	// Admin listing marks managed direct TypeSafe Jev with credential_mode/payer.
	listReq := httptest.NewRequest(http.MethodGet, "/-/orgs/org-jev/decisions/models", nil)
	listReq.Header.Set("Authorization", "Bearer "+adminToken)
	listRec := httptest.NewRecorder()
	g.srv.httpServer.Handler.ServeHTTP(listRec, listReq)
	if listRec.Code != http.StatusOK {
		t.Fatalf("GET /-/orgs/org-jev/decisions/models: HTTP %d %s", listRec.Code, listRec.Body.String())
	}
	var list struct {
		Data []decisionModel `json:"data"`
	}
	if err := json.Unmarshal(listRec.Body.Bytes(), &list); err != nil {
		t.Fatal(err)
	}
	if len(list.Data) != 3 {
		t.Fatalf("managed direct typesafe listing = %+v, want 3 entries", list.Data)
	}
	for _, entry := range list.Data {
		if entry.Provider != managedDecisionProviderLabel || entry.CredentialMode != "managed" || entry.Payer != "future_agi_credits" {
			t.Errorf("managed direct typesafe entry = %+v, want provider=%q managed/future_agi_credits", entry, managedDecisionProviderLabel)
		}
	}

	// Execution routes to direct TypeSafe with native model name ("jev-latest") and settles 42 micros.
	w := g.postInternalService("/v1/systemone", sysOneBody("typesafe-ai/jev"), "dsx:direct-ts-ok")
	if w.Code != http.StatusOK {
		t.Fatalf("HTTP %d: %s", w.Code, w.Body.String())
	}
	path, authz, gotModel := g.typesafe.lastCall()
	if path != "/v1/systemone" || authz != "Bearer "+managedDecisionOperatorTSKey || gotModel != "jev-latest" {
		t.Fatalf("direct typesafe call = (%q, %q, %q)", path, authz, gotModel)
	}
	if w.Header().Get("x-agentcc-provider") != managedDecisionProviderLabel || w.Header().Get("x-agentcc-billing-mode") != "managed" || w.Header().Get("x-agentcc-cost") != "0.000042" {
		t.Fatalf("headers: provider=%q mode=%q cost=%q", w.Header().Get("x-agentcc-provider"), w.Header().Get("x-agentcc-billing-mode"), w.Header().Get("x-agentcc-cost"))
	}
	if acct := g.account(t); acct.HeldMicros != 0 || acct.SpentMicros != 42 {
		t.Fatalf("account = %+v", acct)
	}

	// Operator 401 fails closed to 503 managed_billing_unavailable and voids hold.
	g.typesafe.setHandler(func(w http.ResponseWriter, r *http.Request, _ string) {
		w.WriteHeader(http.StatusUnauthorized)
		_, _ = w.Write([]byte(`{"error":{"message":"operator key revoked"}}`))
	})
	w = g.postPublic("/v1/systemone", managedDecisionOrgKey, sysOneBody("typesafe-ai/jev"))
	expectError(t, w, http.StatusServiceUnavailable, "managed_billing_unavailable")
	if acct := g.account(t); acct.HeldMicros != 0 || acct.SpentMicros != 42 {
		t.Fatalf("operator 401 mutated spend/hold: %+v", acct)
	}
}

func TestDecisionSharedManagedGatewayErrorCases(t *testing.T) {
	var cases []struct {
		Name     string `json:"name"`
		Upstream *struct {
			Status int `json:"status"`
		} `json:"upstream"`
		Returned struct {
			Status     int    `json:"status"`
			Code       string `json:"code"`
			RetryAfter string `json:"retry_after"`
		} `json:"returned"`
	}
	if err := json.Unmarshal(loadDecisionFixture(t)["managed_gateway_error_cases"], &cases); err != nil {
		t.Fatal(err)
	}
	if len(cases) == 0 {
		t.Fatal("managed_gateway_error_cases is empty")
	}

	scenarios := map[string]func(t *testing.T) *httptest.ResponseRecorder{
		"managed_not_enabled": func(t *testing.T) *httptest.ResponseRecorder {
			g := newManagedDecisionGateway(t, managedDecisionGatewayOpts{
				balanceMicros: auth.USDToMicros(5),
				orgCfg:        &tenant.OrgConfig{ManagedModels: &tenant.ManagedModelsConfig{Enabled: false}},
			})
			return g.postInternalService("/v1/systemone", sysOneBody("typesafe-ai/jev"), "dsx:c1")
		},
		"managed_non_jev_byok_required": func(t *testing.T) *httptest.ResponseRecorder {
			g := newManagedDecisionGateway(t, managedDecisionGatewayOpts{balanceMicros: auth.USDToMicros(5)})
			return g.postInternalService("/v1/systemone", sysOneBody("openrouter/typesafe/jev-1.13"), "dsx:c2")
		},
		"managed_model_not_allowed": func(t *testing.T) *httptest.ResponseRecorder {
			g := newManagedDecisionGateway(t, managedDecisionGatewayOpts{
				balanceMicros: auth.USDToMicros(5),
				orgCfg: &tenant.OrgConfig{
					ManagedModels: &tenant.ManagedModelsConfig{
						Enabled:             true,
						AllowDataCollection: true,
						DenyModels:          []string{"typesafe-ai/jev"},
					},
				},
			})
			return g.postInternalService("/v1/systemone", sysOneBody("typesafe-ai/jev"), "dsx:c3")
		},
		"managed_credits_exhausted": func(t *testing.T) *httptest.ResponseRecorder {
			g := newManagedDecisionGateway(t, managedDecisionGatewayOpts{balanceMicros: 0})
			return g.postInternalService("/v1/systemone", sysOneBody("typesafe-ai/jev"), "dsx:c4")
		},
		"managed_credits_insufficient": func(t *testing.T) *httptest.ResponseRecorder {
			g := newManagedDecisionGateway(t, managedDecisionGatewayOpts{balanceMicros: 1})
			return g.postInternalService("/v1/systemone", sysOneBody("typesafe-ai/jev"), "dsx:c5")
		},
		"managed_vercel_billing_unavailable": func(t *testing.T) *httptest.ResponseRecorder {
			g := newManagedDecisionGateway(t, managedDecisionGatewayOpts{balanceMicros: auth.USDToMicros(5)})
			g.vercel.setHandler(func(w http.ResponseWriter, r *http.Request, _ string) {
				w.Header().Set("Retry-After", "30")
				w.WriteHeader(http.StatusPaymentRequired)
				_, _ = w.Write([]byte(`{"error":{"message":"team balance empty"}}`))
			})
			return g.postPublic("/v1/systemone", managedDecisionOrgKey, sysOneBody("typesafe-ai/jev"))
		},
	}

	for _, tc := range cases {
		t.Run(tc.Name, func(t *testing.T) {
			run, ok := scenarios[tc.Name]
			if !ok {
				t.Fatalf("no scenario for managed_gateway_error_cases entry %q", tc.Name)
			}
			rr := run(t)
			expectError(t, rr, tc.Returned.Status, tc.Returned.Code)
			if tc.Returned.RetryAfter != "" && rr.Header().Get("Retry-After") != tc.Returned.RetryAfter {
				t.Errorf("Retry-After = %q, want %q", rr.Header().Get("Retry-After"), tc.Returned.RetryAfter)
			}
		})
	}
}
