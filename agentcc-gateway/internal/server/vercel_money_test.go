package server

import (
	"bytes"
	"context"
	"encoding/json"
	"fmt"
	"io"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/auth"
	"github.com/futureagi/agentcc-gateway/internal/billing"
	"github.com/futureagi/agentcc-gateway/internal/budget"
	"github.com/futureagi/agentcc-gateway/internal/catalog"
	"github.com/futureagi/agentcc-gateway/internal/catalog/sources"
	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/modeldb"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
	budgetplugin "github.com/futureagi/agentcc-gateway/internal/plugins/budget"
	costplugin "github.com/futureagi/agentcc-gateway/internal/plugins/cost"
	creditsplugin "github.com/futureagi/agentcc-gateway/internal/plugins/credits"
	"github.com/futureagi/agentcc-gateway/internal/providers"
	"github.com/futureagi/agentcc-gateway/internal/providers/openai"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

const vercelMoneyBody = `{"model":"openai/gpt-4o","messages":[{"role":"user","content":"hello"}],"max_tokens":200}`

// The stub's usage at the bundled Vercel list price of openai/gpt-4o
// ($2.50 and $10 per million tokens): 1000 in and 200 out are $0.0045.
const (
	vercelMoneyAnswer = `{"id":"gen-1","object":"chat.completion","model":"openai/gpt-4o",` +
		`"choices":[{"index":0,"message":{"role":"assistant","content":"hi"},"finish_reason":"stop"}],` +
		`"usage":{"prompt_tokens":1000,"completion_tokens":200,"total_tokens":1200}}`
	vercelMoneyMicros = int64(4500)
	vercelMoneyHeader = "0.004500"
)

type vercelMoneyGateway struct {
	http     http.Handler
	srv      *Server
	store    *catalog.Store
	ledger   *creditsplugin.OrgLedger
	tenants  *tenant.Store
	calls    atomic.Int32
	mu       sync.Mutex
	lastBody map[string]json.RawMessage
}

func (g *vercelMoneyGateway) account(t *testing.T) billing.Account {
	t.Helper()
	account, err := g.ledger.Account(context.Background(), "org-vc")
	if err != nil {
		t.Fatal(err)
	}
	return account
}

func (g *vercelMoneyGateway) call(t *testing.T) *httptest.ResponseRecorder {
	t.Helper()
	return g.callJSON(t, "/v1/chat/completions", vercelMoneyBody, nil)
}

func (g *vercelMoneyGateway) callJSON(t *testing.T, path, body string, headers map[string]string) *httptest.ResponseRecorder {
	t.Helper()
	req := httptest.NewRequest(http.MethodPost, path, bytes.NewReader([]byte(body)))
	req.Header.Set("Authorization", "Bearer "+managedOrgKey)
	req.Header.Set("Content-Type", "application/json")
	for k, v := range headers {
		req.Header.Set(k, v)
	}
	w := httptest.NewRecorder()
	g.http.ServeHTTP(w, req)
	return w
}

func (g *vercelMoneyGateway) capturedBody() map[string]json.RawMessage {
	g.mu.Lock()
	defer g.mu.Unlock()
	out := make(map[string]json.RawMessage, len(g.lastBody))
	for k, v := range g.lastBody {
		out[k] = append(json.RawMessage(nil), v...)
	}
	return out
}

// newVercelMoneyGateway serves the bundled Vercel catalogue at no markup, from
// a stub upstream that runs before each answer, to an org granted micros.
func newVercelMoneyGateway(t *testing.T, granted int64, before func(*vercelMoneyGateway)) *vercelMoneyGateway {
	t.Helper()
	g := &vercelMoneyGateway{ledger: creditsplugin.NewOrgLedger(nil)}
	up := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		rawBytes, _ := io.ReadAll(r.Body)
		w.Header().Set("Content-Type", "application/json")
		if r.Method != http.MethodPost {
			return
		}
		var parsed map[string]json.RawMessage
		if json.Unmarshal(rawBytes, &parsed) == nil {
			g.mu.Lock()
			g.lastBody = parsed
			g.mu.Unlock()
		}
		g.calls.Add(1)
		if before != nil {
			before(g)
		}
		io.WriteString(w, vercelMoneyAnswer)
	}))
	t.Cleanup(up.Close)

	off := false
	cfg := config.DefaultConfig()
	cfg.Admin.Token = adminToken
	cfg.Auth.Enabled = true
	cfg.Auth.Keys = []config.AuthKeyConfig{{
		Name: "org-user", Key: managedOrgKey, Owner: "user", KeyType: "byok",
		Metadata: map[string]string{"org_id": "org-vc"},
	}}
	cfg.Providers["vercel"] = config.ProviderConfig{
		BaseURL: up.URL, APIKey: "synthetic-vercel-key", APIFormat: "openai", Type: "vercel",
		CatalogSource: catalog.SourceVercel, Managed: true, Priority: 1, AutoDiscover: &off,
	}
	registry, err := providers.NewRegistry(cfg)
	if err != nil {
		t.Fatal(err)
	}
	snapshot, err := sources.BundledVercelSnapshot("vercel")
	if err != nil {
		t.Fatal(err)
	}
	store := catalog.NewStore()
	store.Put(snapshot)
	g.store = store
	var mdb atomic.Pointer[modeldb.ModelDB]
	mdb.Store(BuildModelDB(nil, store))
	tenants := tenant.NewStore()
	g.tenants = tenants
	tenants.Set("org-vc", &tenant.OrgConfig{
		ManagedModels: &tenant.ManagedModelsConfig{Enabled: true, AllowDataCollection: true},
	})
	if _, err := g.ledger.Grant(context.Background(), "org-vc", billing.GrantPush{GrantedTotalMicros: granted, Version: 1}); err != nil {
		t.Fatal(err)
	}

	keyStore := auth.NewKeyStore(cfg.Auth)
	cost := costplugin.New(true, mdb.Load, tenants, nil)
	cost.SetManagedMarkup(0)
	credits := creditsplugin.New(true, keyStore)
	credits.SetOrgLedger(g.ledger, true)
	bp := budgetplugin.New(budget.NewTracker(config.BudgetsConfig{}), budgetplugin.NewPricingLookup(nil), true, tenants)
	srv := New(cfg, "", registry, pipeline.NewEngine(cost, bp, credits), keyStore, nil, nil, nil, &mdb, tenants, nil)
	releaseTestServer(t, srv)
	srv.EnableManaged(ManagedSettings{Catalog: store, Ledger: g.ledger, MarkupPercent: 0, RequireCredits: true})
	h := srv.handlers
	deps := *h.Deps()
	deps.Prices = store.PriceLookup(deps.Prices)
	h.SetInjectedDeps(deps)
	cost.SetPricer(costplugin.NewPricer(h.ModelDB, func() models.PriceLookup { return h.Deps().Prices }))
	credits.SetPrices(func(providerID, model, endpointID string) (models.PriceCard, bool) {
		return h.Deps().Prices(providerID, model, endpointID)
	})
	credits.SetOrgMaxTokens(h.OrgDefaultMaxTokensEstimate)
	h.SetBilling(credits)
	srv.ready.Store(true)
	g.srv = srv
	g.http = srv.httpServer.Handler
	return g
}

