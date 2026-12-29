package server

import (
	"context"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"reflect"
	"strings"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/catalog"
	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

type managedEligibilityDoc struct {
	OrgID       string            `json:"org_id"`
	WorkspaceID *string           `json:"workspace_id,omitempty"`
	Eligible    []string          `json:"eligible"`
	Refused     map[string]string `json:"refused"`
}

func newManagedEligibilityGateway(t *testing.T, orgs map[string]*tenant.OrgConfig) *accessGateway {
	t.Helper()
	g := newAccessGateway(t, false, orgs)
	// The catalog fixture disables ordinary auth, so New leaves the handler's
	// key store nil (operator routing). Route-level tests seed a customer org
	// below and need the org-scoped routing wired by an authenticated gateway.
	// Full service authentication, including auth-off, is tested separately.
	g.srv.handlers.keyStore = g.srv.keyStore
	g.store.Put(&catalog.Snapshot{
		ProviderID: "openrouter", Source: catalog.OriginLive, CatalogSource: catalog.SourceOpenRouter,
		FetchedAt: accessNow, Models: map[string]*catalog.Model{
			"openai/gpt-6-sol":  {Prices: catalog.Prices{Prompt: 5e-6, Completion: 25e-6}},
			"openai/gpt-6-luna": {Prices: catalog.Prices{Prompt: 1e-6, Completion: 4e-6}},
			"x-ai/grok-4.6":     {Prices: catalog.Prices{Prompt: 3e-6, Completion: 15e-6}},
			"vendor/allowed":    {Prices: catalog.Prices{Prompt: 1e-6, Completion: 2e-6}},
			"vendor/denied":     {Prices: catalog.Prices{Prompt: 1e-6, Completion: 2e-6}},
			"vendor/only:free":  {},
			"vendor/unpriced":   {Unpriced: true},
			"vendor/expired":    {Prices: catalog.Prices{Prompt: 1e-6}, ExpirationDate: "2026-10-01"},
			"vendor/twin":       {Prices: catalog.Prices{Prompt: 1e-6}},
			"other/twin":        {Prices: catalog.Prices{Prompt: 1e-6}},
		},
	})
	return g
}

func managedEligibilityPost(t *testing.T, g *accessGateway, org, body, authorization string) *httptest.ResponseRecorder {
	t.Helper()
	r := httptest.NewRequest(http.MethodPost, "/-/orgs/"+org+"/managed/eligibility", strings.NewReader(body))
	r.Header.Set("Content-Type", "application/json")
	if authorization != "" {
		r.Header.Set("Authorization", authorization)
	}
	w := httptest.NewRecorder()
	g.srv.httpServer.Handler.ServeHTTP(w, r)
	return w
}

func managedEligibilityQuery(t *testing.T, g *accessGateway, org string, requested []string, workspace *string) managedEligibilityDoc {
	t.Helper()
	body, err := json.Marshal(struct {
		WorkspaceID *string  `json:"workspace_id,omitempty"`
		Models      []string `json:"models"`
	}{workspace, requested})
	if err != nil {
		t.Fatal(err)
	}
	w := managedEligibilityPost(t, g, org, string(body), "Bearer "+adminToken)
	if w.Code != http.StatusOK {
		t.Fatalf("eligibility = %d %s", w.Code, w.Body)
	}
	var doc managedEligibilityDoc
	if err := json.Unmarshal(w.Body.Bytes(), &doc); err != nil {
		t.Fatal(err)
	}
	if doc.OrgID != org || !reflect.DeepEqual(doc.WorkspaceID, workspace) || doc.Eligible == nil || doc.Refused == nil {
		t.Fatalf("invalid response shape: %+v", doc)
	}
	return doc
}

func TestManagedEligibilityAllowedAndReadOnly(t *testing.T) {
	g := newManagedEligibilityGateway(t, map[string]*tenant.OrgConfig{
		"org": {ManagedModels: &tenant.ManagedModelsConfig{Enabled: true, AllowModels: []string{"vendor/allowed"}}},
	})
	// Eligibility is not credit admission and must work without a ledger.
	g.srv.handlers.orgLedger = nil
	g.srv.handlers.requireManagedCredits = true
	generation, snapshot := g.orgs.Generation(), g.store.Load().ID()
	before, err := json.Marshal(g.orgs.Get("org"))
	if err != nil {
		t.Fatal(err)
	}
	for _, workspace := range []string{"workspace-a", "workspace-b", ""} {
		doc := managedEligibilityQuery(t, g, "org", []string{"vendor/allowed"}, &workspace)
		if !reflect.DeepEqual(doc.Eligible, []string{"vendor/allowed"}) || len(doc.Refused) != 0 {
			t.Fatalf("allowed model = %+v", doc)
		}
	}
	after, err := json.Marshal(g.orgs.Get("org"))
	if err != nil {
		t.Fatal(err)
	}
	if string(before) != string(after) || generation != g.orgs.Generation() || snapshot != g.store.Load().ID() {
		t.Fatal("eligibility changed tenant or catalog state")
	}
}

func TestManagedEligibilityPolicyAndDispatchParity(t *testing.T) {
	noFree := false
	cases := []struct {
		name   string
		org    *tenant.OrgConfig
		model  string
		refuse string
	}{
		{"allowed", &tenant.OrgConfig{ManagedModels: &tenant.ManagedModelsConfig{Enabled: true}}, "vendor/allowed", ""},
		{"deny wins", &tenant.OrgConfig{ManagedModels: &tenant.ManagedModelsConfig{Enabled: true, AllowModels: []string{"vendor/*"}, DenyModels: []string{"vendor/denied"}}}, "vendor/denied", "managed_model_not_allowed"},
		{"vendor deny", &tenant.OrgConfig{ManagedModels: &tenant.ManagedModelsConfig{Enabled: true, DenyVendors: []string{"x-ai"}}}, "x-ai/grok-4.6", "managed_model_not_allowed"},
		{"allow miss", &tenant.OrgConfig{ManagedModels: &tenant.ManagedModelsConfig{Enabled: true, AllowModels: []string{"vendor/allowed"}}}, "openai/gpt-6-sol", "managed_model_not_allowed"},
		{"free disabled", &tenant.OrgConfig{ManagedModels: &tenant.ManagedModelsConfig{Enabled: true, AllowFree: &noFree}}, "vendor/only:free", "managed_model_not_allowed"},
		// Preserve the serving policy: nil allow_free defaults to true.
		{"free default", &tenant.OrgConfig{ManagedModels: &tenant.ManagedModelsConfig{Enabled: true}}, "vendor/only:free", ""},
		{"base deny covers variant", &tenant.OrgConfig{ManagedModels: &tenant.ManagedModelsConfig{Enabled: true, DenyModels: []string{"vendor/only"}}}, "vendor/only:free", "managed_model_not_allowed"},
		{"base allow excludes variant", &tenant.OrgConfig{ManagedModels: &tenant.ManagedModelsConfig{Enabled: true, AllowModels: []string{"vendor/only"}}}, "vendor/only:free", "managed_model_not_allowed"},
		{"provider lock", &tenant.OrgConfig{ManagedModels: &tenant.ManagedModelsConfig{Enabled: true}, Routing: &tenant.RoutingConfig{ProviderLock: &tenant.ProviderLockConfig{Enabled: true, DenyProviders: []string{"openrouter"}}}}, "vendor/allowed", "org_provider_denied"},
		{"blocked", &tenant.OrgConfig{ManagedModels: &tenant.ManagedModelsConfig{Enabled: true}}, "openai/gpt-6-luna", "model_blocked"},
		{"expired", &tenant.OrgConfig{ManagedModels: &tenant.ManagedModelsConfig{Enabled: true}}, "vendor/expired", "model_expired"},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			g := newManagedEligibilityGateway(t, map[string]*tenant.OrgConfig{"org": tc.org})
			doc := managedEligibilityQuery(t, g, "org", []string{tc.model}, nil)
			if doc.Refused[tc.model] != tc.refuse || (len(doc.Eligible) == 1) != (tc.refuse == "") {
				t.Fatalf("eligibility = %+v, want refusal %q", doc, tc.refuse)
			}
			_, err := managedEligibilityChatRoute(t, g.srv.handlers, "org", g.orgs.Get("org"), tc.model)
			if tc.refuse == "" {
				if err != nil {
					t.Fatalf("chat refused eligible model: %v", err)
				}
			} else if apiErr, ok := err.(*models.APIError); !ok || managedEligibilityAPIReason(apiErr) != tc.refuse {
				t.Fatalf("chat refusal = %v; route = %+v", err, doc)
			}
		})
	}
}

