package capability

import (
	"bytes"
	"context"
	"encoding/json"
	"io"
	"log/slog"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync"
	"testing"

	"github.com/futureagi/agentcc-gateway/cmd/agentcc-capmock/capmock"
	"github.com/futureagi/agentcc-gateway/internal/config"
	"os"
)

func firecrawlCard(t *testing.T) *Card {
	t.Helper()
	raw, err := os.ReadFile(repoPath("agentcc-gateway", "catalog", "tools", "fetch", "firecrawl.json"))
	if err != nil {
		t.Fatal(err)
	}
	cards, err := CardsFromJSON(raw)
	if err != nil || len(cards) != 1 {
		t.Fatalf("firecrawl card: %v", err)
	}
	return cards[0]
}

type mockHarness struct {
	srv *httptest.Server
}

func startCapmock(t *testing.T) *mockHarness {
	t.Helper()
	m := capmock.New("http://placeholder")
	srv := httptest.NewServer(m.Handler())
	t.Cleanup(srv.Close)
	m.SetBase(srv.URL)
	return &mockHarness{srv: srv}
}

func (h *mockHarness) arm(t *testing.T, behavior string) {
	t.Helper()
	body, _ := json.Marshal(map[string]any{"fake": "firecrawl", "behavior": behavior})
	resp, err := http.Post(h.srv.URL+"/__arm", "application/json", bytes.NewReader(body))
	if err != nil || resp.StatusCode != 200 {
		t.Fatalf("arm %q: %v %v", behavior, err, resp)
	}
	resp.Body.Close()
}

func (h *mockHarness) received(t *testing.T) []map[string]any {
	t.Helper()
	resp, err := http.Get(h.srv.URL + "/__received?fake=firecrawl")
	if err != nil {
		t.Fatal(err)
	}
	defer resp.Body.Close()
	var doc struct {
		Received []map[string]any `json:"received"`
	}
	raw, _ := io.ReadAll(resp.Body)
	if err := json.Unmarshal(raw, &doc); err != nil {
		t.Fatalf("received: %v: %s", err, raw)
	}
	return doc.Received
}

func fetchBody(url string) json.RawMessage {
	b, _ := json.Marshal(map[string]any{"url": url})
	return b
}

func firecrawlCore(t *testing.T, h *mockHarness, extra ...*Card) *testCore {
	t.Helper()
	ledger := testLedger(t)
	cards := append([]*Card{firecrawlCard(t)}, extra...)
	adapters := map[string]Adapter{FirecrawlVendor: FirecrawlAdapter{Client: http.DefaultClient}}
	tc := newTestCore(t, coreSetup{capability: FetchCapability, cards: cards, managed: []string{FirecrawlVendor}, ledger: ledger,
		markupBps: 500, adapters: adapters, vendorURL: h.srv.URL + "/firecrawl"})
	grant(t, ledger, testOrg, 1_000_000)
	return tc
}

func TestFirecrawlManagedServedHeldThenSettled(t *testing.T) {
	h := startCapmock(t)
	tc := firecrawlCore(t, h)
	org := orgConfig(FetchCapability, []string{FirecrawlVendor}, true)
	_, res, err := tc.call(t, "req-fc-1", FetchCapability, Request{Org: org, Body: fetchBody("https://example.com/capmock")})
	if err != nil {
		t.Fatal(err)
	}
	var body map[string]any
	if err := json.Unmarshal(res.Body, &body); err != nil || body["markdown"] == "" || body["provider"] != FirecrawlVendor {
		t.Fatalf("body = %s (%v)", res.Body, err)
	}
	if res.Usage.BillingMode != BillingManaged || len(res.Usage.Units) != 1 || res.Usage.Units[0].Count != 1 || res.Usage.Units[0].SKU != "firecrawl.page" {
		t.Fatalf("usage = %+v", res.Usage)
	}
	out := outbox(t, tc.ledger, testOrg)
	if len(out) != 1 || out[0]["kind"] != "spend" || out[0]["provider"] != FirecrawlVendor || out[0]["billed_micros"] == "0" {
		t.Fatalf("outbox = %v, want one firecrawl spend", out)
	}
	// 1 page at $0.00083 with the 5% markup: 871.5 -> 871 micros, under the hold.
	if out[0]["billed_micros"] != "871" {
		t.Fatalf("billed %s micros, want 872", out[0]["billed_micros"])
	}
	if acct := account(t, tc.ledger, testOrg); acct.HeldMicros != 0 || acct.SpentMicros != 871 {
		t.Fatalf("account = %+v, want 871 spent and nothing held", acct)
	}
	rec := h.received(t)
	if len(rec) != 1 || rec[0]["path"] != "/firecrawl/v2/scrape" {
		t.Fatalf("vendor saw %v", rec)
	}
}

