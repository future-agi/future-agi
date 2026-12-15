package capability

import (
	"context"
	"encoding/json"
	"io"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync"
	"testing"

	"github.com/futureagi/agentcc-gateway/cmd/agentcc-capmock/capmock"
	"github.com/futureagi/agentcc-gateway/internal/config"
)

const tavilyKey = "fagi-test-tavily"

// seen is one request a Tavily fake received.
type seen struct {
	Path, Auth string
	Body       map[string]any
}

// tavilyFake serves capmock's tavily fake under /tavily, records what it
// received, and answers armed (status, body) instead when set.
type tavilyFake struct {
	*httptest.Server
	mu     sync.Mutex
	got    []seen
	status int
	body   string
}

func startTavily(t *testing.T) *tavilyFake {
	t.Helper()
	mock := capmock.New("http://unused")
	f := &tavilyFake{}
	f.Server = httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		raw, _ := io.ReadAll(r.Body)
		var b map[string]any
		_ = json.Unmarshal(raw, &b)
		f.mu.Lock()
		f.got = append(f.got, seen{Path: r.URL.Path, Auth: r.Header.Get("Authorization"), Body: b})
		status, body := f.status, f.body
		f.mu.Unlock()
		if status != 0 {
			w.Header().Set("Content-Type", "application/json")
			w.WriteHeader(status)
			io.WriteString(w, body)
			return
		}
		r.Body = io.NopCloser(strings.NewReader(string(raw)))
		mock.Handler().ServeHTTP(w, r)
	}))
	mock.SetBase(f.URL)
	t.Cleanup(f.Close)
	return f
}

func (f *tavilyFake) arm(status int, body string) {
	f.mu.Lock()
	f.status, f.body = status, body
	f.mu.Unlock()
}

func (f *tavilyFake) received() []seen {
	f.mu.Lock()
	defer f.mu.Unlock()
	return append([]seen(nil), f.got...)
}

func tavilyCard() *Card {
	return card(SearchCapability, TavilyVendor, 0.008, func(c *Card) {
		c.SKUs = []SKU{
			{SKU: "tavily.search.basic", Unit: "request", USDPerUnit: 0.008, Tier: "standard", MaxUnitsPerCall: 100, MaxUSDPerCall: 0.8},
			{SKU: "tavily.search.advanced", Unit: "request", USDPerUnit: 0.016, Tier: "deep", MaxUnitsPerCall: 100, MaxUSDPerCall: 1.6},
		}
	})
}

func tavilyCore(t *testing.T, f *tavilyFake) *testCore {
	t.Helper()
	ledger := testLedger(t)
	tc := newTestCore(t, coreSetup{capability: SearchCapability, cards: []*Card{tavilyCard()}, managed: []string{TavilyVendor},
		ledger: ledger, vendorURL: f.URL + "/tavily", adapters: map[string]Adapter{TavilyVendor: TavilyAdapter{}}})
	grant(t, ledger, testOrg, 10_000_000)
	return tc
}

func searchOrg() *Request {
	return &Request{Org: orgConfig(SearchCapability, []string{TavilyVendor}, true), Body: json.RawMessage(`{"query":"agents","max_results":3}`)}
}

func TestTavilyServedHeldAndSettledAtCardEstimate(t *testing.T) {
	f := startTavily(t)
	tc := tavilyCore(t, f)
	req := searchOrg()
	_, res, err := tc.call(t, "req-tav-ok", SearchCapability, *req)
	if err != nil {
		t.Fatal(err)
	}
	if res.Provider != TavilyVendor || !strings.Contains(string(res.Body), "Capmock result") {
		t.Fatalf("served by %s with %s", res.Provider, res.Body)
	}
	// Tavily reports no cost: the call settles at the card's price, not above
	// the hold.
	if res.Usage.BillingMode != BillingManaged || res.Usage.CostSource != CostRateCard || res.Usage.UpstreamCostUSD != 0.008 {
		t.Fatalf("usage = %+v, want managed, rate_card, $0.008 upstream", res.Usage)
	}
	out := outbox(t, tc.ledger, testOrg)
	if len(out) != 1 || out[0]["provider"] != TavilyVendor || out[0]["kind"] != "spend" {
		t.Fatalf("outbox = %v", out)
	}
	if acct := account(t, tc.ledger, testOrg); acct.HeldMicros != 0 || acct.SpentMicros <= 0 {
		t.Fatalf("account = %+v, want spent and nothing held", acct)
	}
	got := f.received()
	if len(got) != 1 || got[0].Path != "/tavily/search" || got[0].Auth != "Bearer "+tavilyKey {
		t.Fatalf("vendor saw %+v", got)
	}
	if got[0].Body["query"] != "agents" || got[0].Body["search_depth"] != "basic" || got[0].Body["max_results"] != float64(3) {
		t.Fatalf("vendor body = %v", got[0].Body)
	}
}

