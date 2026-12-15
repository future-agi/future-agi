package capability

import (
	"bytes"
	"context"
	"encoding/json"
	"io"
	"log/slog"
	"net/http"
	"net/http/httptest"
	"os"
	"strings"
	"sync"
	"testing"

	"github.com/futureagi/agentcc-gateway/cmd/agentcc-capmock/capmock"
	"github.com/futureagi/agentcc-gateway/internal/config"
)

func jinaCard(t *testing.T) *Card {
	t.Helper()
	raw, err := os.ReadFile(repoPath("agentcc-gateway", "catalog", "tools", "fetch", "jina.json"))
	if err != nil {
		t.Fatal(err)
	}
	cards, err := CardsFromJSON(raw)
	if err != nil || len(cards) != 1 {
		t.Fatalf("jina card: %v", err)
	}
	return cards[0]
}

type jinaMock struct{ srv *httptest.Server }

func startJinaMock(t *testing.T) *jinaMock {
	t.Helper()
	m := capmock.New("http://placeholder")
	srv := httptest.NewServer(m.Handler())
	t.Cleanup(srv.Close)
	m.SetBase(srv.URL)
	return &jinaMock{srv: srv}
}

func (h *jinaMock) arm(t *testing.T, behavior string) {
	t.Helper()
	body, _ := json.Marshal(map[string]any{"fake": "jina", "behavior": behavior})
	resp, err := http.Post(h.srv.URL+"/__arm", "application/json", bytes.NewReader(body))
	if err != nil || resp.StatusCode != 200 {
		t.Fatalf("arm %q: %v %v", behavior, err, resp)
	}
	resp.Body.Close()
}

func (h *jinaMock) received(t *testing.T) []map[string]any {
	t.Helper()
	resp, err := http.Get(h.srv.URL + "/__received?fake=jina")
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

func jinaBody(url string) json.RawMessage {
	b, _ := json.Marshal(map[string]any{"url": url})
	return b
}

func jinaCore(t *testing.T, h *jinaMock, extra ...*Card) *testCore {
	t.Helper()
	ledger := testLedger(t)
	adapters := map[string]Adapter{JinaVendor: JinaAdapter{Client: http.DefaultClient}}
	return newTestCore(t, coreSetup{capability: FetchCapability, cards: append([]*Card{jinaCard(t)}, extra...), ledger: ledger,
		adapters: adapters, vendorURL: h.srv.URL + "/jina"})
}

func TestJinaByokServedFreeAtCard(t *testing.T) {
	h := startJinaMock(t)
	tc := jinaCore(t, h)
	org := withBYOK(orgConfig(FetchCapability, []string{JinaVendor}, false), JinaVendor)
	_, res, err := tc.call(t, "req-jina-1", FetchCapability, Request{Org: org, Body: jinaBody("https://example.com/page")})
	if err != nil {
		t.Fatal(err)
	}
	var body map[string]any
	if err := json.Unmarshal(res.Body, &body); err != nil || body["markdown"] != "Example page text." || body["provider"] != JinaVendor || body["url"] != "https://example.com/page" {
		t.Fatalf("body = %s (%v)", res.Body, err)
	}
	if res.Usage.BillingMode != BillingBYOK || res.Usage.ChargedUSD != 0 || len(res.Usage.Units) != 1 || res.Usage.Units[0].SKU != "jina.reader" || res.Usage.Units[0].Count != 1 {
		t.Fatalf("usage = %+v, want byok, $0 charged, one jina.reader request", res.Usage)
	}
	if out := outbox(t, tc.ledger, testOrg); len(out) != 0 {
		t.Fatalf("outbox = %v, want nothing for byok", out)
	}
	rec := h.received(t)
	if len(rec) != 1 || !strings.HasPrefix(rec[0]["path"].(string), "/jina/https:") {
		t.Fatalf("vendor saw %v", rec)
	}
}

// The card is byok_only: a managed call is never made and the vendor never sees it.
func TestJinaManagedRefusedByCard(t *testing.T) {
	h := startJinaMock(t)
	ledger := testLedger(t)
	tc := newTestCore(t, coreSetup{capability: FetchCapability, cards: []*Card{jinaCard(t)}, managed: []string{JinaVendor}, ledger: ledger,
		adapters: map[string]Adapter{JinaVendor: JinaAdapter{Client: http.DefaultClient}}, vendorURL: h.srv.URL + "/jina"})
	grant(t, ledger, testOrg, 1_000_000)
	_, _, err := tc.call(t, "req-jina-m", FetchCapability, Request{Org: orgConfig(FetchCapability, []string{JinaVendor}, true), Body: jinaBody("https://example.com")})
	if err == nil {
		t.Fatal("a byok_only vendor served a managed call")
	}
	if n := len(h.received(t)); n != 0 {
		t.Fatalf("vendor saw %d calls, want 0", n)
	}
}

func TestJinaRequestMapsOnlyKnownFields(t *testing.T) {
	var path, accept, format, auth string
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		path, accept, format, auth = r.URL.Path, r.Header.Get("Accept"), r.Header.Get("X-Return-Format"), r.Header.Get("Authorization")
		if r.ContentLength > 0 || len(r.Header.Values("X-Engine")) > 0 {
			t.Error("unmapped input reached the vendor")
		}
		w.Write([]byte(`{"code":200,"data":{"content":"c"}}`))
	}))
	defer srv.Close()
	call := VendorCall{Credential: Credential{APIKey: "jina_synthetic_key_123456", BaseURL: srv.URL}, Client: srv.Client(),
		Request: Request{Body: json.RawMessage(`{"url":"https://example.com/a","format":"html","engine":"browser"}`)}}
	res, err := (JinaAdapter{}).Call(context.Background(), call)
	if err != nil {
		t.Fatal(err)
	}
	if path != "/https://example.com/a" || accept != "application/json" || format != "html" || auth != "Bearer jina_synthetic_key_123456" {
		t.Fatalf("vendor saw path %q accept %q format %q auth %q", path, accept, format, auth)
	}
	if !strings.Contains(string(res.Body), `"html":"c"`) {
		t.Fatalf("body = %s", res.Body)
	}
}

