package capability

import (
	"context"
	"encoding/json"
	"fmt"
	"io"
	"net/http"
	"net/http/httptest"
	"os"
	"strings"
	"sync"
	"testing"

	"github.com/futureagi/agentcc-gateway/cmd/agentcc-capmock/capmock"
	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/models"
)

// catalogCard is a shipped tool price card (catalog/tools/<capability>/<vendor>.json),
// copied so a test may change it.
func catalogCard(t *testing.T, capability, vendor string, mutate ...func(*Card)) *Card {
	t.Helper()
	raw, err := os.ReadFile(repoPath("agentcc-gateway", "catalog", "tools", capability, vendor+".json"))
	if err != nil {
		t.Fatal(err)
	}
	cards, err := CardsFromJSON(raw)
	if err != nil {
		t.Fatal(err)
	}
	c := cards[0]
	for _, m := range mutate {
		m(c)
	}
	return c
}

// exaFixture is a core serving search through ExaAdapter against the
// capability mock's exa fake (or the override handler).
type exaFixture struct {
	t        *testing.T
	server   *httptest.Server
	mu       sync.Mutex
	behavior string // x-capmock-behavior sent with every call
	seen     []seenCall
	override func(w http.ResponseWriter, r *http.Request)
	tc       *testCore
}

type seenCall struct {
	Path, Key string
	Body      map[string]any
}

func (f *exaFixture) calls() []seenCall {
	f.mu.Lock()
	defer f.mu.Unlock()
	return append([]seenCall(nil), f.seen...)
}

func newExaFixture(t *testing.T, managedKey string, cards []*Card, extra map[string]Adapter) *exaFixture {
	t.Helper()
	f := &exaFixture{t: t}
	mock := capmock.New("http://capmock.invalid")
	f.server = httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		body, _ := io.ReadAll(r.Body)
		var parsed map[string]any
		_ = json.Unmarshal(body, &parsed)
		f.mu.Lock()
		f.seen = append(f.seen, seenCall{Path: r.URL.Path, Key: r.Header.Get("x-api-key"), Body: parsed})
		behavior, override := f.behavior, f.override
		f.mu.Unlock()
		if override != nil {
			override(w, r)
			return
		}
		r.Body = io.NopCloser(strings.NewReader(string(body)))
		if behavior != "" {
			r.Header.Set(capmock.BehaviorHeader, behavior)
		}
		mock.Handler().ServeHTTP(w, r)
	}))
	t.Cleanup(f.server.Close)
	adapters := map[string]Adapter{"exa": ExaAdapter{Client: f.server.Client()}}
	for k, v := range extra {
		adapters[k] = v
	}
	f.tc = newTestCore(t, coreSetup{capability: SearchCapability, cards: cards, managed: []string{"exa"}, markupBps: 500, adapters: adapters})
	op := map[string]config.ProviderConfig{}
	for _, c := range cards {
		op[c.Vendor] = config.ProviderConfig{BaseURL: f.server.URL + "/" + c.Vendor, Managed: c.Vendor == "exa", APIKey: managedKey}
	}
	f.tc.Core.creds = ConfigCredentials{Operator: op}
	grant(t, f.tc.ledger, testOrg, 1_000_000)
	return f
}

func (f *exaFixture) setBehavior(b string) { f.mu.Lock(); f.behavior = b; f.mu.Unlock() }

const searchBody = `{"query":"gateway adapters","max_results":5,"search_domain_filter":["example.com"],"country":"US"}`