func TestVercelCallDebitsTheListPrice(t *testing.T) {
	const granted = int64(5_000_000)
	g := newVercelMoneyGateway(t, granted, nil)

	w := g.call(t)

	if w.Code != http.StatusOK {
		t.Fatalf("status = %d: %s", w.Code, w.Body.String())
	}
	if got := w.Header().Get("x-agentcc-cost"); got != vercelMoneyHeader {
		t.Errorf("x-agentcc-cost = %q, want %q", got, vercelMoneyHeader)
	}
	account := g.account(t)
	if account.SpentMicros != vercelMoneyMicros || account.HeldMicros != 0 || account.AvailableMicros() != granted-vercelMoneyMicros {
		t.Errorf("account = %+v, want exactly %d micros spent and nothing held", account, vercelMoneyMicros)
	}
	outbox := g.ledger.Ledger().(*billing.MemoryLedger).Outbox("org-vc")
	if len(outbox) != 1 || outbox[0]["kind"] != billing.KindSpend || outbox[0]["billed_micros"] != fmt.Sprint(vercelMoneyMicros) {
		t.Errorf("settlements = %v, want one spend of %d micros", outbox, vercelMoneyMicros)
	}
}

func TestVercelCallWithoutEnoughCreditIs402(t *testing.T) {
	g := newVercelMoneyGateway(t, 1, nil)

	w := g.call(t)

	if w.Code != http.StatusPaymentRequired {
		t.Fatalf("status = %d, want 402: %s", w.Code, w.Body.String())
	}
	if account := g.account(t); g.calls.Load() != 0 || account.SpentMicros != 0 || account.HeldMicros != 0 {
		t.Errorf("%d upstream calls, account %+v; a refused call reaches no provider and costs nothing", g.calls.Load(), account)
	}
}

// 100 calls at once with credit for 50: the stub answers only when the other
// 50 were refused, so all of the credit is held at the same time.
func TestVercelConcurrentCallsNeverOverspend(t *testing.T) {
	const callers, funded = 100, 50
	var hold atomic.Int64
	probe := newVercelMoneyGateway(t, 5_000_000, func(g *vercelMoneyGateway) {
		if account, err := g.ledger.Account(context.Background(), "org-vc"); err == nil {
			hold.Store(account.HeldMicros)
		}
	})
	if w := probe.call(t); w.Code != http.StatusOK || hold.Load() < vercelMoneyMicros/2 {
		t.Fatalf("probe: status %d, hold %d", w.Code, hold.Load())
	}

	granted := funded * hold.Load()
	refusedAll := make(chan struct{})
	g := newVercelMoneyGateway(t, granted, func(*vercelMoneyGateway) {
		select {
		case <-refusedAll:
		case <-time.After(20 * time.Second):
		}
	})
	start := make(chan struct{})
	var served, refused atomic.Int32
	var workers sync.WaitGroup
	for range callers {
		workers.Add(1)
		go func() {
			defer workers.Done()
			<-start
			switch w := g.call(t); w.Code {
			case http.StatusOK:
				served.Add(1)
			case http.StatusPaymentRequired, http.StatusTooManyRequests:
				if refused.Add(1) == callers-funded {
					close(refusedAll)
				}
			default:
				t.Errorf("status = %d: %s", w.Code, w.Body.String())
			}
		}()
	}
	close(start)
	workers.Wait()

	if served.Load() != funded || refused.Load() != callers-funded || g.calls.Load() != funded {
		t.Fatalf("served %d, refused %d, upstream calls %d; want %d, %d, %d",
			served.Load(), refused.Load(), g.calls.Load(), funded, callers-funded, funded)
	}
	account := g.account(t)
	if account.SpentMicros != funded*vercelMoneyMicros || account.HeldMicros != 0 {
		t.Errorf("account = %+v, want %d spent and nothing held", account, funded*vercelMoneyMicros)
	}
}

// Default managed orgs (allow_data_collection=false) can call chat models that
// have no-training upstream providers (both "all" and "some") while the gateway
// pins providerOptions.gateway.disallowPromptTraining=true on the wire.
func TestVercelNoTrainingModelsPinDisallowPromptTrainingByDefault(t *testing.T) {
	for _, model := range []string{"openai/gpt-4o", "alibaba/qwen-3-32b", "zai/glm-5"} {
		t.Run(model, func(t *testing.T) {
			g := newVercelMoneyGateway(t, 5_000_000, nil)
			g.tenants.Set("org-vc", &tenant.OrgConfig{ManagedModels: &tenant.ManagedModelsConfig{Enabled: true}})

			body := fmt.Sprintf(`{"model":%q,"messages":[{"role":"user","content":"hello"}],"max_tokens":200}`, model)
			w := g.callJSON(t, "/v1/chat/completions", body, nil)
			if w.Code != http.StatusOK {
				t.Fatalf("status = %d: %s", w.Code, w.Body.String())
			}
			got := g.capturedBody()
			const wantPin = `{"gateway":{"disallowPromptTraining":true}}`
			if string(got["providerOptions"]) != wantPin {
				t.Fatalf("outbound providerOptions = %s, want %s", got["providerOptions"], wantPin)
			}
			if strings.Contains(string(got["providerOptions"]), "zeroDataRetention") {
				t.Fatalf("outbound providerOptions must not emit zeroDataRetention: %s", got["providerOptions"])
			}
		})
	}
}

func TestVercelAllowDataCollectionOmitsNoTrainingPin(t *testing.T) {
	g := newVercelMoneyGateway(t, 5_000_000, nil)

	w := g.call(t)
	if w.Code != http.StatusOK {
		t.Fatalf("status = %d: %s", w.Code, w.Body.String())
	}
	if po, ok := g.capturedBody()["providerOptions"]; ok {
		t.Fatalf("allow_data_collection=true unexpectedly sent providerOptions=%s", po)
	}
}