func TestJinaVendor4xxIsProviderError(t *testing.T) {
	h := startJinaMock(t)
	tc := jinaCore(t, h)
	h.arm(t, "status:422")
	org := withBYOK(orgConfig(FetchCapability, []string{JinaVendor}, false), JinaVendor)
	_, _, err := tc.call(t, "req-jina-422", FetchCapability, Request{Org: org, Body: jinaBody("https://example.com")})
	if err == nil || !strings.Contains(err.Error(), "422") {
		t.Fatalf("error = %v, want the vendor's 422 as a provider error", err)
	}
	if out := outbox(t, tc.ledger, testOrg); len(out) != 0 {
		t.Fatalf("outbox = %v, want nothing charged", out)
	}
}

func TestJina5xxNoFallbackVendorIs503(t *testing.T) {
	h := startJinaMock(t)
	tc := jinaCore(t, h)
	h.arm(t, "status:500")
	org := withBYOK(orgConfig(FetchCapability, []string{JinaVendor}, false), JinaVendor)
	_, _, err := tc.call(t, "req-jina-500", FetchCapability, Request{Org: org, Body: jinaBody("https://example.com")})
	wantAPIError(t, err, http.StatusServiceUnavailable, "capability_provider_unavailable")
}

func TestJina5xxFallsBackToAnotherVendor(t *testing.T) {
	h := startJinaMock(t)
	other := card(FetchCapability, "other-fetch", 0.001)
	served := AdapterFunc(func(context.Context, VendorCall) (VendorResponse, error) {
		return VendorResponse{Body: json.RawMessage(`{"provider":"other-fetch"}`)}, nil
	})
	tc := newTestCore(t, coreSetup{capability: FetchCapability, cards: []*Card{jinaCard(t), other}, ledger: testLedger(t),
		adapters:  map[string]Adapter{JinaVendor: JinaAdapter{Client: http.DefaultClient}, "other-fetch": served},
		vendorURL: h.srv.URL + "/jina"})
	h.arm(t, "status:500")
	org := withBYOK(orgConfig(FetchCapability, []string{JinaVendor, "other-fetch"}, false), JinaVendor, "other-fetch")
	_, res, err := tc.call(t, "req-jina-fb", FetchCapability, Request{Org: org, Body: jinaBody("https://example.com")})
	if err != nil || res.Provider != "other-fetch" {
		t.Fatalf("provider %q, err %v; want fallback to other-fetch", res.Provider, err)
	}
}

func TestJinaOverCapRefusedBeforeAnyCall(t *testing.T) {
	h := startJinaMock(t)
	tc := jinaCore(t, h)
	org := withBYOK(orgConfig(FetchCapability, []string{JinaVendor}, false), JinaVendor)
	_, _, err := tc.call(t, "req-jina-cap", FetchCapability, Request{Org: org, Units: 101, Body: jinaBody("https://example.com")})
	if err == nil || !strings.Contains(err.Error(), "400") {
		t.Fatalf("error = %v, want a 400 refusal", err)
	}
	if n := len(h.received(t)); n != 0 {
		t.Fatalf("vendor saw %d calls, want 0", n)
	}
}

