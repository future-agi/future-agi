package mcp

import (
	"log/slog"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync"
	"sync/atomic"
	"testing"

	"github.com/futureagi/agentcc-gateway/cmd/agentcc-mcpmock/mcpmock"
	"github.com/futureagi/agentcc-gateway/internal/mcp/credtemplate"
)

// A provider whose record declares a fixed non-secret header beside its key
// (Splunk's X-SF-REALM) is listed by the probe with that header, which the
// probe takes from its own catalog by the request's catalog_ref and never
// from the request itself.

const (
	probeConstKey = "sf-probe-test-value-7c1d"
	probeConstRef = "splunkish/api-key@1.0.0"
)

// probeConstCatalog is a catalog with the providers the tests name.
type probeConstCatalog map[string][]credtemplate.Declared

func (c probeConstCatalog) CredentialParts(app, provider string) (string, []credtemplate.Declared, bool) {
	p, ok := c[app+"/"+provider]
	return "1.2.0", p, ok
}

func probeConstants() probeConstCatalog {
	hdr := credtemplate.InHeader
	return probeConstCatalog{
		"splunkish/api-key": {
			{In: hdr, Name: "X-SF-TOKEN", Secret: true},
			{In: hdr, Name: "X-SF-REALM", Value: "us1"},
		},
		"prefixed/api-key": {
			{In: hdr, Name: "Authorization", Secret: true, Prefix: "Bearer "},
			{In: hdr, Name: "X-Tier", Value: "gold", Prefix: "v "},
		},
		"customer/api-key": {
			{In: hdr, Name: "Authorization", Secret: true, Prefix: "Bearer "},
			{In: hdr, Name: "X-Org-Id"},
		},
		"twosecrets/api-key": {
			{In: hdr, Name: "X-Token", Secret: true},
			{In: hdr, Name: "X-Url", Secret: true},
		},
		"queryconst/api-key": {
			{In: hdr, Name: "X-Token", Secret: true},
			{In: credtemplate.InQuery, Name: "region", Value: "us1"},
		},
	}
}

type probeConstSeen struct {
	mu   sync.Mutex
	reqs []http.Header
}

func (g *probeConstSeen) add(h http.Header) {
	g.mu.Lock()
	defer g.mu.Unlock()
	g.reqs = append(g.reqs, h.Clone())
}

func probeConstUpstream(t *testing.T, seen *probeConstSeen) *httptest.Server {
	t.Helper()
	fix, err := mcpmock.LoadFixtures(mcpFixtures)
	if err != nil {
		t.Fatal(err)
	}
	era, err := mcpmock.ParseEra("2025-06-18")
	if err != nil {
		t.Fatal(err)
	}
	m, err := mcpmock.New(mcpmock.Config{Era: era, Auth: "none", Path: "/mcp", ServerName: "probe-const"}, fix)
	if err != nil {
		t.Fatal(err)
	}
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		seen.add(r.Header)
		m.Handler().ServeHTTP(w, r)
	}))
	t.Cleanup(srv.Close)
	return srv
}

func probeConstServer(t *testing.T, srv *httptest.Server) *Server {
	s := probeServer(t, hostOf(t, srv.URL))
	s.SetProbeCatalog(probeConstants())
	return s
}

func constBody(target, ref string, extra map[string]any) string {
	f := map[string]any{"org_id": "org-a", "url": target, "transport": "http",
		"auth": map[string]any{"type": "api_key", "header": "X-SF-TOKEN", "value": probeConstKey}}
	if ref != "" {
		f["catalog_ref"] = ref
	}
	for k, v := range extra {
		f[k] = v
	}
	return probeBody(f)
}

// TestProbeSendsTheCatalogsConstantsWithTheKey: every request of the listing
// carries the key and the declared constant, each once, and neither the
// result nor the gateway log holds the key.
func TestProbeSendsTheCatalogsConstantsWithTheKey(t *testing.T) {
	logs := &lockedBuffer{}
	old := slog.Default()
	slog.SetDefault(slog.New(slog.NewTextHandler(logs, &slog.HandlerOptions{Level: slog.LevelDebug})))
	defer slog.SetDefault(old)
	seen := &probeConstSeen{}
	srv := probeConstUpstream(t, seen)
	s := probeConstServer(t, srv)
	code, raw, res := probe(t, s, constBody(srv.URL+"/mcp", probeConstRef, nil))
	if code != http.StatusOK || !res.OK || res.ToolCount == nil || *res.ToolCount == 0 {
		t.Fatalf("status %d, body %s; want the listing", code, raw)
	}
	if len(seen.reqs) < 2 {
		t.Fatalf("the upstream saw %d requests", len(seen.reqs))
	}
	for i, h := range seen.reqs {
		if got := h.Values("X-Sf-Realm"); len(got) != 1 || got[0] != "us1" {
			t.Errorf("request %d: X-SF-REALM %v, want [us1]", i, got)
		}
		if got := h.Values("X-Sf-Token"); len(got) != 1 || got[0] != probeConstKey {
			t.Errorf("request %d: X-SF-TOKEN has %d value(s)", i, len(got))
		}
	}
	if strings.Contains(raw, probeConstKey) || strings.Contains(logs.String(), probeConstKey) {
		t.Fatal("the result or the gateway log carries the key")
	}
}