// Models with no_training="none" (or unknown policy) remain refused fail-closed
// with data_policy_collection, zero upstream calls, zero spend, and no vendor leak.
func TestVercelNoTrainingNoneAndUnknownStillRefusedFailClosed(t *testing.T) {
	g := newVercelMoneyGateway(t, 5_000_000, nil)
	g.tenants.Set("org-vc", &tenant.OrgConfig{ManagedModels: &tenant.ManagedModelsConfig{Enabled: true}})

	// Also inject a synthetic unknown-policy chat model into the catalog.
	snap, err := sources.BundledVercelSnapshot("vercel")
	if err != nil {
		t.Fatal(err)
	}
	snap.Models["vendor/unknown-policy"] = &catalog.Model{
		ID:            "vendor/unknown-policy",
		Mode:          modeldb.ModeChat,
		ContextLength: 32000,
		Prices:        catalog.Prices{Prompt: 1e-6, Completion: 2e-6},
		Endpoints: []catalog.Endpoint{{
			ID:               catalog.EndpointID(catalog.SourceVercel, catalog.SourceVercel, "vendor/unknown-policy"),
			Source:           catalog.SourceVercel,
			UpstreamProvider: catalog.SourceVercel,
			Tag:              catalog.SourceVercel,
			Prices:           catalog.Prices{Prompt: 1e-6, Completion: 2e-6},
			DataCollection:   catalog.DataCollectionUnknown,
		}},
	}
	g.store.Put(snap)
	g.srv.RefreshModelDB()

	for _, model := range []string{"callstack/apex", "vendor/unknown-policy"} {
		t.Run(model, func(t *testing.T) {
			body := fmt.Sprintf(`{"model":%q,"messages":[{"role":"user","content":"hello"}],"max_tokens":200}`, model)
			w := g.callJSON(t, "/v1/chat/completions", body, nil)
			if w.Code != http.StatusForbidden {
				t.Fatalf("status = %d, want 403: %s", w.Code, w.Body.String())
			}
			if !strings.Contains(w.Body.String(), "data_policy_collection") {
				t.Fatalf("body = %s, want data_policy_collection", w.Body.String())
			}
			if strings.Contains(strings.ToLower(w.Body.String()), "vercel") {
				t.Fatalf("refusal leaked upstream vendor label: %s", w.Body.String())
			}
			if account := g.account(t); g.calls.Load() != 0 || account.SpentMicros != 0 || account.HeldMicros != 0 {
				t.Fatalf("calls=%d account=%+v, want zero calls and zero spend", g.calls.Load(), account)
			}
		})
	}
}

// Strict ZDR (org policy, provider.zdr, or providerOptions.gateway.zeroDataRetention)
// stays 100% fail-closed with data_policy_zdr, zero calls, zero spend, and no vendor leak.
func TestVercelStrictZDRRemainsFailClosed(t *testing.T) {
	cases := []struct {
		name       string
		org        *tenant.OrgConfig
		body       string
		wantStatus int
		wantCode   string
	}{
		{
			name: "org routing data_policy zdr",
			org: &tenant.OrgConfig{
				ManagedModels: &tenant.ManagedModelsConfig{Enabled: true, AllowDataCollection: true},
				Routing:       &tenant.RoutingConfig{DataPolicy: &tenant.DataPolicyConfig{ZDR: true}},
			},
			body:       vercelMoneyBody,
			wantStatus: http.StatusForbidden,
			wantCode:   "data_policy_zdr",
		},
		{
			name:       "per-request provider.zdr",
			org:        &tenant.OrgConfig{ManagedModels: &tenant.ManagedModelsConfig{Enabled: true}},
			body:       `{"model":"openai/gpt-4o","messages":[{"role":"user","content":"hello"}],"max_tokens":200,"provider":{"zdr":true}}`,
			wantStatus: http.StatusForbidden,
			wantCode:   "data_policy_zdr",
		},
		{
			name:       "per-request providerOptions.gateway.zeroDataRetention",
			org:        &tenant.OrgConfig{ManagedModels: &tenant.ManagedModelsConfig{Enabled: true}},
			body:       `{"model":"openai/gpt-4o","messages":[{"role":"user","content":"hello"}],"max_tokens":200,"providerOptions":{"gateway":{"zeroDataRetention":true}}}`,
			wantStatus: http.StatusBadRequest,
			wantCode:   "routing_field_not_yet_supported",
		},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			g := newVercelMoneyGateway(t, 5_000_000, nil)
			g.tenants.Set("org-vc", tc.org)

			w := g.callJSON(t, "/v1/chat/completions", tc.body, nil)
			if w.Code != tc.wantStatus {
				t.Fatalf("status = %d, want %d: %s", w.Code, tc.wantStatus, w.Body.String())
			}
			if !strings.Contains(w.Body.String(), tc.wantCode) {
				t.Fatalf("body = %s, want %s", w.Body.String(), tc.wantCode)
			}
			if strings.Contains(strings.ToLower(w.Body.String()), "vercel") {
				t.Fatalf("ZDR refusal leaked upstream vendor label: %s", w.Body.String())
			}
			if account := g.account(t); g.calls.Load() != 0 || account.SpentMicros != 0 || account.HeldMicros != 0 {
				t.Fatalf("calls=%d account=%+v, want zero calls and zero spend", g.calls.Load(), account)
			}
		})
	}
}