// A vendor error body that echoes the key and a key-shaped decoy reaches no
// error, attempt record or log line.
func TestJinaKeyNeverLeaksFromVendorErrorBody(t *testing.T) {
	key, decoy := "org-key-"+JinaVendor, "org-DECOYDECOY123456"
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.WriteHeader(http.StatusBadRequest)
		w.Write([]byte(`{"message":"bad key ` + key + ` and ` + decoy + `"}`))
	}))
	defer srv.Close()
	var mu sync.Mutex
	var logs bytes.Buffer
	prev := slog.Default()
	slog.SetDefault(slog.New(slog.NewTextHandler(&jinaLockedWriter{&mu, &logs}, &slog.HandlerOptions{Level: slog.LevelDebug})))
	defer slog.SetDefault(prev)

	tc := newTestCore(t, coreSetup{capability: FetchCapability, cards: []*Card{jinaCard(t)}, ledger: testLedger(t),
		adapters: map[string]Adapter{JinaVendor: JinaAdapter{Client: http.DefaultClient}}, vendorURL: srv.URL})
	org := withBYOK(orgConfig(FetchCapability, []string{JinaVendor}, false), JinaVendor)
	rc, _, err := tc.call(t, "req-jina-key", FetchCapability, Request{Org: org, Body: jinaBody("https://example.com")})
	if err == nil {
		t.Fatal("expected an error")
	}
	var seen strings.Builder
	seen.WriteString(err.Error())
	for _, a := range rc.AttemptsSnapshot() {
		j, _ := json.Marshal(a)
		seen.Write(j)
	}
	j, _ := json.Marshal(outbox(t, tc.ledger, testOrg))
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

type jinaLockedWriter struct {
	mu *sync.Mutex
	w  io.Writer
}

func (l *jinaLockedWriter) Write(p []byte) (int, error) {
	l.mu.Lock()
	defer l.mu.Unlock()
	return l.w.Write(p)
}

func TestJinaRefusesBadInputWithoutCallingVendor(t *testing.T) {
	called := false
	srv := httptest.NewServer(http.HandlerFunc(func(http.ResponseWriter, *http.Request) { called = true }))
	defer srv.Close()
	bodies := []string{`{"url":""}`, `{"url":"ftp://example.com"}`, `{"url":"https://user:pw@example.com"}`,
		`{"url":"https://example.com","format":"links"}`, `not json`}
	for _, b := range bodies {
		_, err := (JinaAdapter{Client: srv.Client()}).Call(context.Background(), VendorCall{
			Credential: Credential{APIKey: "k", BaseURL: srv.URL}, Request: Request{Body: json.RawMessage(b)}})
		ve, ok := err.(*VendorError)
		if !ok || ve.Status != http.StatusBadRequest {
			t.Fatalf("body %.40q: err = %v", b, err)
		}
	}
	if called {
		t.Fatal("vendor called for invalid input")
	}
}

func TestJinaDoesNotFollowRedirects(t *testing.T) {
	var elsewhere bool
	other := httptest.NewServer(http.HandlerFunc(func(http.ResponseWriter, *http.Request) { elsewhere = true }))
	defer other.Close()
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		http.Redirect(w, r, other.URL, http.StatusTemporaryRedirect)
	}))
	defer srv.Close()
	_, err := (JinaAdapter{Client: srv.Client()}).Call(context.Background(), VendorCall{
		Credential: Credential{APIKey: "k-secret", BaseURL: srv.URL}, Request: Request{Body: jinaBody("https://example.com")}})
	if ve, ok := err.(*VendorError); !ok || ve.Status != http.StatusTemporaryRedirect {
		t.Fatalf("err = %v, want the 307 as the answer", err)
	}
	if elsewhere {
		t.Fatal("redirect followed")
	}
}

func TestJinaVendorReportedFailureInBody(t *testing.T) {
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Write([]byte(`{"code":451,"status":45100,"message":"blocked"}`))
	}))
	defer srv.Close()
	_, err := (JinaAdapter{Client: srv.Client()}).Call(context.Background(), VendorCall{
		Credential: Credential{APIKey: "k", BaseURL: srv.URL}, Request: Request{Body: jinaBody("https://example.com")}})
	if ve, ok := err.(*VendorError); !ok || ve.Status != 451 {
		t.Fatalf("err = %v, want 451", err)
	}
}

func TestRegisterConfiguredFetchJina(t *testing.T) {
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
	reg2 := NewRegistry()
	if err := reg2.RegisterCapability(FetchCapability, fetchSpec); err != nil {
		t.Fatal(err)
	}
	if err := RegisterConfigured(reg2, cfg); err != nil {
		t.Fatalf("merge with an existing fetch registration: %v", err)
	}
	reg3 := NewRegistry()
	if err := RegisterConfigured(reg3, &config.Config{Tools: config.ToolsConfig{Enabled: true}}); err != nil || len(reg3.Capabilities()) != 0 {
		t.Fatalf("registered without capabilities.fetch: %v %v", reg3.Capabilities(), err)
	}
}