func TestManagedEligibilityDisabledAndUnknownOrg(t *testing.T) {
	g := newManagedEligibilityGateway(t, map[string]*tenant.OrgConfig{
		"unset": {},
		"off":   {ManagedModels: &tenant.ManagedModelsConfig{Enabled: false}},
	})
	requested := []string{"vendor/allowed", "vendor/unknown", "twin"}
	for _, org := range []string{"unset", "off"} {
		doc := managedEligibilityQuery(t, g, org, requested, nil)
		if len(doc.Eligible) != 0 || len(doc.Refused) != len(requested) {
			t.Fatalf("disabled = %+v", doc)
		}
		for _, model := range requested {
			if doc.Refused[model] != "managed_not_enabled" {
				t.Fatalf("disabled %s = %q", model, doc.Refused[model])
			}
		}
	}
	w := managedEligibilityPost(t, g, "missing", `{"models":["vendor/allowed"]}`, "Bearer "+adminToken)
	if w.Code != http.StatusNotFound || errorCode(t, w) != "org_not_found" {
		t.Fatalf("unknown org = %d %s", w.Code, w.Body)
	}
}

func TestManagedEligibilityRequiresAdmin(t *testing.T) {
	g := newManagedEligibilityGateway(t, map[string]*tenant.OrgConfig{"org": {}})
	for _, authorization := range []string{"", "Bearer invalid-admin", "Basic invalid-admin"} {
		for _, org := range []string{"org", "missing"} {
			w := managedEligibilityPost(t, g, org, `{"models":["vendor/allowed"]}`, authorization)
			if w.Code != http.StatusUnauthorized {
				t.Fatalf("unauthenticated org %s = %d %s", org, w.Code, w.Body)
			}
		}
	}
	g.srv.cfg.Admin.Token = ""
	w := managedEligibilityPost(t, g, "org", `{"models":["vendor/allowed"]}`, "Bearer "+adminToken)
	if w.Code != http.StatusUnauthorized {
		t.Fatalf("unconfigured admin auth = %d %s", w.Code, w.Body)
	}
}