// A successful managed call is served, held, then settled at the vendor's
// reported cost (the SKU takes its cost from the result), never above the hold.
func TestExaServedSettlesAtVendorReportedCost(t *testing.T) {
	card := catalogCard(t, "search", "exa", func(c *Card) {
		for i := range c.SKUs {
			c.SKUs[i].CostFromResultMeta = true
		}
	})
	f := newExaFixture(t, "fagi-exa-0123456789", []*Card{card}, nil)
	f.setBehavior("report_cost:0.003")
	_, res, err := f.tc.call(t, "req-exa-ok", SearchCapability, Request{Tier: "standard", Org: orgConfig(SearchCapability, []string{"exa"}, true), Body: json.RawMessage(searchBody)})
	if err != nil {
		t.Fatal(err)
	}
	if res.Provider != "exa" || res.Usage.CostSource != CostVendorReported || res.Usage.UpstreamCostUSD != 0.003 || res.Usage.BillingMode != BillingManaged {
		t.Fatalf("result = %+v", res.Usage)
	}
	out := outbox(t, f.tc.ledger, testOrg)
	if len(out) != 1 || out[0]["kind"] != "spend" || out[0]["billed_micros"] != "3150" {
		t.Fatalf("outbox = %v, want one spend of 3150 micros (0.003 + 5%% markup)", out)
	}
	acct := account(t, f.tc.ledger, testOrg)
	if acct.SpentMicros != 3150 || acct.HeldMicros != 0 {
		t.Fatalf("account = %+v, want 3150 spent and the hold released", acct)
	}
	// The hold is the card's worst case, at most the SKU's max_usd_per_call.
	if acct.SpentMicros > 1_000_000 {
		t.Fatal("settled above the hold")
	}
	// What was sent: mapped request, key in x-api-key only, the card's SKU type.
	calls := f.calls()
	if len(calls) != 1 || calls[0].Path != "/exa/search" || calls[0].Key != "fagi-exa-0123456789" {
		t.Fatalf("calls = %+v", calls)
	}
	b := calls[0].Body
	if b["query"] != "gateway adapters" || b["numResults"] != float64(5) || b["type"] == "" || b["userLocation"] != "US" ||
		fmt.Sprint(b["includeDomains"]) != "[example.com]" {
		t.Fatalf("vendor body = %v", b)
	}
}

// With the shipped card (no cost_from_result_meta) the card stays the price
// authority: the call settles at the card's rate, cost_source rate_card.
func TestExaShippedCardStaysPriceAuthority(t *testing.T) {
	f := newExaFixture(t, "fagi-exa-0123456789", []*Card{catalogCard(t, "search", "exa")}, nil)
	f.setBehavior("report_cost:0.0001")
	_, res, err := f.tc.call(t, "req-exa-card", SearchCapability, Request{Tier: "standard", Org: orgConfig(SearchCapability, []string{"exa"}, true), Body: json.RawMessage(searchBody)})
	if err != nil {
		t.Fatal(err)
	}
	if res.Usage.CostSource != CostRateCard || res.Usage.UpstreamCostUSD <= 0.0001 {
		t.Fatalf("usage = %+v, want the card's rate", res.Usage)
	}
}

// The SKU's tier picks Exa's search type.
func TestExaTypeFollowsSKU(t *testing.T) {
	for sku, want := range map[string]string{"exa.search.instant": "instant", "exa.search.auto": "auto", "exa.search.deep": "deep", "other": "auto"} {
		if got := exaType(sku); got != want {
			t.Errorf("exaType(%q) = %q, want %q", sku, got, want)
		}
	}
	f := newExaFixture(t, "fagi-exa-0123456789", []*Card{catalogCard(t, "search", "exa")}, nil)
	_, _, err := f.tc.call(t, "req-exa-deep", SearchCapability, Request{Org: orgConfig(SearchCapability, []string{"exa"}, true), Tier: "deep", Body: json.RawMessage(searchBody)})
	if err != nil {
		t.Fatal(err)
	}
	if got := f.calls()[0].Body["type"]; got != "deep" {
		t.Fatalf("type = %v, want deep", got)
	}
}

// A vendor 4xx is the input's fault: a provider error carrying the vendor's
// status; no fallback, nothing beyond the card's rules is charged.
func TestExaVendor4xxIsProviderError(t *testing.T) {
	f := newExaFixture(t, "fagi-exa-0123456789", []*Card{catalogCard(t, "search", "exa")}, nil)
	f.setBehavior("status:400")
	_, _, err := f.tc.call(t, "req-exa-400", SearchCapability, Request{Tier: "standard", Org: orgConfig(SearchCapability, []string{"exa"}, true), Body: json.RawMessage(searchBody)})
	wantAPIError(t, err, http.StatusBadGateway, "provider_400")
	acct := account(t, f.tc.ledger, testOrg)
	// exa.search.* is not free_on_failure: the card's rate is settled (0.007 + 5% markup), no more.
	if acct.HeldMicros != 0 || acct.SpentMicros != 7350 {
		t.Fatalf("account = %+v", acct)
	}
}