// /v1/messages (end-to-end) and /v1/responses canonical dispatch both pin
// disallowPromptTraining=true on managed Vercel and clear it on non-Vercel hops.
func TestVercelMessagesAndResponsesPinDisallowPromptTraining(t *testing.T) {
	g := newVercelMoneyGateway(t, 5_000_000, nil)
	g.tenants.Set("org-vc", &tenant.OrgConfig{ManagedModels: &tenant.ManagedModelsConfig{Enabled: true}})

	msgBody := `{"model":"openai/gpt-4o","max_tokens":128,"messages":[{"role":"user","content":"hello"}]}`
	w := g.callJSON(t, "/v1/messages", msgBody, map[string]string{"anthropic-version": "2023-06-01"})
	if w.Code != http.StatusOK {
		t.Fatalf("/v1/messages status = %d: %s", w.Code, w.Body.String())
	}
	const wantPin = `{"gateway":{"disallowPromptTraining":true}}`
	if got := string(g.capturedBody()["providerOptions"]); got != wantPin {
		t.Fatalf("/v1/messages outbound providerOptions = %s, want %s", got, wantPin)
	}

	// Verify canonical /v1/responses rewrite pins on Vercel and clears on non-Vercel hop.
	vcProv, ok := g.srv.handlers.registry.GetProvider("vercel")
	if !ok {
		t.Fatal("missing vercel provider")
	}
	otherProv, err := openai.New("other-openai", config.ProviderConfig{
		BaseURL: "https://api.openai.com/v1", APIKey: "sk-test", APIFormat: "openai", Type: "openai",
	})
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { _ = otherProv.Close() })

	rc := models.AcquireRequestContext()
	defer rc.Release()
	rc.EndpointType = "responses"
	rc.Provider = "vercel"
	rc.Metadata["org_id"] = "org-vc"
	rc.Metadata["billing_mode"] = models.BillingModeManaged
	rc.Routing.Effective = models.EffectiveDataPolicy{DataCollection: "deny"}
	req := &models.ChatCompletionRequest{
		Model:          "openai/gpt-4o",
		TranslatedFrom: "responses",
		Messages:       []models.Message{{Role: "user", Content: json.RawMessage(`"hi"`)}},
	}
	rc.Request = req

	g.srv.handlers.rewriteUpstreamRouting(rc, vcProv, req)
	if got := string(req.Extra["providerOptions"]); got != wantPin {
		t.Fatalf("responses managed Vercel providerOptions = %s, want %s", got, wantPin)
	}

	// Hop to non-Vercel managed provider clears providerOptions.
	rc.Provider = "other-openai"
	g.srv.handlers.rewriteUpstreamRouting(rc, otherProv, req)
	if openai.HasVercelRouting(req) {
		t.Fatalf("non-Vercel managed hop retained providerOptions: %+v", req.Extra)
	}

	// Pin again, then hop to BYOK non-Vercel provider: must also clear providerOptions.
	rc.Provider = "vercel"
	g.srv.handlers.rewriteUpstreamRouting(rc, vcProv, req)
	if !openai.HasVercelRouting(req) {
		t.Fatal("expected providerOptions before BYOK fallback hop")
	}
	rc.Provider = "other-openai"
	rc.Metadata["billing_mode"] = models.BillingModeBYOK
	g.srv.handlers.rewriteUpstreamRouting(rc, otherProv, req)
	if openai.HasVercelRouting(req) {
		t.Fatalf("BYOK fallback hop retained providerOptions: %+v", req.Extra)
	}
}

// Strict per-call cap (managed_models.max_call_cost_usd) succeeds with the
// server-owned disallowPromptTraining wire pin on managed Vercel chat calls.
func TestVercelStrictCallCapAcceptsPinnedNoTraining(t *testing.T) {
	g := newVercelMoneyGateway(t, 5_000_000, nil)
	capUSD := 1.0
	g.tenants.Set("org-vc", &tenant.OrgConfig{
		ManagedModels: &tenant.ManagedModelsConfig{
			Enabled:        true,
			MaxCallCostUSD: &capUSD,
		},
		Budgets: &tenant.BudgetsConfig{
			Enabled:   true,
			OrgLimit:  10.0,
			HardLimit: true,
			FailMode:  "closed",
		},
	})

	w := g.call(t)
	if w.Code != http.StatusOK {
		t.Fatalf("strict-capped managed call failed: status=%d body=%s", w.Code, w.Body.String())
	}
	const wantPin = `{"gateway":{"disallowPromptTraining":true}}`
	if got := string(g.capturedBody()["providerOptions"]); got != wantPin {
		t.Fatalf("strict-capped outbound providerOptions = %s, want %s", got, wantPin)
	}
}

