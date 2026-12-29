package server

import (
	"context"
	"encoding/json"
	"fmt"
	"math"
	"net/http"
	"net/http/httptest"
	"strconv"
	"strings"
	"sync/atomic"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/modeldb"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/plugins/cost"
	"github.com/futureagi/agentcc-gateway/internal/providers"
	"github.com/futureagi/agentcc-gateway/internal/providers/gemini"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

const (
	geminiAPIBase = "https://generativelanguage.googleapis.com"
	vertexAPIBase = "https://us-central1-aiplatform.googleapis.com/v1/projects/p/locations/us-central1/publishers/google"
)

// Every reader of a Gemini 2.5 Pro price (settlement, hold, cap, admission,
// auto routing, model list; failover reads as hold does) answers the price of where the
// connection goes. A lookup by id is given no org, so for an org's own
// connection whose id does not say where it goes, hold, cap and auto routing
// still read by the id (byID).
func TestGemini25ProEveryReaderGivesTheSettledPrice(t *testing.T) {
	const gemini25, vertex = 0.1575, 0.135 // 100k tokens in, 1k out
	db := modeldb.New(modeldb.BundledModels, nil)
	var ptr atomic.Pointer[modeldb.ModelDB]
	ptr.Store(db)

	for _, c := range []struct {
		id, format, base string
		settled, byID    float64 // byID: what an org's own connection is held at
	}{
		{"google", "gemini", geminiAPIBase, gemini25, gemini25},
		{"gemini", "gemini", geminiAPIBase, gemini25, gemini25},
		{"my-gemini", "gemini", geminiAPIBase, gemini25, vertex},
		{"vertex", "gemini", vertexAPIBase, vertex, vertex},
		{"vertex_ai_global", "gemini", vertexAPIBase, vertex, vertex},
		{"my-vertex", "gemini", vertexAPIBase, vertex, vertex},
		{"google", "gemini", vertexAPIBase, vertex, gemini25},
		{"gemini", "gemini", vertexAPIBase, vertex, gemini25},
		{"my-proxy", "openai", "https://proxy.example", vertex, vertex},
	} {
		table := ""
		if c.format == "gemini" {
			table = gemini.PriceTableNameFor(c.base)
		}
		for _, configured := range []bool{true, false} {
			t.Run(fmt.Sprintf("%s table=%q configured=%v", c.id, table, configured), func(t *testing.T) {
				h := geminiReaderHandlers(t, &ptr, c.id, c.format, c.base, configured)
				if got := h.priceTableName("org", c.id); got != table {
					t.Fatalf("price table %q, want %q", got, table)
				}
				// A gateway with the provider in its config knows its table.
				// (An OpenAI-format provider states none.)
				held := c.settled
				if !configured {
					held = c.byID
				}
				listed := map[string]bool{}
				for _, got := range geminiReaderPrices(t, h, db, c.id, "gemini-2.5-pro", configured) {
					want := c.settled
					if got.byIDOnly {
						want = held
					}
					listed[got.reader] = true
					if math.Abs(got.usd-want) > 1e-9 || math.IsNaN(got.usd) {
						t.Errorf("%s: $%.6f, want $%.6f", got.reader, got.usd, want)
					}
				}
				// A list shows the price of each connection, but for Vertex AI's
				// "google/" entry, which has none to show on a Vertex table.
				lists := []string{"model list"}
				if configured && c.format == "gemini" {
					lists = append(lists, "unscoped list", "single model")
				}
				for _, list := range lists {
					if want := !(c.id == "google" && table == "vertex_ai"); listed[list] != want {
						t.Errorf("%s has a price: %v, want %v", list, listed[list], want)
					}
				}
			})
		}
	}
}

func geminiReaderHandlers(t *testing.T, ptr *atomic.Pointer[modeldb.ModelDB], id, format, base string, configured bool) *Handlers {
	t.Helper()
	provider := config.ProviderConfig{APIKey: "k", BaseURL: base, APIFormat: format}
	registry, err := providers.NewRegistry(&config.Config{})
	if err != nil {
		t.Fatal(err)
	}
	if configured && format == "gemini" {
		p, err := gemini.New(id, provider)
		if err != nil {
			t.Fatal(err)
		}
		registry.RegisterProvider(id, p, []string{"gemini-2.5-pro"})
	}
	store := tenant.NewStore()
	if err := store.Set("org", &tenant.OrgConfig{Providers: map[string]*tenant.ProviderConfig{
		id: {Enabled: true, APIKey: "k", APIFormat: format, BaseURL: base, Models: []string{"gemini-2.5-pro"}},
	}}); err != nil {
		t.Fatal(err)
	}
	return &Handlers{
		modelDB:          ptr,
		registry:         registry,
		tenantStore:      store,
		orgProviderCache: providers.NewOrgProviderCache(map[string]config.ProviderConfig{id: provider}, false),
	}
}

type geminiReaderPrice struct {
	reader   string
	byIDOnly bool // the reader is given the provider's id and no org
	usd      float64
}

// geminiReaderPrices is what each reader says 100k tokens in and 1k out cost on
// the connection. Managed calls use the gateway's own credentials, so they are
// read only for a provider in its config.
func geminiReaderPrices(t *testing.T, h *Handlers, db *modeldb.ModelDB, id, model string, configured bool) []geminiReaderPrice {
	t.Helper()
	const in, out = 100_000, 1_000
	p := cost.New(true, func() *modeldb.ModelDB { return db }, nil, nil)
	p.SetPriceTables(h.priceTableName)
	request := func(managed bool) *models.RequestContext {
		rc := &models.RequestContext{
			Model: model, Provider: id, StartTime: time.Now(),
			Response: &models.ChatCompletionResponse{Usage: models.MeasuredUsage(in, out)},
			Metadata: map[string]string{tenant.MetadataKeyOrgID: "org"},
			Timings:  map[string]time.Duration{},
		}
		if managed {
			rc.Metadata["billing_mode"] = billingManaged
		}
		return rc
	}
	var prices []geminiReaderPrice
	card := func(reader string, byIDOnly bool, c models.PriceCard, ok bool) {
		usd := c.Prompt*in + c.Completion*out
		if !ok {
			usd = math.NaN()
		}
		prices = append(prices, geminiReaderPrice{reader, byIDOnly, usd})
	}
	credentials := []bool{false}
	if configured {
		credentials = append(credentials, true)
	}
	for _, managed := range credentials {
		rc := request(managed)
		if managed {
			rc.AddAttempt(models.Attempt{Provider: id, Model: model, CredentialType: models.CredentialManaged, Kind: models.AttemptPrimary, Outcome: models.OutcomeSuccess, PromptTokens: in, CompletionTokens: out})
		}
		p.ProcessResponse(context.Background(), rc)
		usd, err := strconv.ParseFloat(rc.Metadata["cost"], 64)
		if err != nil {
			usd = math.NaN()
		}
		prices = append(prices, geminiReaderPrice{fmt.Sprintf("settled managed=%v", managed), false, usd})
		got, ok := h.capPrices(request(managed))(id, model, "")
		card(fmt.Sprintf("cap managed=%v", managed), true, got, ok)
	}
	hold, ok := h.Deps().Prices(id, model, "")
	card("hold and failover", true, hold, ok)
	hold, ok = h.OwnKeyHoldPrice(id, model, "")
	card("own-key hold", true, hold, ok)
	if info := h.modelInfoFor(nil, id, model); info != nil {
		prices = append(prices, geminiReaderPrice{"auto routing", true, info.Pricing.InputPerToken*in + info.Pricing.OutputPerToken*out})
	}
	admitted := p.AdmissionPrice(request(false), models.AttemptPrimary, id, model)
	card("admission", false, admitted.Card, admitted.Basis == cost.PerToken)
	listed := func(reader string, m models.EnrichedModelObject) {
		if strings.HasSuffix(m.ID, model) && m.OwnedBy == id && m.Pricing != nil {
			prices = append(prices, geminiReaderPrice{reader, false, m.Pricing.InputPerMTokens*in/1e6 + m.Pricing.OutputPerMTokens*out/1e6})
		}
	}
	for _, m := range h.orgModelObjectsForID("org", nil, h.tenantStore.Get("org")) {
		listed("model list", m)
	}
	// The list and the single model of a key that is not scoped to an org show
	// the gateway's own providers.
	if configured {
		for _, m := range h.unscopedModelObjects(httptest.NewRequest(http.MethodGet, "/v1/models", nil)) {
			listed("unscoped list", m)
		}
		r := httptest.NewRequest(http.MethodGet, "/v1/models?model="+model, nil)
		w := httptest.NewRecorder()
		h.GetModel(w, r)
		var m models.EnrichedModelObject
		if w.Code == http.StatusOK && json.Unmarshal(w.Body.Bytes(), &m) == nil {
			listed("single model", m)
		}
	}
	return prices
}