// A declared prefix is placed before a constant's value.
func TestProbeConstantCarriesItsDeclaredPrefix(t *testing.T) {
	seen := &probeConstSeen{}
	srv := probeConstUpstream(t, seen)
	s := probeConstServer(t, srv)
	body := probeBody(map[string]any{"org_id": "org-a", "url": srv.URL + "/mcp", "transport": "http", "catalog_ref": "prefixed/api-key@1.0.0",
		"auth": map[string]any{"type": "bearer", "value": probeConstKey}})
	code, raw, res := probe(t, s, body)
	if code != http.StatusOK || !res.OK {
		t.Fatalf("status %d, body %s", code, raw)
	}
	for i, h := range seen.reqs {
		if got := h.Values("X-Tier"); len(got) != 1 || got[0] != "v gold" {
			t.Errorf("request %d: X-Tier %v, want [v gold]", i, got)
		}
		if got := h.Values("Authorization"); len(got) != 1 || got[0] != "Bearer "+probeConstKey {
			t.Errorf("request %d: Authorization has %d value(s)", i, len(got))
		}
	}
}

// The request cannot add, change or drop a constant: a header field is an
// unknown field, and a catalog_ref the catalog does not have is refused
// before anything is dialed.
func TestProbeRefusesWhatTheRequestCannotSet(t *testing.T) {
	var reached atomic.Int32
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
		reached.Add(1)
		w.WriteHeader(http.StatusUnauthorized)
	}))
	defer srv.Close()
	s := probeConstServer(t, srv)
	target := srv.URL + "/mcp"
	for name, body := range map[string]string{
		"headers field":           constBody(target, probeConstRef, map[string]any{"headers": map[string]string{"X-SF-REALM": "eu0"}}),
		"constants field":         constBody(target, probeConstRef, map[string]any{"constants": map[string]string{"X-SF-REALM": "eu0"}}),
		"auth names the constant": probeBody(map[string]any{"org_id": "org-a", "url": target, "catalog_ref": probeConstRef, "auth": map[string]any{"type": "api_key", "header": "X-SF-REALM", "value": "eu0"}}),
		"unknown provider":        constBody(target, "nothere/api-key@1.0.0", nil),
		"another major":           constBody(target, "splunkish/api-key@2.0.0", nil),
		"malformed ref":           constBody(target, "splunkish", nil),
		"customer-set part":       constBody(target, "customer/api-key@1.0.0", nil),
		"second secret":           constBody(target, "twosecrets/api-key@1.0.0", nil),
		"query constant":          constBody(target, "queryconst/api-key@1.0.0", nil),
	} {
		code, raw, _ := probe(t, s, body)
		if code != http.StatusBadRequest || !strings.Contains(raw, "invalid_probe_request") || strings.Contains(raw, probeConstKey) {
			t.Errorf("%s: status %d (%s), want 400 invalid_probe_request without the key", name, code, raw)
		}
	}
	if n := reached.Load(); n != 0 {
		t.Fatalf("%d refused probes reached the upstream", n)
	}
}

// With no catalog loaded a catalog_ref is refused, and a probe without one
// sends no constant.
func TestProbeCatalogRefNeedsACatalog(t *testing.T) {
	seen := &probeConstSeen{}
	srv := probeConstUpstream(t, seen)
	s := probeServer(t, hostOf(t, srv.URL)) // no catalog
	code, raw, _ := probe(t, s, constBody(srv.URL+"/mcp", probeConstRef, nil))
	if code != http.StatusBadRequest || !strings.Contains(raw, "invalid_probe_request") {
		t.Fatalf("status %d (%s), want 400 with no catalog", code, raw)
	}
	s.SetProbeCatalog(probeConstants())
	code, raw, res := probe(t, s, constBody(srv.URL+"/mcp", "", nil))
	if code != http.StatusOK || !res.OK {
		t.Fatalf("status %d, body %s", code, raw)
	}
	for i, h := range seen.reqs {
		if len(h.Values("X-Sf-Realm")) != 0 {
			t.Errorf("request %d carries a constant with no catalog_ref", i)
		}
	}
}