func TestManagedEligibilityBodyValidation(t *testing.T) {
	g := newManagedEligibilityGateway(t, map[string]*tenant.OrgConfig{"org": {}})
	valid := `{"models":["vendor/allowed"]}`
	bodies := map[string]string{
		"empty":             "",
		"null":              "null",
		"array":             "[]",
		"missing models":    `{}`,
		"empty models":      `{"models":[]}`,
		"null models":       `{"models":null}`,
		"not a model list":  `{"models":"vendor/allowed"}`,
		"null model":        `{"models":[null]}`,
		"nonstring model":   `{"models":[1]}`,
		"empty model":       `{"models":[""]}`,
		"long model":        `{"models":["` + strings.Repeat("a", 257) + `"]}`,
		"many models":       `{"models":[` + strings.Repeat(`"vendor/allowed",`, 100) + `"vendor/allowed"]}`,
		"unknown field":     `{"models":["vendor/allowed"],"extra":true}`,
		"wrong field case":  `{"Models":["vendor/allowed"]}`,
		"duplicate field":   `{"models":["vendor/allowed"],"models":["vendor/denied"]}`,
		"workspace number":  `{"models":["vendor/allowed"],"workspace_id":1}`,
		"workspace null":    `{"models":["vendor/allowed"],"workspace_id":null}`,
		"trailing object":   valid + `{}`,
		"trailing null":     valid + `null`,
		"trailing garbage":  valid + `x`,
		"oversize trailing": valid + strings.Repeat(" ", (64<<10)-len(valid)+1),
		"oversize value":    `{"workspace_id":"` + strings.Repeat("a", 64<<10) + `","models":["vendor/allowed"]}`,
	}
	for name, body := range bodies {
		t.Run(name, func(t *testing.T) {
			w := managedEligibilityPost(t, g, "org", body, "Bearer "+adminToken)
			if w.Code != http.StatusBadRequest {
				t.Fatalf("bad body = %d %s", w.Code, w.Body)
			}
		})
	}
	for name, body := range map[string]string{
		"exact body limit": valid + strings.Repeat(" ", (64<<10)-len(valid)),
		"exact list limit": `{"models":[` + strings.Repeat(`"vendor/allowed",`, 99) + `"vendor/allowed"]}`,
		"exact name limit": `{"models":["` + strings.Repeat("a", 256) + `"]}`,
		"unicode chars":    `{"models":["` + strings.Repeat("é", 256) + `"]}`,
	} {
		t.Run(name, func(t *testing.T) {
			w := managedEligibilityPost(t, g, "org", body, "Bearer "+adminToken)
			if w.Code != http.StatusOK {
				t.Fatalf("valid boundary = %d %s", w.Code, w.Body)
			}
		})
	}
}