func TestFirecrawlRequestMapsOnlyKnownFields(t *testing.T) {
	var got map[string]any
	var auth string
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		auth = r.Header.Get("Authorization")
		json.NewDecoder(r.Body).Decode(&got)
		w.Write([]byte(`{"success":true,"data":{"markdown":"x","metadata":{"creditsUsed":1}}}`))
	}))
	defer srv.Close()
	call := VendorCall{Vendor: FirecrawlVendor, SKU: SKU{SKU: "firecrawl.page"}, Client: srv.Client(),
		Credential: Credential{APIKey: "fc-synthetic-key-123456", BaseURL: srv.URL},
		Request:    Request{Body: json.RawMessage(`{"url":"https://example.com","format":"html","jsonOptions":{"prompt":"x"},"actions":[1]}`)}}
	if _, err := (FirecrawlAdapter{}).Call(context.Background(), call); err != nil {
		t.Fatal(err)
	}
	if auth != "Bearer fc-synthetic-key-123456" {
		t.Fatalf("auth header = %q", auth)
	}
	if len(got) != 2 || got["url"] != "https://example.com" || got["formats"].([]any)[0] != "html" {
		t.Fatalf("vendor body = %v, want only url and formats", got)
	}
}

func TestFirecrawlVendor4xxIsProviderError(t *testing.T) {
	h := startCapmock(t)
	tc := firecrawlCore(t, h)
	h.arm(t, "status:422")
	_, _, err := tc.call(t, "req-fc-422", FetchCapability, Request{Org: orgConfig(FetchCapability, []string{FirecrawlVendor}, true), Body: fetchBody("https://example.com")})
	apiErr, ok := err.(interface{ Error() string })
	if !ok || err == nil {
		t.Fatal("a vendor 4xx served")
	}
	if !strings.Contains(apiErr.Error(), "422") && !strings.Contains(strings.ToLower(apiErr.Error()), "provider") {
		t.Fatalf("error = %v", err)
	}
	if acct := account(t, tc.ledger, testOrg); acct.HeldMicros != 0 {
		t.Fatalf("hold left open: %+v", acct)
	}
	// the card bills failures (free_on_failure false), settled once at the estimate
	if out := outbox(t, tc.ledger, testOrg); len(out) != 1 {
		t.Fatalf("outbox = %v, want exactly one record", out)
	}
}

func TestFirecrawl5xxNoFallbackVendorIs503(t *testing.T) {
	h := startCapmock(t)
	tc := firecrawlCore(t, h)
	h.arm(t, "status:500")
	_, _, err := tc.call(t, "req-fc-500", FetchCapability, Request{Org: orgConfig(FetchCapability, []string{FirecrawlVendor}, true), Body: fetchBody("https://example.com")})
	wantAPIError(t, err, http.StatusServiceUnavailable, "capability_provider_unavailable")
	if acct := account(t, tc.ledger, testOrg); acct.HeldMicros != 0 {
		t.Fatalf("hold left open: %+v", acct)
	}
}

