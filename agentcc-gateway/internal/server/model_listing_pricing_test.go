package server

import (
	"encoding/json"
	"math"
	"net/http"
	"net/http/httptest"
	"reflect"
	"sync/atomic"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/modeldb"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
	"github.com/futureagi/agentcc-gateway/internal/providers"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

// The price table keys Perplexity's models under the provider
// ("perplexity/sonar"), and the provider lists them bare ("sonar"). The model
// listings must show that entry, as the cost plugin prices the request.
const deprecatedSonar = "llama-3.1-sonar-small-128k-online" // perplexity/… has a deprecation_date

func createPerplexityTestServer(t *testing.T, mockURL string) *Server {
	t.Helper()
	cfg := config.DefaultConfig()
	cfg.Providers["openai"] = config.ProviderConfig{BaseURL: mockURL, APIFormat: "openai", Models: []string{"gpt-4o"}}
	cfg.Providers["perplexity"] = config.ProviderConfig{BaseURL: mockURL, APIFormat: "openai", Models: []string{"sonar", deprecatedSonar}}
	registry, err := providers.NewRegistry(cfg)
	if err != nil {
		t.Fatalf("creating registry: %v", err)
	}
	srv := New(cfg, "", registry, pipeline.NewEngine(), nil, nil, nil, nil, testModelDBPtr(), nil, nil)
	srv.ready.Store(true)
	return srv
}

func getJSON(t *testing.T, srv *Server, path string, out any) {
	t.Helper()
	w := httptest.NewRecorder()
	srv.httpServer.Handler.ServeHTTP(w, httptest.NewRequest(http.MethodGet, path, nil))
	if w.Code != http.StatusOK {
		t.Fatalf("GET %s: status = %d, want 200", path, w.Code)
	}
	if err := json.Unmarshal(w.Body.Bytes(), out); err != nil {
		t.Fatalf("GET %s: parsing response: %v", path, err)
	}
}

// checkListedFacts checks what a listing shows for sonar, the deprecated
// sonar model and gpt-4o, which the table keys bare and must stay as it was.
func checkListedFacts(t *testing.T, srv *Server, got map[string]models.EnrichedModelObject) {
	t.Helper()
	if p := got["sonar"].Pricing; p == nil || math.Abs(p.InputPerMTokens-1) > 1e-9 || math.Abs(p.OutputPerMTokens-1) > 1e-9 {
		t.Errorf("sonar pricing = %+v, want perplexity/sonar's $1 per M in and out", p)
	}
	if !got[deprecatedSonar].Deprecated {
		t.Errorf("%s is not shown deprecated", deprecatedSonar)
	}
	want, _ := srv.handlers.ModelDB().GetPricing("gpt-4o")
	if p := got["gpt-4o"].Pricing; p == nil || p.InputPerMTokens != want.InputPerMTok() || p.OutputPerMTokens != want.OutputPerMTok() {
		t.Errorf("gpt-4o pricing = %+v, want the table's %+v", p, want)
	}
}

func TestListModels_ProviderKeyedModelShowsItsEntry(t *testing.T) {
	mock := startMockOpenAI(t)
	defer mock.Close()
	srv := createPerplexityTestServer(t, mock.URL)

	var resp models.EnrichedModelListResponse
	getJSON(t, srv, "/v1/models", &resp)

	got := map[string]models.EnrichedModelObject{}
	for _, m := range resp.Data {
		got[m.ID] = m
	}
	checkListedFacts(t, srv, got)
}

func TestListModels_DeclaredFreeReadRate(t *testing.T) {
	mock := startMockOpenAI(t)
	defer mock.Close()
	cfg := config.DefaultConfig()
	cfg.Providers["openai"] = config.ProviderConfig{BaseURL: mock.URL, APIFormat: "openai", Models: []string{"coralbricks/glm-5.3-fast", "no-read-price"}}
	registry, err := providers.NewRegistry(cfg)
	if err != nil {
		t.Fatal(err)
	}
	input := 1e-6
	db := testModelDBPtr()
	db.Store(modeldb.New(modeldb.BundledModels, map[string]modeldb.ModelOverride{"no-read-price": {Pricing: &modeldb.PricingOverride{InputPerToken: &input}}}))
	srv := New(cfg, "", registry, pipeline.NewEngine(), nil, nil, nil, nil, db, nil, nil)
	srv.ready.Store(true)
	var resp struct {
		Data []struct {
			ID      string
			Pricing map[string]json.RawMessage
		}
	}
	getJSON(t, srv, "/v1/models", &resp)
	got := map[string]string{}
	for _, m := range resp.Data {
		if m.Pricing != nil {
			got[m.ID] = string(m.Pricing["cached_input_per_m_tokens"])
		}
	}
	if missing, listed := got["no-read-price"]; !listed || missing != "" || got["coralbricks/glm-5.3-fast"] != "0" {
		t.Fatalf("listed cache rates = %v", got)
	}
}

func TestGetModel_ProviderKeyedModelShowsItsEntry(t *testing.T) {
	mock := startMockOpenAI(t)
	defer mock.Close()
	srv := createPerplexityTestServer(t, mock.URL)

	got := map[string]models.EnrichedModelObject{}
	for _, id := range []string{"sonar", deprecatedSonar, "gpt-4o"} {
		var m models.EnrichedModelObject
		getJSON(t, srv, "/v1/models/"+id, &m)
		got[id] = m
	}
	checkListedFacts(t, srv, got)
}

// An org's Gemini provider of any name shows gemini-4-argon's price, which the
// table keys only as "gemini/…" and "vertex_ai/…", from the org's config: the
// listing is the same before the org's first request builds the provider and
// after it.
func TestListModels_OrgProviderPriceStableAcrossFirstRequest(t *testing.T) {
	const orgKey = "sk-agentcc-org-gemini"
	cfg := config.DefaultConfig()
	cfg.Auth.Enabled = true
	cfg.Auth.Keys = []config.AuthKeyConfig{{Name: "org-user", Key: orgKey, Owner: "user", KeyType: "byok", Metadata: map[string]string{"org_id": "org-1"}}}
	registry, err := providers.NewRegistry(cfg)
	if err != nil {
		t.Fatalf("creating registry: %v", err)
	}
	// The IP literal passes the base URL check without a lookup; nothing is sent to it.
	pc := &tenant.ProviderConfig{APIKey: "org-key", Enabled: true, BaseURL: "https://8.8.8.8", APIFormat: "gemini", Models: []string{"deep-research-max-preview-04-2026"}}
	store := tenant.NewStore()
	store.Set("org-1", &tenant.OrgConfig{Providers: map[string]*tenant.ProviderConfig{"team-gemini": pc}})
	db := testModelDBPtr()
	srv := New(cfg, "", registry, pipeline.NewEngine(), nil, nil, nil, nil, db, store, nil)
	srv.ready.Store(true)

	if _, ok := db.Load().Get("deep-research-max-preview-04-2026"); ok {
		t.Fatal("the table now lists deep-research-max-preview-04-2026 bare; pick a model it lists only under a provider")
	}
	entry, ok := db.Load().Get("gemini/deep-research-max-preview-04-2026")
	if !ok {
		t.Fatal("the table no longer lists gemini/deep-research-max-preview-04-2026")
	}
	argon := func(when string) models.EnrichedModelObject {
		t.Helper()
		req := httptest.NewRequest(http.MethodGet, "/v1/models", nil)
		req.Header.Set("Authorization", "Bearer "+orgKey)
		w := httptest.NewRecorder()
		srv.httpServer.Handler.ServeHTTP(w, req)
		if w.Code != http.StatusOK {
			t.Fatalf("%s: status %d: %s", when, w.Code, w.Body.String())
		}
		var resp models.EnrichedModelListResponse
		if err := json.Unmarshal(w.Body.Bytes(), &resp); err != nil {
			t.Fatalf("%s: parsing response: %v", when, err)
		}
		for _, m := range resp.Data {
			if m.ID == "deep-research-max-preview-04-2026" {
				return m
			}
		}
		t.Fatalf("%s: deep-research-max-preview-04-2026 not listed: %s", when, w.Body.String())
		return models.EnrichedModelObject{}
	}

	before := argon("before the first request")
	if p := before.Pricing; p == nil || math.Abs(p.InputPerMTokens-entry.Pricing.InputPerMTok()) > 1e-9 {
		t.Errorf("before the first request: pricing = %+v, want gemini/deep-research-max-preview-04-2026's %v per M in", p, entry.Pricing.InputPerMTok())
	}
	// What the org's first request through team-gemini does.
	if _, err := srv.OrgProviderCache.GetOrCreateWithTenantConfig("org-1", "team-gemini", pc.APIKey, pc); err != nil {
		t.Fatalf("creating org provider: %v", err)
	}
	after := argon("after the first request")
	b, _ := json.Marshal(before)
	a, _ := json.Marshal(after)
	if string(b) != string(a) {
		t.Errorf("listing changed after the first request:\nbefore %s\nafter  %s", b, a)
	}
}

// Two enabled org providers list the same model under different price-table
// names. The listing quotes the one inference would route to, which is the
// lowest-sorted provider with credentials, on every call.
func TestListModels_DuplicateOrgModelQuotesTheRoutedProvider(t *testing.T) {
	const orgKey = "sk-agentcc-org-dup"
	for _, tc := range []struct {
		name         string
		alphaKey     string
		wantOwner    string
		wantPriceMTk float64
	}{
		{"both with credentials", "org-key", "alpha", 1},
		{"the first without credentials", "", "zeta", 5},
	} {
		t.Run(tc.name, func(t *testing.T) {
			cfg := config.DefaultConfig()
			cfg.Auth.Enabled = true
			cfg.Auth.Keys = []config.AuthKeyConfig{{Name: "org-user", Key: orgKey, Owner: "user", KeyType: "byok", Metadata: map[string]string{"org_id": "org-1"}}}
			registry, err := providers.NewRegistry(cfg)
			if err != nil {
				t.Fatalf("creating registry: %v", err)
			}
			// IP literals pass the base URL check without a lookup; nothing is sent.
			store := tenant.NewStore()
			store.Set("org-1", &tenant.OrgConfig{Providers: map[string]*tenant.ProviderConfig{
				"alpha": {APIKey: tc.alphaKey, Enabled: true, BaseURL: "https://8.8.8.8", APIFormat: "gemini", Models: []string{"dup-model"}},
				"zeta":  {APIKey: "org-key", Enabled: true, BaseURL: "https://us-central1-aiplatform.googleapis.com", APIFormat: "gemini", Models: []string{"dup-model"}},
			}})
			table := map[string]*modeldb.ModelInfo{
				"gemini/dup-model":    {Provider: "gemini", Mode: modeldb.ModeChat, Pricing: modeldb.PricingInfo{InputPerToken: 1e-6, OutputPerToken: 1e-6}},
				"vertex_ai/dup-model": {Provider: "vertex_ai", Mode: modeldb.ModeChat, Pricing: modeldb.PricingInfo{InputPerToken: 5e-6, OutputPerToken: 5e-6}},
			}
			var db atomic.Pointer[modeldb.ModelDB]
			db.Store(modeldb.New(table, nil))
			srv := New(cfg, "", registry, pipeline.NewEngine(), nil, nil, nil, nil, &db, store, nil)
			srv.ready.Store(true)

			for i := range 100 {
				req := httptest.NewRequest(http.MethodGet, "/v1/models", nil)
				req.Header.Set("Authorization", "Bearer "+orgKey)
				w := httptest.NewRecorder()
				srv.httpServer.Handler.ServeHTTP(w, req)
				if w.Code != http.StatusOK {
					t.Fatalf("call %d: status %d: %s", i, w.Code, w.Body.String())
				}
				var resp models.EnrichedModelListResponse
				if err := json.Unmarshal(w.Body.Bytes(), &resp); err != nil {
					t.Fatalf("call %d: parsing response: %v", i, err)
				}
				var listed []models.EnrichedModelObject
				for _, m := range resp.Data {
					if m.ID == "dup-model" {
						listed = append(listed, m)
					}
				}
				if len(listed) != 1 {
					t.Fatalf("call %d: dup-model listed %d times, want once", i, len(listed))
				}
				got := listed[0]
				if got.OwnedBy != tc.wantOwner || got.Pricing == nil || math.Abs(got.Pricing.InputPerMTokens-tc.wantPriceMTk) > 1e-9 {
					t.Fatalf("call %d: owned_by %q pricing %+v, want %q at $%v per M in", i, got.OwnedBy, got.Pricing, tc.wantOwner, tc.wantPriceMTk)
				}
			}
		})
	}
}

// A provider-prefixed model name goes to the provider it names when that
// provider lists the bare model, whoever else lists the whole name (Perplexity
// lists "anthropic/claude-sonnet-5-5"). The listing gives the entry to that
// same provider, so it quotes the price a request for it is billed.
func TestListModels_PrefixedModelQuotesTheProviderItNames(t *testing.T) {
	const orgKey = "sk-agentcc-org-prefixed"
	cfg := config.DefaultConfig()
	cfg.Auth.Enabled = true
	cfg.Auth.Keys = []config.AuthKeyConfig{{Name: "org-user", Key: orgKey, Owner: "user", KeyType: "byok", Metadata: map[string]string{"org_id": "org-1"}}}
	registry, err := providers.NewRegistry(cfg)
	if err != nil {
		t.Fatalf("creating registry: %v", err)
	}
	// IP literals pass the base URL check without a lookup; nothing is sent to them.
	store := tenant.NewStore()
	store.Set("org-1", &tenant.OrgConfig{Providers: map[string]*tenant.ProviderConfig{
		"anthropic":  {APIKey: "org-key", Enabled: true, BaseURL: "https://8.8.8.8", APIFormat: "anthropic", Models: []string{"claude-sonnet-5-5"}},
		"perplexity": {APIKey: "org-key", Enabled: true, BaseURL: "https://8.8.4.4", APIFormat: "openai", Models: []string{"anthropic/claude-sonnet-5-5"}},
	}})
	db := testModelDBPtr()
	srv := New(cfg, "", registry, pipeline.NewEngine(), nil, nil, nil, nil, db, store, nil)
	srv.ready.Store(true)
	entry, ok := db.Load().Get("claude-sonnet-5-5")
	if !ok {
		t.Fatal("the table no longer lists claude-sonnet-5-5")
	}

	req := httptest.NewRequest(http.MethodGet, "/v1/models", nil)
	req.Header.Set("Authorization", "Bearer "+orgKey)
	w := httptest.NewRecorder()
	srv.httpServer.Handler.ServeHTTP(w, req)
	if w.Code != http.StatusOK {
		t.Fatalf("status %d: %s", w.Code, w.Body.String())
	}
	var resp models.EnrichedModelListResponse
	if err := json.Unmarshal(w.Body.Bytes(), &resp); err != nil {
		t.Fatalf("parsing response: %v", err)
	}
	for _, m := range resp.Data {
		if m.ID != "anthropic/claude-sonnet-5-5" {
			continue
		}
		if m.OwnedBy != "anthropic" {
			t.Errorf("owned_by = %q, want %q, the provider a request for it goes to", m.OwnedBy, "anthropic")
		}
		if p := m.Pricing; p == nil || math.Abs(p.InputPerMTokens-entry.Pricing.InputPerMTok()) > 1e-9 {
			t.Errorf("pricing = %+v, want claude-sonnet-5-5's %v per M in", p, entry.Pricing.InputPerMTok())
		}
		for _, pathID := range []string{m.ID, "anthropic%2Fclaude-sonnet-5-5"} {
			req := httptest.NewRequest(http.MethodGet, "/v1/models/"+pathID, nil)
			req.Header.Set("Authorization", "Bearer "+orgKey)
			w := httptest.NewRecorder()
			srv.httpServer.Handler.ServeHTTP(w, req)
			var detail models.EnrichedModelObject
			if w.Code != http.StatusOK || json.Unmarshal(w.Body.Bytes(), &detail) != nil || !reflect.DeepEqual(detail, m) {
				t.Errorf("detail for %s: status %d body %s, want listed object %+v", pathID, w.Code, w.Body.String(), m)
			}
		}
		return
	}
	t.Fatalf("anthropic/claude-sonnet-5-5 not listed: %s", w.Body.String())
}

func TestListModels_QuoteUsesEligibleInstance(t *testing.T) {
	for _, tc := range []struct {
		keyType, credential, orgProvider string
	}{
		{"internal", "org-key", "google"}, {"internal", "", "google"}, {"byok", "org-key", "google"}, {"byok", "", "google"},
		{"internal", "", "custom"},
	} {
		t.Run(tc.keyType+"/"+tc.orgProvider+"/"+tc.credential, func(t *testing.T) {
			const key = "sk-agentcc-discovery"
			cfg := config.DefaultConfig()
			cfg.Auth.Enabled = true
			cfg.Auth.Keys = []config.AuthKeyConfig{{Name: "discovery", Key: key, KeyType: tc.keyType, Metadata: map[string]string{"org_id": "team"}}}
			cfg.Providers["google"] = config.ProviderConfig{APIFormat: "gemini", BaseURL: "https://generativelanguage.googleapis.com", Models: []string{"explicit", "implicit"}}
			registry, err := providers.NewRegistry(cfg)
			if err != nil {
				t.Fatal(err)
			}
			store := tenant.NewStore()
			store.Set("team", &tenant.OrgConfig{Providers: map[string]*tenant.ProviderConfig{
				tc.orgProvider: {Enabled: true, APIKey: tc.credential, BaseURL: "https://us-central1-aiplatform.googleapis.com", APIFormat: "gemini", Models: []string{"explicit"}},
			}})
			table := make(map[string]*modeldb.ModelInfo)
			for _, model := range []string{"explicit", "implicit"} {
				for provider, rate := range map[string]float64{"gemini": 1e-6, "vertex_ai": 5e-6} {
					table[provider+"/"+model] = &modeldb.ModelInfo{Provider: provider, Mode: modeldb.ModeChat, Pricing: modeldb.PricingInfo{InputPerToken: rate}}
				}
			}
			var db atomic.Pointer[modeldb.ModelDB]
			db.Store(modeldb.New(table, nil))
			srv := New(cfg, "", registry, pipeline.NewEngine(), nil, nil, nil, nil, &db, store, nil)
			srv.ready.Store(true)
			get := func(path string, v any) {
				t.Helper()
				r := httptest.NewRequest(http.MethodGet, path, nil)
				r.Header.Set("Authorization", "Bearer "+key)
				w := httptest.NewRecorder()
				srv.httpServer.Handler.ServeHTTP(w, r)
				if w.Code != http.StatusOK || json.Unmarshal(w.Body.Bytes(), v) != nil {
					t.Fatalf("GET %s: %d %s", path, w.Code, w.Body.String())
				}
			}
			var list models.EnrichedModelListResponse
			get("/v1/models", &list)
			want := map[string]float64{"explicit": 1}
			if tc.keyType == "byok" || tc.credential != "" {
				want["explicit"] = 5
			}
			if tc.keyType == "internal" {
				want["implicit"] = 1
			}
			for _, m := range list.Data {
				rate, ok := want[m.ID]
				if !ok {
					continue
				}
				if m.Pricing == nil || m.Pricing.InputPerMTokens != rate {
					t.Errorf("%s pricing = %+v, want %v per M", m.ID, m.Pricing, rate)
				}
				var detail models.EnrichedModelObject
				get("/v1/models/"+m.ID, &detail)
				if !reflect.DeepEqual(detail, m) {
					t.Errorf("%s detail %+v differs from list %+v", m.ID, detail, m)
				}
				delete(want, m.ID)
			}
			if len(want) != 0 {
				t.Fatalf("missing models: %v", want)
			}
		})
	}
}