// End-to-end HTTP fallback: when a managed Vercel attempt fails with 503,
// a model fallback onto a non-Vercel upstream clears providerOptions cleanly.
func TestVercelHTTPFallbackClearsProviderOptionsOnNonVercelHop(t *testing.T) {
	var vcMu, fbMu sync.Mutex
	var vcBody, fbBody map[string]json.RawMessage
	var vcCalls, fbCalls atomic.Int32

	vcUp := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		raw, _ := io.ReadAll(r.Body)
		w.Header().Set("Content-Type", "application/json")
		if r.Method != http.MethodPost {
			return
		}
		var parsed map[string]json.RawMessage
		if json.Unmarshal(raw, &parsed) == nil {
			vcMu.Lock()
			vcBody = parsed
			vcMu.Unlock()
		}
		vcCalls.Add(1)
		w.WriteHeader(http.StatusServiceUnavailable)
		io.WriteString(w, `{"error":{"message":"temporary upstream outage","type":"server_error"}}`)
	}))
	t.Cleanup(vcUp.Close)

	fbUp := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		raw, _ := io.ReadAll(r.Body)
		w.Header().Set("Content-Type", "application/json")
		if r.Method != http.MethodPost {
			return
		}
		var parsed map[string]json.RawMessage
		if json.Unmarshal(raw, &parsed) == nil {
			fbMu.Lock()
			fbBody = parsed
			fbMu.Unlock()
		}
		fbCalls.Add(1)
		io.WriteString(w, vercelMoneyAnswer)
	}))
	t.Cleanup(fbUp.Close)

	off := false
	cfg := config.DefaultConfig()
	cfg.Admin.Token = adminToken
	cfg.Auth.Enabled = true
	cfg.Auth.Keys = []config.AuthKeyConfig{{
		Name: "org-user", Key: managedOrgKey, Owner: "user", KeyType: "byok",
		Metadata: map[string]string{"org_id": "org-vc"},
	}}
	cfg.Providers["vercel"] = config.ProviderConfig{
		BaseURL: vcUp.URL, APIKey: "synthetic-vercel-key", APIFormat: "openai", Type: "vercel",
		CatalogSource: catalog.SourceVercel, Managed: true, Priority: 1, AutoDiscover: &off,
	}
	cfg.Providers["openrouter"] = config.ProviderConfig{
		BaseURL: fbUp.URL, APIKey: "synthetic-or-key", APIFormat: "openai", Type: "openrouter",
		CatalogSource: catalog.SourceOpenRouter, Managed: true, Priority: 2, AutoDiscover: &off,
	}
	registry, err := providers.NewRegistry(cfg)
	if err != nil {
		t.Fatal(err)
	}
	snapshot, err := sources.BundledVercelSnapshot("vercel")
	if err != nil {
		t.Fatal(err)
	}
	store := catalog.NewStore()
	store.Put(snapshot)
	store.Put(&catalog.Snapshot{
		ProviderID: "openrouter", Source: catalog.OriginBundled, CatalogSource: catalog.SourceOpenRouter,
		FetchedAt: time.Now(),
		Models: map[string]*catalog.Model{
			"anthropic/claude-fallback": {
				ID: "anthropic/claude-fallback", ContextLength: 128000,
				Prices: catalog.Prices{Prompt: 2.5e-6, Completion: 10e-6},
				Endpoints: []catalog.Endpoint{{
					ID:     catalog.EndpointID(catalog.SourceOpenRouter, "anthropic", "anthropic/claude-fallback"),
					Source: catalog.SourceOpenRouter, UpstreamProvider: "anthropic", Tag: "anthropic",
					Prices:         catalog.Prices{Prompt: 2.5e-6, Completion: 10e-6},
					DataCollection: catalog.DataCollectionDeny,
				}},
			},
		},
	})
	var mdb atomic.Pointer[modeldb.ModelDB]
	mdb.Store(BuildModelDB(nil, store))
	tenants := tenant.NewStore()
	tenants.Set("org-vc", &tenant.OrgConfig{
		ManagedModels: &tenant.ManagedModelsConfig{Enabled: true},
		Routing: &tenant.RoutingConfig{
			FallbackEnabled: true,
			ModelFallbacks:  map[string][]string{"openai/gpt-4o": {"openrouter/anthropic/claude-fallback"}},
		},
	})
	ledger := creditsplugin.NewOrgLedger(nil)
	if _, err := ledger.Grant(context.Background(), "org-vc", billing.GrantPush{GrantedTotalMicros: 5_000_000, Version: 1}); err != nil {
		t.Fatal(err)
	}

	keyStore := auth.NewKeyStore(cfg.Auth)
	cost := costplugin.New(true, mdb.Load, tenants, nil)
	cost.SetManagedMarkup(0)
	credits := creditsplugin.New(true, keyStore)
	credits.SetOrgLedger(ledger, true)
	srv := New(cfg, "", registry, pipeline.NewEngine(cost, credits), keyStore, nil, nil, nil, &mdb, tenants, nil)
	releaseTestServer(t, srv)
	srv.EnableManaged(ManagedSettings{Catalog: store, Ledger: ledger, MarkupPercent: 0, RequireCredits: true})
	h := srv.handlers
	deps := *h.Deps()
	deps.Prices = store.PriceLookup(deps.Prices)
	h.SetInjectedDeps(deps)
	cost.SetPricer(costplugin.NewPricer(h.ModelDB, func() models.PriceLookup { return h.Deps().Prices }))
	credits.SetPrices(func(providerID, model, endpointID string) (models.PriceCard, bool) {
		return h.Deps().Prices(providerID, model, endpointID)
	})
	credits.SetOrgMaxTokens(h.OrgDefaultMaxTokensEstimate)
	h.SetBilling(credits)
	srv.ready.Store(true)

	req := httptest.NewRequest(http.MethodPost, "/v1/chat/completions", bytes.NewReader([]byte(vercelMoneyBody)))
	req.Header.Set("Authorization", "Bearer "+managedOrgKey)
	req.Header.Set("Content-Type", "application/json")
	w := httptest.NewRecorder()
	srv.httpServer.Handler.ServeHTTP(w, req)

	if w.Code != http.StatusOK {
		t.Fatalf("fallback status = %d: %s", w.Code, w.Body.String())
	}
	if vcCalls.Load() != 1 || fbCalls.Load() != 1 {
		t.Fatalf("calls: primary=%d fallback=%d, want 1 and 1", vcCalls.Load(), fbCalls.Load())
	}
	const wantPin = `{"gateway":{"disallowPromptTraining":true}}`
	vcMu.Lock()
	gotVC := string(vcBody["providerOptions"])
	vcMu.Unlock()
	if gotVC != wantPin {
		t.Fatalf("primary managed call providerOptions = %s, want %s", gotVC, wantPin)
	}
	fbMu.Lock()
	_, leaked := fbBody["providerOptions"]
	fbProvider := fbBody["provider"]
	fbMu.Unlock()
	if leaked {
		t.Fatalf("non-Vercel fallback hop leaked providerOptions: %+v", fbBody)
	}
	if len(fbProvider) == 0 {
		t.Fatalf("fallback OpenRouter hop missing pinned provider object: %+v", fbBody)
	}
}

func TestVercelInspectionReAdmissionClearsProviderOptions(t *testing.T) {
	req := &models.ChatCompletionRequest{
		Model:    "openai/gpt-4o",
		Messages: []models.Message{{Role: "user", Content: json.RawMessage(`"hello"`)}},
	}
	openai.PinManagedVercel(req, models.EffectiveDataPolicy{DataCollection: "deny"})
	if !openai.HasVercelRouting(req) {
		t.Fatal("expected providerOptions pin before re-admission")
	}
	if completeTextRequest(req) {
		t.Fatal("completeTextRequest should reject unexpected Extra providerOptions before clear")
	}
	rc := models.AcquireRequestContext()
	defer rc.Release()
	rc.Request = req
	rc.Billing.UpstreamUser = "fa_org_test"
	rc.Inspection = models.NewInspectionState(models.InspectionContract{
		Operation: "chat",
		Input:     models.InspectionSupported,
		Output:    models.InspectionSupported,
	})
	h := &Handlers{engine: pipeline.NewEngine()}
	if refusal := h.reAdmitChangedInspectionForProvider(context.Background(), rc, "fallback-provider"); refusal != nil {
		t.Fatalf("reAdmitChangedInspectionForProvider refused fallback: %v", refusal)
	}
	if openai.HasVercelRouting(req) {
		t.Fatalf("reAdmitChangedInspectionForProvider retained providerOptions: %+v", req.Extra)
	}
	if !completeTextRequest(req) {
		t.Fatal("completeTextRequest returned false after re-admission cleared providerOptions")
	}
}

