package server

import (
	"bytes"
	"context"
	"fmt"
	"io"
	"net/http"
	"net/http/httptest"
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
	costplugin "github.com/futureagi/agentcc-gateway/internal/plugins/cost"
	creditsplugin "github.com/futureagi/agentcc-gateway/internal/plugins/credits"
	"github.com/futureagi/agentcc-gateway/internal/providers"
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
	http    http.Handler
	ledger  *creditsplugin.OrgLedger
	tenants *tenant.Store
	calls   atomic.Int32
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
	req := httptest.NewRequest(http.MethodPost, "/v1/chat/completions", bytes.NewReader([]byte(vercelMoneyBody)))
	req.Header.Set("Authorization", "Bearer "+managedOrgKey)
	req.Header.Set("Content-Type", "application/json")
	w := httptest.NewRecorder()
	g.http.ServeHTTP(w, req)
	return w
}

// newVercelMoneyGateway serves the bundled Vercel catalogue at no markup, from
// a stub upstream that runs before each answer, to an org granted micros.
func newVercelMoneyGateway(t *testing.T, granted int64, before func(*vercelMoneyGateway)) *vercelMoneyGateway {
	t.Helper()
	g := &vercelMoneyGateway{ledger: creditsplugin.NewOrgLedger(nil)}
	up := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		io.Copy(io.Discard, r.Body)
		w.Header().Set("Content-Type", "application/json")
		if r.Method != http.MethodPost {
			return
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
	srv := New(cfg, "", registry, pipeline.NewEngine(cost, credits), keyStore, nil, nil, nil, &mdb, tenants, nil)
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

// Vercel states no data policy, so an organization gets its models only after
// it has allowed data collection.
func TestVercelCallNeedsDataCollectionAllowed(t *testing.T) {
	g := newVercelMoneyGateway(t, 5_000_000, nil)
	g.tenants.Set("org-vc", &tenant.OrgConfig{ManagedModels: &tenant.ManagedModelsConfig{Enabled: true}})

	w := g.call(t)

	if account := g.account(t); w.Code == http.StatusOK || g.calls.Load() != 0 || account.SpentMicros != 0 || account.HeldMicros != 0 {
		t.Fatalf("status %d, %d upstream calls, account %+v; want a refusal that costs nothing", w.Code, g.calls.Load(), account)
	}
	t.Logf("refused with %d: %s", w.Code, w.Body.String())
}
