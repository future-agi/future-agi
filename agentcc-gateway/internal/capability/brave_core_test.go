package capability

import (
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"

	"github.com/futureagi/agentcc-gateway/cmd/agentcc-capmock/capmock"
	"github.com/futureagi/agentcc-gateway/internal/config"
)

// Brave search through the capability core, against the capability mock's
// brave fake (no real key, no real call). The card is Brave's real card with
// managed resale admitted, so the hold and settlement path runs.
type braveRig struct {
	*testCore
	mock *capmock.Mock
	srv  *httptest.Server
}

func newBraveRig(t *testing.T, withEchoFallback bool) *braveRig {
	t.Helper()
	mock := capmock.New("")
	srv := httptest.NewServer(mock.Handler())
	t.Cleanup(srv.Close)
	mock.SetBase(srv.URL)
	brave := card("search", "brave", 0.005, func(c *Card) {
		c.SKUs = []SKU{{SKU: "brave.search.web", Unit: "request", USDPerUnit: 0.005, MaxUnitsPerCall: 100, MaxUSDPerCall: 0.5}}
	})
	cards := []*Card{brave}
	managed := []string{"brave"}
	adapter, err := NewSearchAdapterAt("brave", srv.URL+"/brave", srv.Client())
	if err != nil {
		t.Fatal(err)
	}
	adapters := map[string]Adapter{"brave": adapter}
	if withEchoFallback {
		cards = append(cards, card("search", "echo-b", 0.001))
		managed = append(managed, "echo-b")
	}
	ledger := testLedger(t)
	grant(t, ledger, testOrg, 1_000_000)
	tc := newTestCore(t, coreSetup{capability: "search", cards: cards, managed: managed, ledger: ledger, markupBps: 500, adapters: adapters})
	return &braveRig{testCore: tc, mock: mock, srv: srv}
}

func (r *braveRig) arm(t *testing.T, behavior string) {
	t.Helper()
	resp, err := http.Post(r.srv.URL+"/__arm", "application/json", strings.NewReader(`{"fake":"brave","behavior":"`+behavior+`","calls":0}`))
	if err != nil || resp.StatusCode != 200 {
		t.Fatalf("arm %s: %v %v", behavior, err, resp)
	}
	resp.Body.Close()
}

func braveBody(q string, n int) json.RawMessage {
	b, _ := json.Marshal(map[string]any{"query": q, "max_results": n})
	return b
}

func braveCalls(t *testing.T, r *braveRig) int {
	t.Helper()
	resp, err := http.Get(r.srv.URL + "/__received")
	if err != nil {
		t.Fatal(err)
	}
	defer resp.Body.Close()
	var got struct {
		Received []struct {
			Fake string `json:"fake"`
		} `json:"received"`
	}
	_ = json.NewDecoder(resp.Body).Decode(&got)
	n := 0
	for _, x := range got.Received {
		if x.Fake == "brave" {
			n++
		}
	}
	return n
}

// RED: a successful call is served by brave, held, then settled at the card's
// estimate (the vendor reports no cost), never above the hold.
func TestBraveCoreServedHeldSettled(t *testing.T) {
	logs := captureLogs(t)
	r := newBraveRig(t, false)
	org := orgConfig("search", []string{"brave"}, true)
	_, res, err := r.call(t, "req-brave-ok", "search", Request{Org: org, Body: braveBody("gateways", 3)})
	if err != nil {
		t.Fatal(err)
	}
	if res.Provider != "brave" || res.Usage.CostSource == CostVendorReported || res.Usage.UpstreamCostUSD != 0.005 {
		t.Fatalf("result = provider %s usage %+v, want brave at the card estimate 0.005", res.Provider, res.Usage)
	}
	if !strings.Contains(string(res.Body), "Capmock result") {
		t.Fatalf("body = %s", res.Body)
	}
	acct := account(t, r.ledger, testOrg)
	if acct.HeldMicros != 0 || acct.SpentMicros != 5250 {
		t.Fatalf("account = %+v, want nothing held and 5250 micros spent (0.005 + 5%% markup)", acct)
	}
	out := outbox(t, r.ledger, testOrg)
	if len(out) != 1 || out[0]["provider"] != "brave" || out[0]["billed_micros"] != "5250" {
		t.Fatalf("outbox = %v", out)
	}
	if strings.Contains(logs.String(), "fagi-test-brave") {
		t.Fatalf("the managed key is in the logs:\n%s", logs.String())
	}
}