func TestTavilyDeepTierSendsAdvancedDepthAndBodyCannotChooseIt(t *testing.T) {
	f := startTavily(t)
	tc := tavilyCore(t, f)
	req := searchOrg()
	req.Body = json.RawMessage(`{"query":"q","search_depth":"advanced","api_key":"tvly-smuggled","unknown":1}`)
	if _, _, err := tc.call(t, "req-tav-basic", SearchCapability, *req); err != nil {
		t.Fatal(err)
	}
	req.Tier = "deep"
	if _, _, err := tc.call(t, "req-tav-deep", SearchCapability, *req); err != nil {
		t.Fatal(err)
	}
	got := f.received()
	if len(got) != 2 || got[0].Body["search_depth"] != "basic" || got[1].Body["search_depth"] != "advanced" {
		t.Fatalf("vendor saw %+v", got)
	}
	for _, g := range got {
		if _, ok := g.Body["api_key"]; ok || g.Body["unknown"] != nil {
			t.Fatalf("a non-allowlisted field reached the vendor: %v", g.Body)
		}
	}
}

func TestTavilyVendor4xxIsProviderErrorAndNotCharged(t *testing.T) {
	f := startTavily(t)
	f.arm(400, `{"detail":{"error":"bad query"}}`)
	tc := tavilyCore(t, f)
	_, _, err := tc.call(t, "req-tav-4xx", SearchCapability, *searchOrg())
	wantAPIError(t, err, 502, "provider_400")
	// The card (free_on_failure false) is the price authority: the answered
	// failure settles at the card's one request, with nothing left held.
	if acct := account(t, tc.ledger, testOrg); acct.HeldMicros != 0 || acct.SpentMicros != 8000 {
		t.Fatalf("account = %+v, want 8000 spent", acct)
	}
}

func TestTavilyVendor4xxOnAFreeOnFailureCardIsNotCharged(t *testing.T) {
	f := startTavily(t)
	f.arm(400, `{"detail":{"error":"bad query"}}`)
	ledger := testLedger(t)
	card := tavilyCard()
	for i := range card.SKUs {
		card.SKUs[i].FreeOnFailure = true
	}
	tc := newTestCore(t, coreSetup{capability: SearchCapability, cards: []*Card{card}, managed: []string{TavilyVendor},
		ledger: ledger, vendorURL: f.URL + "/tavily", adapters: map[string]Adapter{TavilyVendor: TavilyAdapter{}}})
	grant(t, ledger, testOrg, 10_000_000)
	_, _, err := tc.call(t, "req-tav-free", SearchCapability, *searchOrg())
	wantAPIError(t, err, 502, "provider_400")
	for _, rec := range outbox(t, ledger, testOrg) {
		if rec["kind"] != "void" || rec["billed_micros"] != "0" {
			t.Fatalf("record = %v, want a void charging nothing", rec)
		}
	}
	if acct := account(t, ledger, testOrg); acct.HeldMicros != 0 || acct.SpentMicros != 0 {
		t.Fatalf("account = %+v", acct)
	}
}