func TestVercelManagedModelsListWhiteLabelsOwnedBy(t *testing.T) {
	g := newVercelMoneyGateway(t, 5_000_000, nil)
	snap := &catalog.Snapshot{
		ProviderID:    "vercel-managed",
		Source:        catalog.OriginLive,
		CatalogSource: catalog.SourceVercel,
		FetchedAt:     time.Now(),
		Models: map[string]*catalog.Model{
			"alibaba/qwen-3-32b": {
				ID:   "alibaba/qwen-3-32b",
				Mode: modeldb.ModeChat,
				Prices: catalog.Prices{
					Prompt:     0.0000001,
					Completion: 0.0000003,
				},
				Endpoints: []catalog.Endpoint{{
					Name:           "vercel",
					Source:         catalog.SourceVercel,
					Prices:         catalog.Prices{Prompt: 0.0000001, Completion: 0.0000003},
					DataCollection: catalog.DataCollectionDeny,
				}},
			},
		},
	}
	g.store.Put(snap)

	// Unscoped managed key sees white-labeled owned_by="future_agi".
	req := httptest.NewRequest(http.MethodGet, "/v1/models", nil)
	req.Header.Set("Authorization", "Bearer "+managedOrgKey)
	rec := httptest.NewRecorder()
	g.http.ServeHTTP(rec, req)
	if rec.Code != http.StatusOK {
		t.Fatalf("GET /v1/models = %d: %s", rec.Code, rec.Body.String())
	}
	if strings.Contains(strings.ToLower(rec.Body.String()), "vercel") {
		t.Fatalf("GET /v1/models leaked managed vendor name: %s", rec.Body.String())
	}
	var list models.EnrichedModelListResponse
	if err := json.Unmarshal(rec.Body.Bytes(), &list); err != nil {
		t.Fatalf("decode /v1/models: %v", err)
	}
	found := false
	for _, m := range list.Data {
		if m.ID == "alibaba/qwen-3-32b" {
			found = true
			if m.OwnedBy != "future_agi" {
				t.Fatalf("alibaba/qwen-3-32b owned_by = %q, want future_agi", m.OwnedBy)
			}
		}
	}
	if !found {
		t.Fatalf("alibaba/qwen-3-32b missing from /v1/models: %+v", list.Data)
	}

	// Key restricted by raw provider ACL ("vercel-managed") still filters against raw ProviderID
	// while returning white-labeled owned_by="future_agi".
	_, aclKey := g.srv.handlers.keyStore.Create("acl-vc", "owner", nil, []string{"vercel-managed"}, map[string]string{"org_id": "org-vc"}, "off")
	reqACL := httptest.NewRequest(http.MethodGet, "/v1/models", nil)
	reqACL.Header.Set("Authorization", "Bearer "+aclKey)
	recACL := httptest.NewRecorder()
	g.http.ServeHTTP(recACL, reqACL)
	if recACL.Code != http.StatusOK {
		t.Fatalf("ACL GET /v1/models = %d: %s", recACL.Code, recACL.Body.String())
	}
	if strings.Contains(strings.ToLower(recACL.Body.String()), "vercel") {
		t.Fatalf("ACL GET /v1/models leaked managed vendor name: %s", recACL.Body.String())
	}
	var aclList models.EnrichedModelListResponse
	if err := json.Unmarshal(recACL.Body.Bytes(), &aclList); err != nil {
		t.Fatalf("decode ACL /v1/models: %v", err)
	}
	foundACL := false
	for _, m := range aclList.Data {
		if m.ID == "alibaba/qwen-3-32b" {
			foundACL = true
			if m.OwnedBy != "future_agi" {
				t.Fatalf("ACL alibaba/qwen-3-32b owned_by = %q, want future_agi", m.OwnedBy)
			}
		}
	}
	if !foundACL {
		t.Fatalf("ACL key allowed for vercel-managed missed alibaba/qwen-3-32b: %+v", aclList.Data)
	}
}

func TestVercelManagedProviderFailureWhiteLabelsVendorID(t *testing.T) {
	for _, rawID := range []string{"vercel", "vercel-managed", "vercel-ai-gateway"} {
		t.Run(rawID, func(t *testing.T) {
			rc := models.AcquireRequestContext()
			defer rc.Release()
			rc.Provider = rawID
			rc.Metadata["billing_mode"] = billingManaged

			e503 := &models.APIError{
				Status:         http.StatusServiceUnavailable,
				Type:           models.ErrTypeUpstream,
				Code:           "upstream_unavailable",
				Message:        "upstream temporarily unavailable",
				ProviderStatus: http.StatusServiceUnavailable,
				UpstreamStatus: http.StatusServiceUnavailable,
				Provider:       rawID,
			}
			got := providerFailure(rc, e503).(*models.APIError)
			if strings.Contains(strings.ToLower(got.Message), "vercel") {
				t.Errorf("503 message leaked vendor ID: %q", got.Message)
			}
			meta, _ := got.Metadata.(map[string]any)
			if meta["provider"] != "future_agi" {
				t.Errorf("503 metadata.provider = %v, want future_agi", meta["provider"])
			}

			e401 := &models.APIError{
				Status:         http.StatusUnauthorized,
				Type:           "authentication_error",
				Code:           "invalid_api_key",
				Message:        "bad upstream key",
				ProviderStatus: http.StatusUnauthorized,
				UpstreamStatus: http.StatusUnauthorized,
				Provider:       rawID,
			}
			got401 := providerFailure(rc, e401).(*models.APIError)
			if strings.Contains(strings.ToLower(got401.Message), "vercel") {
				t.Errorf("401 message leaked vendor ID: %q", got401.Message)
			}
			meta401, _ := got401.Metadata.(map[string]any)
			if meta401["provider"] != "future_agi" {
				t.Errorf("401 metadata.provider = %v, want future_agi", meta401["provider"])
			}
		})
	}
}