// RED: a vendor 4xx is a provider error with no charge (the call is not
// billable on failure) and nothing stays held.
func TestBraveCoreVendor4xxNoCharge(t *testing.T) {
	r := newBraveRig(t, false)
	r.arm(t, "status:422")
	org := orgConfig("search", []string{"brave"}, true)
	_, _, err := r.call(t, "req-brave-4xx", "search", Request{Org: org, Body: braveBody("gateways", 3)})
	if err == nil {
		t.Fatal("a vendor 422 was served")
	}
	if strings.Contains(err.Error(), "capmock") {
		t.Fatalf("vendor error body leaked: %v", err)
	}
	if acct := account(t, r.ledger, testOrg); acct.HeldMicros != 0 {
		t.Fatalf("a hold is left after a 4xx: %+v", acct)
	}
}

// RED: a vendor 5xx with no other vendor is 503 capability_provider_unavailable.
func TestBraveCore5xxNoFallback503(t *testing.T) {
	r := newBraveRig(t, false)
	r.arm(t, "status:503")
	org := orgConfig("search", []string{"brave"}, true)
	_, _, err := r.call(t, "req-brave-5xx", "search", Request{Org: org, Body: braveBody("gateways", 3)})
	wantAPIError(t, err, http.StatusServiceUnavailable, CodeCapabilityProviderUnavailable)
	// Brave's card is not free_on_failure, so the settled amount follows the
	// card's rules; what must hold is that nothing stays held.
	if acct := account(t, r.ledger, testOrg); acct.HeldMicros != 0 || acct.SpentMicros > 5250 {
		t.Fatalf("account after a failed call = %+v", acct)
	}
}

// RED: a vendor 5xx on the org's own key falls back to the next registered
// vendor (a managed call never falls back).
func TestBraveCore5xxFallsBack(t *testing.T) {
	r := newBraveRig(t, true)
	r.arm(t, "status:500")
	org := withBYOK(orgConfig("search", []string{"brave", "echo-b"}, true), "brave", "echo-b")
	_, res, err := r.call(t, "req-brave-fb", "search", Request{Org: org, Body: braveBody("gateways", 3)})
	if err != nil {
		t.Fatal(err)
	}
	if res.Provider != "echo-b" || len(res.Attempts) != 2 {
		t.Fatalf("provider %s, %d attempts, want echo-b after brave's 500", res.Provider, len(res.Attempts))
	}
}

// RED: a request over the card's max units is refused before any vendor call.
func TestBraveCoreOverCapRefusedBeforeCall(t *testing.T) {
	r := newBraveRig(t, false)
	org := orgConfig("search", []string{"brave"}, true)
	_, _, err := r.call(t, "req-brave-cap", "search", Request{Org: org, Units: 101, Body: braveBody("gateways", 3)})
	if err == nil {
		t.Fatal("an over-cap request was served")
	}
	if n := braveCalls(t, r); n != 0 {
		t.Fatalf("brave was called %d times for a refused request", n)
	}
	if acct := account(t, r.ledger, testOrg); acct.HeldMicros != 0 || acct.SpentMicros != 0 {
		t.Fatalf("account = %+v", acct)
	}
}

// RED: a planted key and a key-shaped decoy in the vendor's error body reach
// no log line, error, attempt or settlement record.
func TestBraveCoreKeyAndDecoyNeverLeak(t *testing.T) {
	logs := captureLogs(t)
	vendor := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
		w.WriteHeader(500)
		w.Write([]byte(`{"error":"bad token ` + plantedKey + ` and ` + decoyKey + `"}`))
	}))
	t.Cleanup(vendor.Close)
	adapter, err := NewSearchAdapterAt("brave", vendor.URL, vendor.Client())
	if err != nil {
		t.Fatal(err)
	}
	brave := card("search", "brave", 0.005)
	ledger := testLedger(t)
	grant(t, ledger, testOrg, 1_000_000)
	tc := newTestCore(t, coreSetup{capability: "search", cards: []*Card{brave}, managed: []string{"brave"}, ledger: ledger,
		adapters: map[string]Adapter{"brave": adapter}})
	// the operator key is the planted one
	tc.opts.Credentials = ConfigCredentials{Operator: map[string]config.ProviderConfig{"brave": {BaseURL: vendor.URL, APIKey: plantedKey, Managed: true}}}
	org := orgConfig("search", []string{"brave"}, true)
	rc, _, callErr := tc.call(t, "req-brave-leak", "search", Request{Org: org, Body: braveBody("gateways", 3)})
	if callErr == nil {
		t.Fatal("a vendor 500 was served")
	}
	call, _ := CallOf(rc)
	dump := callErr.Error() + logs.String()
	if b, err := json.Marshal(call.attemptsCopy()); err == nil {
		dump += string(b)
	}
	if b, err := json.Marshal(callErr); err == nil {
		dump += string(b)
	}
	for _, rec := range outbox(t, ledger, testOrg) {
		b, _ := json.Marshal(rec)
		dump += string(b)
	}
	for _, secret := range []string{plantedKey, decoyKey} {
		if strings.Contains(dump, secret) {
			t.Fatalf("%q leaked:\n%s", secret, dump)
		}
	}
}