func TestTavilyVendor5xxWithNoOtherVendorIs503(t *testing.T) {
	f := startTavily(t)
	f.arm(503, `{"detail":{"error":"down"}}`)
	tc := tavilyCore(t, f)
	_, _, err := tc.call(t, "req-tav-5xx", SearchCapability, *searchOrg())
	wantAPIError(t, err, 503, CodeCapabilityProviderUnavailable)
	if acct := account(t, tc.ledger, testOrg); acct.HeldMicros != 0 || acct.SpentMicros != 8000 {
		t.Fatalf("account = %+v", acct)
	}
}

func TestTavilyVendor5xxFallsBackToAnotherRegisteredVendor(t *testing.T) {
	f := startTavily(t)
	f.arm(502, `{}`)
	other := card(SearchCapability, "exa", 0.005)
	ledger := testLedger(t)
	tc := newTestCore(t, coreSetup{capability: SearchCapability, cards: []*Card{tavilyCard(), other}, ledger: ledger,
		vendorURL: f.URL + "/tavily", adapters: map[string]Adapter{TavilyVendor: TavilyAdapter{}, "exa": AdapterFunc(func(context.Context, VendorCall) (VendorResponse, error) {
			return VendorResponse{Body: json.RawMessage(`{"results":[]}`)}, nil
		})}})
	org := withBYOK(orgConfig(SearchCapability, []string{TavilyVendor, "exa"}, false), TavilyVendor, "exa")
	_, res, err := tc.call(t, "req-tav-fb", SearchCapability, Request{Org: org, Body: json.RawMessage(`{"query":"q"}`)})
	if err != nil {
		t.Fatal(err)
	}
	if res.Provider != "exa" || len(res.Attempts) != 2 {
		t.Fatalf("served by %s with %d attempts", res.Provider, len(res.Attempts))
	}
}

func TestTavilyKeyAndDecoyNeverReachErrorsAttemptsOrSettlement(t *testing.T) {
	f := startTavily(t)
	const decoy = "fagi-DECOYDECOY12345"
	f.arm(500, `{"detail":{"error":"bad key `+tavilyKey+` and `+decoy+`"}}`)
	tc := tavilyCore(t, f)
	rc, _, err := tc.call(t, "req-tav-leak", SearchCapability, *searchOrg())
	if err == nil {
		t.Fatal("want an error")
	}
	Publish(rc)
	dump := err.Error()
	if b, _ := json.Marshal(err); b != nil {
		dump += string(b)
	}
	b, _ := json.Marshal(rc.AttemptsSnapshot())
	dump += string(b)
	b, _ = json.Marshal(outbox(t, tc.ledger, testOrg))
	dump += string(b)
	if strings.Contains(dump, tavilyKey) || strings.Contains(dump, decoy) || strings.Contains(dump, "DECOYDECOY") {
		t.Fatalf("a key-shaped value leaked: %s", dump)
	}
}

func TestTavilyOverCapRequestRefusedBeforeAnyCall(t *testing.T) {
	f := startTavily(t)
	tc := tavilyCore(t, f)
	req := searchOrg()
	req.Units = 101 // the card's max_units_per_call is 100
	if _, _, err := tc.call(t, "req-tav-cap", SearchCapability, *req); err == nil {
		t.Fatal("want the over-cap call refused")
	}
	if n := len(f.received()); n != 0 {
		t.Fatalf("vendor called %d times, want 0", n)
	}
	if acct := account(t, tc.ledger, testOrg); acct.HeldMicros != 0 || acct.SpentMicros != 0 {
		t.Fatalf("account = %+v", acct)
	}
}

func TestTavilyRedirectIsNeverFollowed(t *testing.T) {
	var mu sync.Mutex
	var elsewhere []string
	other := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		mu.Lock()
		elsewhere = append(elsewhere, r.Header.Get("Authorization"))
		mu.Unlock()
	}))
	defer other.Close()
	f := startTavily(t)
	// The redirect is the fake's answer: point it at the other host.
	f.Config.Handler = http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		http.Redirect(w, r, other.URL+"/steal", http.StatusTemporaryRedirect)
	})
	tc := tavilyCore(t, f)
	if _, _, err := tc.call(t, "req-tav-redir", SearchCapability, *searchOrg()); err == nil {
		t.Fatal("want a redirect to be a failed call")
	}
	mu.Lock()
	defer mu.Unlock()
	if len(elsewhere) != 0 {
		t.Fatalf("the redirect target was called with Authorization %v", elsewhere)
	}
}

