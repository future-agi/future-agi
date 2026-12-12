package server

import (
	"bytes"
	"context"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/auth"
	"github.com/futureagi/agentcc-gateway/internal/billing"
	"github.com/futureagi/agentcc-gateway/internal/catalog"
	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/modeldb"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
	costplugin "github.com/futureagi/agentcc-gateway/internal/plugins/cost"
	creditsplugin "github.com/futureagi/agentcc-gateway/internal/plugins/credits"
	"github.com/futureagi/agentcc-gateway/internal/providers"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

func TestVercelRefusalVoidsHoldOnce(t *testing.T) {
	for _, status := range []int{http.StatusUnauthorized, http.StatusPaymentRequired, http.StatusForbidden} {
		t.Run(http.StatusText(status), func(t *testing.T) {
			var mu sync.Mutex
			var lastBody map[string]json.RawMessage
			var calls atomic.Int32

			up := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				if !strings.HasSuffix(r.URL.Path, "/chat/completions") {
					w.WriteHeader(http.StatusOK)
					return
				}
				calls.Add(1)
				var raw map[string]json.RawMessage
				_ = json.NewDecoder(r.Body).Decode(&raw)
				mu.Lock()
				lastBody = raw
				mu.Unlock()
				w.Header().Set("Content-Type", "application/json")
				w.WriteHeader(status)
				w.Write([]byte(`{"error":{"message":"vercel account refused","type":"payment_required"}}`))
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
				BaseURL:       up.URL,
				APIKey:        "synthetic-vercel-key",
				APIFormat:     "openai",
				Type:          "vercel",
				CatalogSource: catalog.SourceVercel,
				Managed:       true,
				Priority:      1,
				AutoDiscover:  &off,
			}

			registry, err := providers.NewRegistry(cfg)
			if err != nil {
				t.Fatalf("NewRegistry: %v", err)
			}
			store := catalog.NewStore()
			store.Put(&catalog.Snapshot{
				ProviderID:    "vercel",
				Source:        catalog.OriginBundled,
				CatalogSource: catalog.SourceVercel,
				FetchedAt:     time.Now(),
				Models: map[string]*catalog.Model{
					"openai/gpt-4o": {
						ID:            "openai/gpt-4o",
						ContextLength: 128000,
						Prices:        catalog.Prices{Prompt: 2.5e-6, Completion: 10e-6},
						Endpoints: []catalog.Endpoint{{
							ID:               catalog.EndpointID(catalog.SourceVercel, catalog.SourceVercel, "openai/gpt-4o"),
							Source:           catalog.SourceVercel,
							UpstreamProvider: catalog.SourceVercel,
							Tag:              catalog.SourceVercel,
							Prices:           catalog.Prices{Prompt: 2.5e-6, Completion: 10e-6},
							DataCollection:   catalog.DataCollectionUnknown,
						}},
					},
				},
			})

			var mdb atomic.Pointer[modeldb.ModelDB]
			mdb.Store(BuildModelDB(nil, store))
			tenants := tenant.NewStore()
			tenants.Set("org-vc", &tenant.OrgConfig{
				ManagedModels: &tenant.ManagedModelsConfig{Enabled: true, AllowDataCollection: true},
			})
			keyStore := auth.NewKeyStore(cfg.Auth)
			ledger := creditsplugin.NewOrgLedger(nil)
			const initialMicros int64 = 5_000_000 // $5.00
			if _, err := ledger.Grant(context.Background(), "org-vc", billing.GrantPush{
				GrantedTotalMicros: initialMicros,
				Version:            1,
			}); err != nil {
				t.Fatalf("Grant: %v", err)
			}

			cost := costplugin.New(true, mdb.Load, tenants, nil)
			cost.SetManagedMarkup(0)
			credits := creditsplugin.New(true, keyStore)
			credits.SetOrgLedger(ledger, true)

			srv := New(cfg, "", registry, pipeline.NewEngine(cost, credits), keyStore, nil, nil, nil, &mdb, tenants, nil)
			t.Cleanup(func() {
				ctx, cancel := context.WithTimeout(context.Background(), 2*time.Second)
				defer cancel()
				_ = srv.Shutdown(ctx)
			})
			srv.EnableManaged(ManagedSettings{
				Catalog:        store,
				Ledger:         ledger,
				MarkupPercent:  0,
				RequireCredits: true,
			})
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

			reqBody := []byte(`{"model":"openai/gpt-4o","messages":[{"role":"user","content":"hello"}],"max_tokens":32}`)
			req := httptest.NewRequest(http.MethodPost, "/v1/chat/completions", bytes.NewReader(reqBody))
			req.Header.Set("Authorization", "Bearer "+managedOrgKey)
			req.Header.Set("Content-Type", "application/json")
			w := httptest.NewRecorder()
			srv.httpServer.Handler.ServeHTTP(w, req)

			if calls.Load() != 1 {
				t.Fatalf("upstream calls = %d, want 1", calls.Load())
			}
			// No OpenRouter-only body fields reach Vercel.
			mu.Lock()
			for _, field := range []string{"provider", "usage", "plugins", "transforms", "route"} {
				if _, present := lastBody[field]; present {
					t.Errorf("OpenRouter field %q leaked into Vercel request body", field)
				}
			}
			mu.Unlock()

			// Client gets fail-closed 503 managed_billing_unavailable with Retry-After.
			if w.Code != http.StatusServiceUnavailable {
				t.Fatalf("HTTP status = %d, want 503; body = %s", w.Code, w.Body.String())
			}
			if w.Header().Get("Retry-After") == "" {
				t.Errorf("missing Retry-After header on 503 response")
			}
			var errResp models.ErrorResponse
			if err := json.Unmarshal(w.Body.Bytes(), &errResp); err != nil {
				t.Fatalf("decode error response: %v (%s)", err, w.Body.String())
			}
			if errResp.Error.Code != "managed_billing_unavailable" {
				t.Errorf("error.code = %q, want managed_billing_unavailable (body: %s)", errResp.Error.Code, w.Body.String())
			}

			// Hold was VOIDed once: zero debited, zero still held.
			acct, err := ledger.Account(context.Background(), "org-vc")
			if err != nil {
				t.Fatalf("Account: %v", err)
			}
			if acct.HeldMicros != 0 {
				t.Errorf("HeldMicros = %d, want 0 (hold must be voided)", acct.HeldMicros)
			}
			if acct.SpentMicros != 0 {
				t.Errorf("SpentMicros = %d, want 0 (refusal must not debit)", acct.SpentMicros)
			}
			if acct.AvailableMicros() != initialMicros {
				t.Errorf("AvailableMicros = %d, want %d", acct.AvailableMicros(), initialMicros)
			}

			// Exactly one void settlement record exists in the outbox (zero settlements).
			outbox := ledger.Ledger().(*billing.MemoryLedger).Outbox("org-vc")
			if len(outbox) != 1 {
				t.Fatalf("outbox records = %d, want exactly 1 void record (%+v)", len(outbox), outbox)
			}
			if outbox[0]["kind"] != "void" {
				t.Errorf("outbox[0].kind = %q, want void (%+v)", outbox[0]["kind"], outbox[0])
			}

			// Replaying Void with the same request ID is a no-op (idempotency).
			reqID := outbox[0]["request_id"]
			replay, err := ledger.Void(context.Background(), "org-vc", reqID, billing.Settlement{RequestID: reqID, OrgID: "org-vc"})
			if err != nil {
				t.Fatalf("Void replay: %v", err)
			}
			if replay.Applied {
				t.Errorf("Void replay was applied twice; expected idempotent no-op")
			}
			if after := ledger.Ledger().(*billing.MemoryLedger).Outbox("org-vc"); len(after) != 1 {
				t.Errorf("Void replay wrote extra outbox record: %d", len(after))
			}
		})
	}
}