// A vendor 5xx follows the core's fallback rule: another registered vendor
// when there is one (BYOK), else 503 capability_provider_unavailable.
func TestExaVendor5xxFallsBackOrRefuses(t *testing.T) {
	second := AdapterFunc(func(ctx context.Context, call VendorCall) (VendorResponse, error) {
		return VendorResponse{Body: json.RawMessage(`{"results":[]}`)}, nil
	})
	cards := []*Card{catalogCard(t, "search", "exa"), catalogCard(t, "search", "tavily")}
	f := newExaFixture(t, "fagi-exa-0123456789", cards, map[string]Adapter{"tavily": second})
	f.setBehavior("status:503")
	org := withBYOK(orgConfig(SearchCapability, []string{"exa", "tavily"}, false), "exa", "tavily")
	_, res, err := f.tc.call(t, "req-exa-503", SearchCapability, Request{Tier: "standard", Org: org, Body: json.RawMessage(searchBody)})
	if err != nil || res.Provider != "tavily" || len(res.Attempts) != 2 {
		t.Fatalf("fallback: provider=%q attempts=%d err=%v", res.Provider, len(res.Attempts), err)
	}

	only := newExaFixture(t, "fagi-exa-0123456789", []*Card{catalogCard(t, "search", "exa")}, nil)
	only.setBehavior("status:503")
	org = withBYOK(orgConfig(SearchCapability, []string{"exa"}, false), "exa")
	_, _, err = only.tc.call(t, "req-exa-503-only", SearchCapability, Request{Tier: "standard", Org: org, Body: json.RawMessage(searchBody)})
	wantAPIError(t, err, http.StatusServiceUnavailable, CodeCapabilityProviderUnavailable)
}

// A planted key and a key-shaped decoy inside the vendor's error and success
// bodies reach no error, attempt, log, settlement record or result.
func TestExaKeyNeverLeaks(t *testing.T) {
	for _, status := range []int{400, 401, 503, 200} {
		t.Run(fmt.Sprint(status), func(t *testing.T) {
			logs := captureLogs(t)
			f := newExaFixture(t, plantedKey, []*Card{catalogCard(t, "search", "exa")}, nil)
			f.override = func(w http.ResponseWriter, r *http.Request) {
				w.Header().Set("Content-Type", "application/json")
				w.WriteHeader(status)
				fmt.Fprintf(w, `{"error":"bad key %s; x-api-key %s; maybe %s","results":[],"costDollars":{"total":0.001}}`, plantedKey, plantedKey, decoyKey)
			}
			rc, res, err := f.tc.call(t, "req-exa-leak", SearchCapability, Request{Tier: "standard", Org: orgConfig(SearchCapability, []string{"exa"}, true), Body: json.RawMessage(searchBody)})
			var seen strings.Builder
			if err != nil {
				seen.WriteString(err.Error())
				if apiErr, ok := err.(*models.APIError); ok {
					raw, _ := json.Marshal(apiErr)
					seen.Write(raw)
				}
			} else {
				raw, _ := json.Marshal(res)
				seen.Write(raw)
				seen.Write(res.Body)
			}
			call, _ := CallOf(rc)
			attempts, _ := json.Marshal(call.attemptsCopy())
			seen.Write(attempts)
			for _, rec := range outbox(t, f.tc.ledger, testOrg) {
				raw, _ := json.Marshal(rec)
				seen.Write(raw)
			}
			meta, _ := json.Marshal(rc.Metadata)
			seen.Write(meta)
			seen.WriteString(logs.String())
			for _, secret := range []string{plantedKey, decoyKey} {
				if strings.Contains(seen.String(), secret) {
					t.Fatalf("%q is visible:\n%s", secret, seen.String())
				}
			}
		})
	}
}