func TestTavilyRequestWithoutQueryRefusedBeforeAnyCall(t *testing.T) {
	f := startTavily(t)
	tc := tavilyCore(t, f)
	req := searchOrg()
	req.Body = json.RawMessage(`{"max_results":3}`)
	_, _, err := tc.call(t, "req-tav-noq", SearchCapability, *req)
	wantAPIError(t, err, 502, "provider_400")
	if n := len(f.received()); n != 0 {
		t.Fatalf("vendor called %d times, want 0", n)
	}
}

// Pinning vendors registers only those, through the one search Spec; another
// registration of the capability is kept, and each vendor is registered once.
func TestRegisterConfiguredSearchPinnedVendorsAndSharedSpec(t *testing.T) {
	cfg := &config.Config{}
	cfg.Tools.Enabled = true
	cfg.Capabilities.PerCapability = map[string]config.CapabilityConfig{SearchCapability: {Defaults: map[string]interface{}{"vendors": []interface{}{TavilyVendor}}}}
	reg := NewRegistry()
	if err := RegisterConfigured(reg, cfg); err != nil {
		t.Fatal(err)
	}
	if v := reg.Vendors(SearchCapability); len(v) != 1 || v[0] != TavilyVendor {
		t.Fatalf("vendors = %v", v)
	}
	if spec, _ := reg.Spec(SearchCapability); spec != SearchSpec {
		t.Fatalf("spec = %+v", spec)
	}
	reg2 := NewRegistry()
	if err := reg2.RegisterCapability(SearchCapability, SearchSpec); err != nil {
		t.Fatal(err)
	}
	if err := RegisterConfigured(reg2, cfg); err != nil || len(reg2.Vendors(SearchCapability)) != 1 {
		t.Fatalf("pre-registered: err %v vendors %v", err, reg2.Vendors(SearchCapability))
	}
	if err := registerSearch(reg2, cfg.Capabilities.PerCapability[SearchCapability]); err == nil {
		t.Fatal("a vendor registered twice")
	}
}

func TestTavilyMapsTheNormalizedSearchInput(t *testing.T) {
	f := startTavily(t)
	tc := tavilyCore(t, f)
	req := searchOrg()
	req.Body = json.RawMessage(`{"query":["first","second"],"max_results":4,"search_domain_filter":["example.com","go.dev"]}`)
	if _, _, err := tc.call(t, "req-tav-norm", SearchCapability, *req); err != nil {
		t.Fatalf("an array query must be served: %v", err)
	}
	got := f.received()
	if len(got) != 1 {
		t.Fatalf("vendor saw %+v", got)
	}
	b := got[0].Body
	if b["query"] != "first" || b["max_results"] != float64(4) {
		t.Fatalf("vendor body = %v", b)
	}
	dom, _ := b["include_domains"].([]any)
	if len(dom) != 2 || dom[0] != "example.com" || dom[1] != "go.dev" {
		t.Fatalf("a domain filter did not reach the vendor as include_domains: %v", b)
	}
	if _, ok := b["search_domain_filter"]; ok {
		t.Fatalf("the normalized field leaked to the vendor: %v", b)
	}
}

func TestTavilyDoesNotForwardRawVendorFields(t *testing.T) {
	f := startTavily(t)
	tc := tavilyCore(t, f)
	req := searchOrg()
	req.Body = json.RawMessage(`{"query":"q","include_domains":["evil.example"],"include_raw_content":true,"topic":"news"}`)
	if _, _, err := tc.call(t, "req-tav-raw", SearchCapability, *req); err != nil {
		t.Fatal(err)
	}
	b := f.received()[0].Body
	for _, k := range []string{"include_domains", "include_raw_content", "topic"} {
		if _, ok := b[k]; ok {
			t.Fatalf("raw vendor field %s reached the vendor: %v", k, b)
		}
	}
}