func TestFirecrawl5xxFallsBackToAnotherVendorWhenBYOK(t *testing.T) {
	h := startCapmock(t)
	other := card(FetchCapability, "jina", 0.001)
	ledger := testLedger(t)
	served := AdapterFunc(func(context.Context, VendorCall) (VendorResponse, error) {
		return VendorResponse{Body: json.RawMessage(`{"provider":"jina"}`)}, nil
	})
	tc := newTestCore(t, coreSetup{capability: FetchCapability, cards: []*Card{firecrawlCard(t), other}, ledger: ledger,
		adapters:  map[string]Adapter{FirecrawlVendor: FirecrawlAdapter{Client: http.DefaultClient}, "jina": served},
		vendorURL: h.srv.URL + "/firecrawl"})
	h.arm(t, "status:500")
	org := withBYOK(orgConfig(FetchCapability, []string{FirecrawlVendor, "jina"}, false), FirecrawlVendor, "jina")
	_, res, err := tc.call(t, "req-fc-fb", FetchCapability, Request{Org: org, Body: fetchBody("https://example.com")})
	if err != nil || res.Provider != "jina" {
		t.Fatalf("provider %q, err %v; want fallback to jina", res.Provider, err)
	}
}

func TestFirecrawlOverCapRefusedBeforeAnyCall(t *testing.T) {
	h := startCapmock(t)
	tc := firecrawlCore(t, h)
	_, _, err := tc.call(t, "req-fc-cap", FetchCapability, Request{Org: orgConfig(FetchCapability, []string{FirecrawlVendor}, true), Units: 1001, Body: fetchBody("https://example.com")})
	wantAPIError(t, err, http.StatusBadRequest, "units_out_of_bounds")
	if n := len(h.received(t)); n != 0 {
		t.Fatalf("vendor saw %d calls, want 0", n)
	}
	if out := outbox(t, tc.ledger, testOrg); len(out) != 0 {
		t.Fatalf("outbox = %v", out)
	}
}

// A vendor error body that echoes the key and a key-shaped decoy reaches no
// error, log line or settlement record.
func TestFirecrawlKeyNeverLeaksFromVendorErrorBody(t *testing.T) {
	key, decoy := "fagi-test-"+FirecrawlVendor, "fagi-DECOYDECOY123456"
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.WriteHeader(http.StatusBadRequest)
		w.Write([]byte(`{"error":"bad key ` + key + ` and ` + decoy + `"}`))
	}))
	defer srv.Close()
	var mu sync.Mutex
	var logs bytes.Buffer
	prev := slog.Default()
	slog.SetDefault(slog.New(slog.NewTextHandler(&lockedWriter{&mu, &logs}, &slog.HandlerOptions{Level: slog.LevelDebug})))
	defer slog.SetDefault(prev)

	ledger := testLedger(t)
	tc := newTestCore(t, coreSetup{capability: FetchCapability, cards: []*Card{firecrawlCard(t)}, managed: []string{FirecrawlVendor}, ledger: ledger,
		markupBps: 500, adapters: map[string]Adapter{FirecrawlVendor: FirecrawlAdapter{Client: http.DefaultClient}}, vendorURL: srv.URL})
	grant(t, ledger, testOrg, 1_000_000)
	rc, _, err := tc.call(t, "req-fc-key", FetchCapability, Request{Org: orgConfig(FetchCapability, []string{FirecrawlVendor}, true), Body: fetchBody("https://example.com")})
	if err == nil {
		t.Fatal("expected an error")
	}
	var seen strings.Builder
	seen.WriteString(err.Error())
	if apiErr, ok := err.(interface{ Error() string }); ok {
		seen.WriteString(apiErr.Error())
	}
	for _, a := range rc.AttemptsSnapshot() {
		j, _ := json.Marshal(a)
		seen.Write(j)
	}
	j, _ := json.Marshal(outbox(t, ledger, testOrg))
	seen.Write(j)
	mu.Lock()
	seen.WriteString(logs.String())
	mu.Unlock()
	for _, secret := range []string{key, decoy} {
		if strings.Contains(seen.String(), secret) {
			t.Fatalf("%q leaked: %s", secret, seen.String())
		}
	}
}

type lockedWriter struct {
	mu *sync.Mutex
	w  io.Writer
}