func TestManagedEligibilityUsesChatModelNames(t *testing.T) {
	g := newManagedEligibilityGateway(t, map[string]*tenant.OrgConfig{
		"org": {ManagedModels: &tenant.ManagedModelsConfig{Enabled: true}},
	})
	requested := []string{"gpt-6-sol", "openrouter/openai/gpt-6-sol", "vendor/allowed", "vendor/allowed", "vendor/only:free", "vendor/only", "only:free", "vendor/unpriced", "vendor/missing", "twin"}
	doc := managedEligibilityQuery(t, g, "org", requested, nil)
	want := []string{"gpt-6-sol", "openrouter/openai/gpt-6-sol", "vendor/allowed", "vendor/only:free"}
	if !reflect.DeepEqual(doc.Eligible, want) {
		t.Fatalf("resolved requested strings = %v, want %v", doc.Eligible, want)
	}
	for _, model := range []string{"vendor/only", "only:free", "vendor/unpriced", "vendor/missing"} {
		if doc.Refused[model] != "managed_model_not_offered" {
			t.Errorf("%s = %q", model, doc.Refused[model])
		}
	}
	if doc.Refused["twin"] != "model_ambiguous" {
		t.Errorf("ambiguous name = %q", doc.Refused["twin"])
	}
}

func TestManagedEligibilityNoCatalog(t *testing.T) {
	g := newManagedEligibilityGateway(t, map[string]*tenant.OrgConfig{
		"org": {ManagedModels: &tenant.ManagedModelsConfig{Enabled: true}},
	})
	g.srv.handlers.catalog = nil
	doc := managedEligibilityQuery(t, g, "org", []string{"vendor/allowed"}, nil)
	if len(doc.Eligible) != 0 || doc.Refused["vendor/allowed"] != "managed_model_not_offered" {
		t.Fatalf("missing catalog = %+v", doc)
	}
}

func TestManagedEligibilityCatalogAccessParity(t *testing.T) {
	noFree := false
	orgs := map[string]*tenant.OrgConfig{
		"all":     {ManagedModels: &tenant.ManagedModelsConfig{Enabled: true}},
		"off":     {},
		"deny":    {ManagedModels: &tenant.ManagedModelsConfig{Enabled: true, DenyModels: []string{"vendor/denied"}, DenyVendors: []string{"x-ai"}}},
		"allow":   {ManagedModels: &tenant.ManagedModelsConfig{Enabled: true, AllowVendors: []string{"openai"}}},
		"no-free": {ManagedModels: &tenant.ManagedModelsConfig{Enabled: true, AllowFree: &noFree}},
		"locked": {ManagedModels: &tenant.ManagedModelsConfig{Enabled: true}, Routing: &tenant.RoutingConfig{
			ProviderLock: &tenant.ProviderLockConfig{Enabled: true, DenyProviders: []string{"openrouter"}},
		}},
	}
	g := newManagedEligibilityGateway(t, orgs)
	requested := []string{"openai/gpt-6-sol", "openai/gpt-6-luna", "x-ai/grok-4.6", "vendor/allowed", "vendor/denied", "vendor/only:free", "vendor/unpriced", "vendor/expired", "vendor/twin", "other/twin", "vendor/missing"}
	for org := range orgs {
		t.Run(org, func(t *testing.T) {
			doc := managedEligibilityQuery(t, g, org, requested, nil)
			view, _ := g.access(t, org)
			want, got := map[string]bool{}, map[string]bool{}
			for _, row := range view.Data {
				if row.Managed {
					want[row.ID] = true
				}
			}
			for _, model := range doc.Eligible {
				got[model] = true
			}
			if !reflect.DeepEqual(got, want) {
				t.Fatalf("eligibility %v != catalog/access %v", got, want)
			}
		})
	}
}