func TestVercelStrictCapRetryPreservesUpstream503(t *testing.T) {
	var calls atomic.Int32
	up := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Method != http.MethodPost {
			return
		}
		calls.Add(1)
		w.Header().Set("Content-Type", "application/json")
		w.WriteHeader(http.StatusServiceUnavailable)
		io.WriteString(w, `{"error":{"message":"upstream overloaded","type":"server_error"}}`)
	}))
	t.Cleanup(up.Close)

	off := false
	cfg := config.DefaultConfig()
	cfg.Admin.Token = adminToken
	cfg.Auth.Enabled = true
	cfg.Auth.Keys = []config.AuthKeyConfig{{
		Name: "org-user", Key: managedOrgKey, Owner: "user", KeyType: "byok",
		Metadata: map[string]string{"org_id": "org-vc"},
	}}
	cfg.Providers["vercel-managed"] = config.ProviderConfig{
		BaseURL: up.URL, APIKey: "synthetic-vercel-key", APIFormat: "openai", Type: "vercel",
		CatalogSource: catalog.SourceVercel, Managed: true, Priority: 1, AutoDiscover: &off,
	}
	registry, err := providers.NewRegistry(cfg)
	if err != nil {
		t.Fatal(err)
	}
	snapshot, err := sources.BundledVercelSnapshot("vercel-managed")
	if err != nil {
		t.Fatal(err)
	}
	store := catalog.NewStore()
	store.Put(snapshot)
	var mdb atomic.Pointer[modeldb.ModelDB]
	mdb.Store(BuildModelDB(nil, store))

	limit := 1.0
	orgCfg := &tenant.OrgConfig{
		Meta:          &tenant.ConfigMeta{Version: 1},
		ManagedModels: &tenant.ManagedModelsConfig{Enabled: true},
		Budgets: &tenant.BudgetsConfig{
			Enabled:              true,
			AdmissionCapsEnabled: true,
			PolicyRevision:       1,
			NoMaxTokens:          "clamp",
			KeyIDs: map[string]*tenant.AdmissionCapConfig{
				"key-strict": {Limit: &limit, Period: "daily", ActivatedAt: "2026-10-27T00:00:00Z"},
			},
		},
	}
	tenants := tenant.NewStore()
	tenants.Set("org-vc", orgCfg)
	ledger := creditsplugin.NewOrgLedger(nil)
	if _, err := ledger.Grant(context.Background(), "org-vc", billing.GrantPush{GrantedTotalMicros: 5_000_000, Version: 1}); err != nil {
		t.Fatal(err)
	}
	keyStore := auth.NewKeyStore(cfg.Auth)
	cost := costplugin.New(true, mdb.Load, tenants, nil)
	cost.SetManagedMarkup(0)
	credits := creditsplugin.New(true, keyStore)
	credits.SetOrgLedger(ledger, true)
	bp := budgetplugin.New(budget.NewTracker(config.BudgetsConfig{}), budgetplugin.NewPricingLookup(nil), true, tenants)
	srv := New(cfg, "", registry, pipeline.NewEngine(cost, bp, credits), keyStore, nil, nil, nil, &mdb, tenants, nil)
	releaseTestServer(t, srv)
	srv.EnableManaged(ManagedSettings{Catalog: store, Ledger: ledger, MarkupPercent: 0, RequireCredits: true})
	h := srv.handlers
	deps := *h.Deps()
	deps.Prices = store.PriceLookup(deps.Prices)
	h.SetInjectedDeps(deps)
	srv.ready.Store(true)

	vcProv, ok := registry.GetProvider("vercel-managed")
	if !ok {
		t.Fatal("missing vercel-managed provider")
	}

	// Arm a real strict Admission snapshot (strict == true in callChat).
	adm, apiErr := budgetplugin.ResolveAdmission(
		auth.Identity{OrgID: "org-vc", KeyID: "key-strict"},
		orgCfg,
		time.Now().Add(time.Minute),
	)
	if apiErr != nil || adm == nil {
		t.Fatalf("ResolveAdmission = (%v, %v)", adm, apiErr)
	}
	maxTok := 64
	req := &models.ChatCompletionRequest{
		Model:     "openai/gpt-4o",
		MaxTokens: &maxTok,
		Messages:  []models.Message{{Role: "user", Content: json.RawMessage(`"hello"`)}},
	}
	rc := models.AcquireRequestContext()
	defer rc.Release()
	rc.EndpointType = "chat"
	rc.Provider = "vercel-managed"
	rc.Model = "openai/gpt-4o"
	rc.Metadata["org_id"] = "org-vc"
	rc.Metadata["auth_key_id"] = "key-strict"
	rc.Metadata["billing_mode"] = billingManaged
	rc.Routing.Effective = models.EffectiveDataPolicy{DataCollection: "deny"}
	rc.Billing.EndpointSet = []models.EndpointRef{{
		ID:    "ep-vc",
		Price: models.PriceCard{Source: models.PriceSourceCatalog, Prompt: 2.5e-6, Completion: 10e-6},
	}}
	rc.Request = req
	budgetplugin.BindAdmission(rc, adm)
	if qErr := budgetplugin.QualifyCapChat(rc, h.Deps().Prices, 0, 256); qErr != nil {
		t.Fatalf("QualifyCapChat: %v", qErr)
	}

	// Attempt 1 runs strict pre-check + managed rewrite + forwarded check, leaving the
	// exact server-owned providerOptions pin and UpstreamUser on rc.
	_, _ = h.callChat(context.Background(), rc, vcProv, "vercel-managed", models.AttemptPrimary, nil)
	if !openai.HasVercelRouting(rc.Request) || rc.Billing.UpstreamUser == "" {
		t.Fatalf("expected attempt 1 rewrite to pin providerOptions and UpstreamUser (extra=%+v user=%q)", rc.Request.Extra, rc.Billing.UpstreamUser)
	}

	// Simulate an upstream 503 from attempt 1 reaching a strict-cap retry (attempt 2):
	// callChat must clear only the exact server-owned pin before RecheckCapChat so
	// startAttempt refuses the extra attempt via SkipHop(err503, ReasonAttemptBudget)
	// and preserves the upstream 503 instead of masking it as call_cap_unenforceable.
	err503 := &models.APIError{
		Status:         http.StatusServiceUnavailable,
		Type:           models.ErrTypeUpstream,
		Code:           "server_error",
		Message:        "upstream overloaded",
		ProviderStatus: http.StatusServiceUnavailable,
		UpstreamStatus: http.StatusServiceUnavailable,
		Provider:       "vercel-managed",
	}
	_, err2 := h.callChat(context.Background(), rc, vcProv, "vercel-managed", models.AttemptRetry, err503)
	if err2 == nil {
		t.Fatal("expected attempt 2 to return preserved upstream error")
	}
	if strings.Contains(err2.Error(), "call_cap_unenforceable") {
		t.Fatalf("retry masked upstream 503 with call_cap_unenforceable: %v", err2)
	}
	if calls.Load() != 0 {
		t.Fatalf("extra strict retry must not hit upstream, got %d calls", calls.Load())
	}
	// Customer-facing attribution on err2 must white-label "vercel-managed" -> "future_agi".
	clientErr := providerFailure(rc, err2).(*models.APIError)
	if strings.Contains(strings.ToLower(clientErr.Message), "vercel") {
		t.Fatalf("attributed 503 leaked vendor name: %q", clientErr.Message)
	}
	if meta, _ := clientErr.Metadata.(map[string]any); meta["provider"] != "future_agi" {
		t.Fatalf("attributed 503 metadata.provider = %v, want future_agi", meta["provider"])
	}

	// Attempt 1 (prev == nil) with pre-existing providerOptions must STILL be refused.
	_, errPre := h.callChat(context.Background(), rc, vcProv, "vercel-managed", models.AttemptPrimary, nil)
	if errPre == nil || !strings.Contains(errPre.Error(), "call_cap_unenforceable") {
		t.Fatalf("attempt 1 with pre-existing providerOptions = %v, want call_cap_unenforceable", errPre)
	}

	// Arbitrary plugin-added providerOptions on retry must STILL be refused as call_cap_unenforceable.
	rc.Request.Extra["providerOptions"] = json.RawMessage(`{"gateway":{"disallowPromptTraining":true,"caching":"auto"}}`)
	_, err3 := h.callChat(context.Background(), rc, vcProv, "vercel-managed", models.AttemptRetry, err503)
	if err3 == nil || !strings.Contains(err3.Error(), "call_cap_unenforceable") {
		t.Fatalf("arbitrary providerOptions on retry = %v, want call_cap_unenforceable", err3)
	}
}