// The adapter alone (called outside the core, BYOK-style) also scrubs the key
// from a vendor error and never follows a redirect.
func TestExaAdapterScrubsAndDoesNotRedirect(t *testing.T) {
	var other int
	elsewhere := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) { other++ }))
	defer elsewhere.Close()
	vendor := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Path == "/redir/search" {
			http.Redirect(w, r, elsewhere.URL+"/steal", http.StatusFound)
			return
		}
		w.WriteHeader(422)
		fmt.Fprintf(w, `{"error":"%s and %s"}`, plantedKey, decoyKey)
	}))
	defer vendor.Close()
	a := ExaAdapter{Client: vendor.Client()}
	call := VendorCall{Vendor: "exa", SKU: SKU{SKU: "exa.search.auto"}, Request: Request{Body: json.RawMessage(searchBody)},
		Credential: Credential{Type: models.CredentialBYOK, APIKey: plantedKey, BaseURL: vendor.URL}}
	_, err := a.Call(context.Background(), call)
	ve, ok := err.(*VendorError)
	if !ok || ve.Status != 422 || strings.Contains(ve.Message, plantedKey) || strings.Contains(ve.Message, decoyKey) {
		t.Fatalf("err = %#v", err)
	}
	call.Credential.BaseURL = vendor.URL + "/redir"
	if _, err := a.Call(context.Background(), call); err == nil || other != 0 {
		t.Fatalf("a redirect was followed: err=%v hits=%d", err, other)
	}
}

// A request over the SKU's cap is refused before any hold or vendor call.
func TestExaOverCapRefusedBeforeAnyCall(t *testing.T) {
	f := newExaFixture(t, "fagi-exa-0123456789", []*Card{catalogCard(t, "search", "exa")}, nil)
	_, _, err := f.tc.call(t, "req-exa-cap", SearchCapability, Request{Tier: "standard", Org: orgConfig(SearchCapability, []string{"exa"}, true), Units: 101, Body: json.RawMessage(searchBody)})
	wantAPIError(t, err, http.StatusBadRequest, CodeUnitsOutOfBounds)
	if n := len(f.calls()); n != 0 {
		t.Fatalf("vendor called %d times", n)
	}
	if acct := account(t, f.tc.ledger, testOrg); acct.SpentMicros != 0 || acct.HeldMicros != 0 {
		t.Fatalf("account = %+v", acct)
	}
}

// ParseSearchInput refuses what no vendor should be asked.
func TestParseSearchInput(t *testing.T) {
	for body, ok := range map[string]bool{
		`{"query":"x"}`: true, `{"query":["a","b"]}`: true, `{"query":"x","max_results":20}`: true,
		`{}`: false, `{"query":""}`: false, `{"query":[]}`: false, `{"query":5}`: false, `{"query":"x","max_results":21}`: false, `not json`: false,
	} {
		if _, _, err := ParseSearchInput(json.RawMessage(body)); (err == nil) != ok {
			t.Errorf("%s: err = %v, want ok=%v", body, err, ok)
		}
	}
}

// search is registered only when tools.enabled is set and capabilities.search
// is configured; its vendors are brave, exa and tavily.
func TestRegisterConfiguredSearch(t *testing.T) {
	cfg := &config.Config{}
	cfg.Capabilities.PerCapability = map[string]config.CapabilityConfig{SearchCapability: {}}
	reg := NewRegistry()
	if err := RegisterConfigured(reg, cfg); err != nil || len(reg.Capabilities()) != 0 {
		t.Fatalf("tools off: %v %v", err, reg.Capabilities())
	}
	cfg.Tools.Enabled = true
	reg = NewRegistry()
	if err := RegisterConfigured(reg, cfg); err != nil {
		t.Fatal(err)
	}
	spec, ok := reg.Spec(SearchCapability)
	if !ok || spec != SearchSpec || fmt.Sprint(reg.Vendors(SearchCapability)) != "[brave exa tavily]" {
		t.Fatalf("spec=%+v vendors=%v", spec, reg.Vendors(SearchCapability))
	}
	cfg.Capabilities.PerCapability = map[string]config.CapabilityConfig{SearchCapability: {Defaults: map[string]interface{}{"vendors": []interface{}{"nope"}}}}
	if err := RegisterConfigured(NewRegistry(), cfg); err == nil {
		t.Fatal("an unknown search vendor registered")
	}
	cfg.Capabilities.PerCapability = map[string]config.CapabilityConfig{}
	reg = NewRegistry()
	if err := RegisterConfigured(reg, cfg); err != nil || len(reg.Capabilities()) != 0 {
		t.Fatalf("unconfigured: %v %v", err, reg.Capabilities())
	}
}