func TestManagedEligibilitySelectedProviderPolicy(t *testing.T) {
	g := newAccessGateway(t, true, map[string]*tenant.OrgConfig{
		"org": {ManagedModels: &tenant.ManagedModelsConfig{Enabled: true}, Routing: &tenant.RoutingConfig{
			ProviderLock: &tenant.ProviderLockConfig{Enabled: true, DenyProviders: []string{"openrouter"}},
		}},
	})
	// The canonical name selects OpenRouter in chat; an allowed alternate
	// listing in the catalog must not make that exact request eligible.
	model := "anthropic/claude-sonnet-5.5"
	doc := managedEligibilityQuery(t, g, "org", []string{model}, nil)
	if len(doc.Eligible) != 0 || doc.Refused[model] != "org_provider_denied" {
		t.Fatalf("selected provider policy bypassed: %+v", doc)
	}
}

// managedEligibilityChatRoute runs chat's provider selection and admission for
// a pre-authenticated customer identity, not resolveManaged alone. This is a
// route-level test seam, not HTTP authentication. No attempt, credit hold or
// upstream call is made; the internal-listener tests exercise service auth.
func managedEligibilityChatRoute(t *testing.T, h *Handlers, orgID string, org *tenant.OrgConfig, model string) (*models.RequestContext, error) {
	t.Helper()
	r := httptest.NewRequest(http.MethodPost, "/v1/chat/completions", nil)
	rc := models.AcquireRequestContext()
	t.Cleanup(rc.Release)
	rc.Model, rc.EndpointType = model, "chat"
	rc.RequestHeaders = r.Header
	rc.Request = &models.ChatCompletionRequest{Model: model, Messages: []models.Message{{Role: "user", Content: json.RawMessage(`"hi"`)}}}
	rc.Metadata[tenant.MetadataKeyOrgID] = orgID
	rc.Metadata["key_type"] = "byok"
	if !h.orgProvidersOnly(r.Context(), rc) {
		t.Fatal("route fixture must use org-scoped customer admission, not operator routing")
	}
	w := httptest.NewRecorder()
	org, ok := h.chatPreRoute(w, r, rc, rc.Request, nil)
	if !ok {
		return rc, models.ErrBadRequest("pre_route_refused", w.Body.String())
	}
	_, _, err := h.resolveRoute(r.Context(), r, rc, org, "chat")
	return rc, err
}