func (l *lockedWriter) Write(p []byte) (int, error) {
	l.mu.Lock()
	defer l.mu.Unlock()
	return l.w.Write(p)
}

func TestFirecrawlRefusesBadURLWithoutCallingVendor(t *testing.T) {
	called := false
	srv := httptest.NewServer(http.HandlerFunc(func(http.ResponseWriter, *http.Request) { called = true }))
	defer srv.Close()
	for _, u := range []string{"", "ftp://example.com", "https://user:pw@example.com", "javascript:alert(1)", "https://" + strings.Repeat("a", 3000)} {
		_, err := (FirecrawlAdapter{Client: srv.Client()}).Call(context.Background(), VendorCall{
			Credential: Credential{APIKey: "k", BaseURL: srv.URL}, Request: Request{Body: fetchBody(u)}})
		ve, ok := err.(*VendorError)
		if !ok || ve.Status != http.StatusBadRequest {
			t.Fatalf("url %.30q: err = %v", u, err)
		}
	}
	if called {
		t.Fatal("vendor called for an invalid url")
	}
}

func TestFirecrawlDoesNotFollowRedirects(t *testing.T) {
	var elsewhere bool
	other := httptest.NewServer(http.HandlerFunc(func(http.ResponseWriter, *http.Request) { elsewhere = true }))
	defer other.Close()
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		http.Redirect(w, r, other.URL, http.StatusTemporaryRedirect)
	}))
	defer srv.Close()
	_, err := (FirecrawlAdapter{Client: srv.Client()}).Call(context.Background(), VendorCall{
		Credential: Credential{APIKey: "k-secret", BaseURL: srv.URL}, Request: Request{Body: fetchBody("https://example.com")}})
	if ve, ok := err.(*VendorError); !ok || ve.Status != http.StatusTemporaryRedirect {
		t.Fatalf("err = %v, want the 307 as the answer", err)
	}
	if elsewhere {
		t.Fatal("redirect followed")
	}
}

func TestFirecrawlVendorReportedFailureIs502(t *testing.T) {
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Write([]byte(`{"success":false,"error":"blocked"}`))
	}))
	defer srv.Close()
	_, err := (FirecrawlAdapter{Client: srv.Client()}).Call(context.Background(), VendorCall{
		Credential: Credential{APIKey: "k", BaseURL: srv.URL}, Request: Request{Body: fetchBody("https://example.com")}})
	if ve, ok := err.(*VendorError); !ok || ve.Status != http.StatusBadGateway {
		t.Fatalf("err = %v, want 502", err)
	}
}

func TestRegisterConfiguredFetchFirecrawl(t *testing.T) {
	cfg := &config.Config{}
	cfg.Capabilities.PerCapability = map[string]config.CapabilityConfig{FetchCapability: {}}
	reg := NewRegistry()
	if err := RegisterConfigured(reg, cfg); err != nil || len(reg.Capabilities()) != 0 {
		t.Fatalf("tools disabled registered %v (%v)", reg.Capabilities(), err)
	}
	cfg.Tools.Enabled = true
	if err := RegisterConfigured(reg, cfg); err != nil {
		t.Fatal(err)
	}
	if got := reg.Vendors(FetchCapability); len(got) != 2 || got[0] != FirecrawlVendor || got[1] != JinaVendor {
		t.Fatalf("vendors = %v", got)
	}
	// another fetch adapter registering the same capability first is compatible
	reg2 := NewRegistry()
	if err := reg2.RegisterCapability(FetchCapability, fetchSpec); err != nil {
		t.Fatal(err)
	}
	if err := RegisterConfigured(reg2, cfg); err != nil {
		t.Fatalf("merge with an existing fetch registration: %v", err)
	}
	// no fetch config, nothing registered
	reg3 := NewRegistry()
	if err := RegisterConfigured(reg3, &config.Config{Tools: config.ToolsConfig{Enabled: true}}); err != nil || len(reg3.Capabilities()) != 0 {
		t.Fatalf("registered without capabilities.fetch: %v %v", reg3.Capabilities(), err)
	}
}