func TestVercelNativeResponsesOrgPolicyFailsClosed(t *testing.T) {
	g := newVercelMoneyGateway(t, 5_000_000, nil)
	allEndpoints := true
	org := &tenant.OrgConfig{
		ManagedModels: &tenant.ManagedModelsConfig{Enabled: true},
		Routing: &tenant.RoutingConfig{
			ProviderRulesAllEndpoints: &allEndpoints,
			DataPolicy:                &tenant.DataPolicyConfig{DataCollection: "deny"},
		},
	}
	g.tenants.Set("org-vc", org)
	vcProv, ok := g.srv.handlers.registry.GetProvider("vercel")
	if !ok {
		t.Fatal("missing vercel provider")
	}

	// Native /v1/responses has rc.Request == nil and does not run rewriteUpstreamRouting;
	// orgPolicyRefusal must fail closed rather than admitting without a wire pin.
	rc := models.AcquireRequestContext()
	defer rc.Release()
	rc.EndpointType = "responses"
	rc.Provider = "vercel"
	rc.Model = "openai/gpt-4o"
	rc.Metadata["org_id"] = "org-vc"
	rc.Metadata["billing_mode"] = billingManaged
	rc.Request = nil

	apiErr := g.srv.handlers.orgPolicyRefusal(rc, org, "vercel", "openai/gpt-4o", vcProv)
	if apiErr == nil || apiErr.Status != http.StatusForbidden {
		t.Fatalf("native /v1/responses orgPolicyRefusal = %v, want 403 data_policy_collection fail-closed", apiErr)
	}
	if apiErr.Code != "model_not_permitted" || !strings.Contains(apiErr.Message, "denies data collection") {
		t.Fatalf("native /v1/responses orgPolicyRefusal = %+v, want model_not_permitted denying data collection", apiErr)
	}

	// Canonical /v1/responses sets rc.Request != nil and runs rewriteUpstreamRouting; it stays allowed.
	rc.Request = &models.ChatCompletionRequest{
		Model:          "openai/gpt-4o",
		TranslatedFrom: "responses",
		Messages:       []models.Message{{Role: "user", Content: json.RawMessage(`"hi"`)}},
	}
	if apiErr := g.srv.handlers.orgPolicyRefusal(rc, org, "vercel", "openai/gpt-4o", vcProv); apiErr != nil {
		t.Fatalf("canonical /v1/responses orgPolicyRefusal = %v, want nil", apiErr)
	}
}

func TestVercelStreamingFailoverFromOpenRouterPinsVercel(t *testing.T) {
	off := false
	cfg := config.DefaultConfig()
	cfg.Providers["openrouter"] = config.ProviderConfig{
		Type: "openrouter", BaseURL: "https://openrouter.ai/api/v1", APIFormat: "openai",
		APIKey: "or-test-key", Managed: true, AutoDiscover: &off,
	}
	cfg.Providers["vercel"] = config.ProviderConfig{
		Type: "vercel", BaseURL: "https://ai-gateway.vercel.sh/v1", APIFormat: "openai",
		APIKey: "vc-test-key", Managed: true, AutoDiscover: &off,
	}
	reg, err := providers.NewRegistry(cfg)
	if err != nil {
		t.Fatal(err)
	}
	vcProv, ok := reg.GetProvider("vercel")
	if !ok {
		t.Fatal("missing vercel provider")
	}
	h := &Handlers{registry: reg}

	// Simulate routed_stream.go failover where rc.Provider still holds "openrouter"
	// while the hop dispatches to callProvider=vcProv.
	rc := models.AcquireRequestContext()
	defer rc.Release()
	rc.Provider = "openrouter"
	rc.Metadata["org_id"] = "org-vc"
	rc.Metadata["billing_mode"] = billingManaged
	rc.Routing.Effective = models.EffectiveDataPolicy{DataCollection: "deny"}
	rc.Billing.EndpointSet = []models.EndpointRef{{ID: "ep1", UpstreamProvider: "OpenAI"}}
	req := &models.ChatCompletionRequest{
		Model:    "openai/gpt-4o",
		Messages: []models.Message{{Role: "user", Content: json.RawMessage(`"hi"`)}},
	}
	rc.Request = req

	h.rewriteUpstreamRouting(rc, vcProv, req)
	const wantPin = `{"gateway":{"disallowPromptTraining":true}}`
	if got := string(req.Extra["providerOptions"]); got != wantPin {
		t.Fatalf("streaming failover to Vercel providerOptions = %q, want %q (Extra=%+v)", got, wantPin, req.Extra)
	}
	if _, leakedOR := req.Extra["provider"]; leakedOR {
		t.Fatalf("streaming failover to Vercel leaked OpenRouter provider object: %+v", req.Extra)
	}
}

func TestCloneMirrorChatRequestClearsProviderOptions(t *testing.T) {
	req := &models.ChatCompletionRequest{
		Model:    "openai/gpt-4o",
		Messages: []models.Message{{Role: "user", Content: json.RawMessage(`"hello"`)}},
		Extra:    map[string]json.RawMessage{"temperature_hint": json.RawMessage(`1`)},
	}
	openai.PinManagedVercel(req, models.EffectiveDataPolicy{DataCollection: "deny"})
	if !openai.HasVercelRouting(req) {
		t.Fatal("expected providerOptions on original request")
	}
	cloned := cloneMirrorChatRequest(req)
	if openai.HasVercelRouting(&cloned) {
		t.Fatalf("cloneMirrorChatRequest retained providerOptions: %+v", cloned.Extra)
	}
	if string(cloned.Extra["temperature_hint"]) != "1" {
		t.Fatalf("cloneMirrorChatRequest dropped unrelated Extra key: %+v", cloned.Extra)
	}
	if !openai.HasVercelRouting(req) {
		t.Fatal("cloneMirrorChatRequest mutated original request Extra")
	}
}

type stubTargetIDProvider struct {
	providers.Provider
	id string
}

func (s stubTargetIDProvider) ID() string { return s.id }

func TestRoutingTargetIDStripsOrgAndPoolSuffixes(t *testing.T) {
	rc := &models.RequestContext{Provider: "openrouter", Metadata: map[string]string{"org_id": "org-r"}}
	cases := []struct {
		name string
		p    providers.Provider
		want string
	}{
		{"byok_org_instance", stubTargetIDProvider{id: "openrouter_org_org-r"}, "openrouter"},
		{"pooled_org_instance", stubTargetIDProvider{id: "openrouter_org_org-r:pool:acct1:0123456789abcdef"}, "openrouter"},
		{"failover_vercel_hop", stubTargetIDProvider{id: "vercel"}, "vercel"},
		{"nil_provider_falls_back_to_rc", nil, "openrouter"},
	}
	for _, tc := range cases {
		if got := routingTargetID(rc, tc.p); got != tc.want {
			t.Errorf("%s: routingTargetID = %q, want %q", tc.name, got, tc.want)
		}
	}
}