func TestManagedEligibilityOrgFirstResolution(t *testing.T) {
	orgUpstream := startRecordingUpstream(t)
	const model = "vendor/allowed"
	provider := func(listed ...string) *tenant.ProviderConfig {
		return &tenant.ProviderConfig{
			Enabled: true, APIKey: "synthetic-org-credential", APIFormat: "openai",
			Models: listed,
		}
	}
	cases := []struct {
		name      string
		providers map[string]*tenant.ProviderConfig
		modelMap  map[string]string
		deny      string
		selected  string
		refuse    string
	}{
		{
			name: "org listing precedes managed", providers: map[string]*tenant.ProviderConfig{"alpha": provider(model)},
			deny: "alpha", selected: "alpha", refuse: "org_provider_denied",
		},
		{
			name: "listing serves when the rules refuse the model map", providers: map[string]*tenant.ProviderConfig{"alpha": provider(model), "zeta": provider("vendor/alias")},
			modelMap: map[string]string{model: "zeta"}, deny: "zeta", selected: "alpha", refuse: "managed_model_not_offered",
		},
		{
			name: "provider prefix precedes sorted listing", providers: map[string]*tenant.ProviderConfig{"alpha": provider(model), "vendor": provider("allowed")},
			deny: "vendor", selected: "vendor", refuse: "org_provider_denied",
		},
		{
			name: "sorted listing wins among the allowed", providers: map[string]*tenant.ProviderConfig{"zeta": provider(model), "alpha": provider(model)},
			deny: "alpha", selected: "zeta", refuse: "managed_model_not_offered",
		},
		{
			name: "every listing refused is not managed", providers: map[string]*tenant.ProviderConfig{"zeta": provider(model), "alpha": provider(model)},
			deny: "*", selected: "alpha", refuse: "org_provider_denied",
		},
		{
			name: "allowed org route is not managed", providers: map[string]*tenant.ProviderConfig{"alpha": provider(model)},
			selected: "alpha", refuse: "managed_model_not_offered",
		},
		{
			name: "allowed model map is not managed", providers: map[string]*tenant.ProviderConfig{"alpha": provider(model), "zeta": provider("vendor/alias")},
			modelMap: map[string]string{model: "zeta"}, deny: "alpha", selected: "zeta", refuse: "managed_model_not_offered",
		},
		{
			name: "same ID credential override is not managed", providers: map[string]*tenant.ProviderConfig{"openrouter": provider()},
			selected: "openrouter", refuse: "managed_model_not_offered",
		},
		{
			name: "disabled listing does not shadow managed", providers: map[string]*tenant.ProviderConfig{"alpha": {APIKey: "synthetic-org-credential", Models: []string{model}}},
			deny: "alpha", selected: "openrouter",
		},
		{
			name: "uncredentialed listing does not shadow managed", providers: map[string]*tenant.ProviderConfig{"alpha": {Enabled: true, Models: []string{model}}},
			deny: "alpha", selected: "openrouter",
		},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			org := &tenant.OrgConfig{
				ManagedModels: &tenant.ManagedModelsConfig{Enabled: true}, Providers: tc.providers, ModelMap: tc.modelMap,
				Routing: &tenant.RoutingConfig{ProviderLock: &tenant.ProviderLockConfig{Enabled: true}},
			}
			if tc.deny != "" {
				org.Routing.ProviderLock.DenyProviders = []string{tc.deny}
			}
			g := newManagedEligibilityGateway(t, map[string]*tenant.OrgConfig{"org": org})
			for id := range tc.providers {
				g.srv.cfg.Providers[id] = config.ProviderConfig{BaseURL: orgUpstream.URL, APIFormat: "openai"}
			}
			generation, snapshot := g.orgs.Generation(), g.store.Load().ID()
			before, err := json.Marshal(g.orgs.Get("org"))
			if err != nil {
				t.Fatal(err)
			}
			doc := managedEligibilityQuery(t, g, "org", []string{model}, nil)
			for id := range tc.providers {
				if g.srv.handlers.orgProviderCache.Get("org", id) != nil {
					t.Fatalf("eligibility populated provider cache for %s", id)
				}
			}
			if doc.Refused[model] != tc.refuse || (len(doc.Eligible) == 1) != (tc.refuse == "") {
				t.Fatalf("org-first eligibility = %+v, want refusal %q", doc, tc.refuse)
			}
			after, err := json.Marshal(g.orgs.Get("org"))
			if err != nil {
				t.Fatal(err)
			}
			if string(before) != string(after) || generation != g.orgs.Generation() || snapshot != g.store.Load().ID() {
				t.Fatal("org-first eligibility changed tenant or catalog state")
			}
			rc, err := managedEligibilityChatRoute(t, g.srv.handlers, "org", g.orgs.Get("org"), model)
			if rc.Provider != tc.selected {
				t.Fatalf("chat selected %q, want %q: %v", rc.Provider, tc.selected, err)
			}
			if tc.refuse == "org_provider_denied" {
				apiErr, ok := err.(*models.APIError)
				if !ok || managedEligibilityAPIReason(apiErr) != tc.refuse {
					t.Fatalf("chat refusal = %v, want %s", err, tc.refuse)
				}
			} else if err != nil {
				t.Fatalf("chat unexpectedly refused selected provider: %v", err)
			} else if (rc.Metadata["billing_mode"] == billingManaged) != (tc.refuse == "") {
				t.Fatalf("chat billing mode %q disagrees with eligibility %+v", rc.Metadata["billing_mode"], doc)
			}
		})
	}
}

func TestManagedEligibilityOrgFallbackAdmission(t *testing.T) {
	for _, reverse := range []bool{false, true} {
		for _, tc := range []struct {
			name    string
			enabled bool
			mixed   bool
			refuse  string
		}{
			{"mixed enabled", true, true, "managed_model_not_allowed"},
			{"mixed disabled", false, true, ""},
			{"same price family", true, false, ""},
		} {
			name := tc.name
			if reverse {
				name += " reverse"
			}
			t.Run(name, func(t *testing.T) {
				g, owner, _ := cat2OperatorGateway(t, true)
				primary, fallback := "openai/o1-pro", "google/lyria-3-pro-preview"
				if reverse {
					primary, fallback = fallback, primary
				}
				if !tc.mixed {
					fallback = "openrouter/" + primary
				}
				org := managedOptIn()
				org.Routing = &tenant.RoutingConfig{ModelFallbacks: map[string][]string{primary: {fallback}}}
				org.Routing.SetFallbackEnabled(tc.enabled)
				g.tenants.Set("org-m", org)
				org = g.tenants.Get("org-m")
				view := &accessGateway{srv: g.srv, store: g.srv.handlers.catalog, orgs: g.tenants}
				before, err := owner.Account(context.Background(), "org-m")
				if err != nil {
					t.Fatal(err)
				}
				rows, calls := len(owner.Outbox("org-m")), g.managed.calls()
				generation, snapshot := g.tenants.Generation(), view.store.Load().ID()
				// The configured plan is inherited under the upstream ID even
				// when the request names the provider-prefixed managed ID.
				for _, model := range []string{primary, "openrouter/" + primary} {
					doc := managedEligibilityQuery(t, view, "org-m", []string{model}, nil)
					if doc.Refused[model] != tc.refuse || (len(doc.Eligible) == 1) != (tc.refuse == "") {
						t.Fatalf("plan eligibility = %+v, want refusal %q", doc, tc.refuse)
					}
					rc, err := managedEligibilityChatRoute(t, g.srv.handlers, "org-m", org, model)
					if rc.Metadata["billing_mode"] != billingManaged {
						t.Fatalf("fixture did not select a managed route: %v", err)
					}
					if tc.refuse == "" {
						if err != nil {
							t.Fatalf("chat unexpectedly refused plan: %v", err)
						}
					} else if apiErr, ok := err.(*models.APIError); !ok || managedEligibilityAPIReason(apiErr) != tc.refuse {
						t.Fatalf("chat plan refusal = %v, want %s", err, tc.refuse)
					}
				}
				after, err := owner.Account(context.Background(), "org-m")
				if err != nil {
					t.Fatal(err)
				}
				if !reflect.DeepEqual(before, after) || len(owner.Outbox("org-m")) != rows || g.managed.calls() != calls ||
					generation != g.tenants.Generation() || snapshot != view.store.Load().ID() {
					t.Fatal("plan eligibility performed work or changed stored state")
				}
			})
		}
	}
}

func TestManagedEligibilityRouteInventory(t *testing.T) {
	const route = "POST /-/orgs/{org_id}/managed/eligibility"
	if capRouteClasses(t)[route] != "admin" {
		t.Fatalf("inventory must classify %s as admin", route)
	}
	g := newManagedEligibilityGateway(t, nil)
	for _, registered := range g.srv.router.Routes() {
		if registered.Method+" "+registered.Pattern == route {
			return
		}
	}
	t.Fatalf("route is not registered: %s", route)
}
