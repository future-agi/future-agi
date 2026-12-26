package main

import (
	"context"
	"encoding/json"
	"net"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strings"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/connectorcatalog/bundle"
	"github.com/futureagi/agentcc-gateway/internal/connectorcatalog/liveness"
)

type cliFakeResolver struct {
	dead map[string]bool
}

func (r cliFakeResolver) LookupHost(_ context.Context, host string) ([]string, error) {
	if r.dead[host] {
		return nil, &net.DNSError{Err: "no such host", Name: host, IsNotFound: true}
	}
	return []string{"203.0.113.42"}, nil
}

func TestCheckAndBuildWithDNSGate(t *testing.T) {
	prevResolver := defaultDNSResolver
	defer func() { defaultDNSResolver = prevResolver }()

	c := newCopy(t)
	defaultDNSResolver = cliFakeResolver{dead: map[string]bool{"mcp.linear.app": true}}

	// build --check-dns must refuse to publish a bundle when an active upstream host is NXDOMAIN.
	out := c.run(t, 1, "build", "--date", "2026-10-20", "--source-commit", testCommit, "--check-dns")
	if !strings.Contains(out, "HOST_NXDOMAIN") || !strings.Contains(out, "mcp.linear.app") {
		t.Fatalf("expected HOST_NXDOMAIN for mcp.linear.app, got:\n%s", out)
	}
	if _, err := os.Stat(filepath.Join(c.catalog, bundlePath)); !os.IsNotExist(err) {
		t.Fatalf("dist/catalog.json should not be written when --check-dns fails")
	}

	// Once all hosts resolve, build --check-dns and check --check-dns succeed.
	defaultDNSResolver = cliFakeResolver{dead: map[string]bool{}}
	c.build(t, "--check-dns")
	c.run(t, 0, "check", "--check-dns")

	// If a host later goes NXDOMAIN, check --check-dns catches it.
	defaultDNSResolver = cliFakeResolver{dead: map[string]bool{"mcp.close.com": true}}
	out = c.run(t, 1, "check", "--check-dns")
	if !strings.Contains(out, "HOST_NXDOMAIN") || !strings.Contains(out, "mcp.close.com") {
		t.Fatalf("expected HOST_NXDOMAIN for mcp.close.com, got:\n%s", out)
	}
}

func TestSyncRepairsDjangoCopyDriftAndCheckReportsDiff(t *testing.T) {
	c := newCopy(t)
	c.build(t)

	// Simulate a hand-edited Django copy (version bump + mutated JSON).
	orig, err := os.ReadFile(c.django)
	if err != nil {
		t.Fatal(err)
	}
	tampered := strings.Replace(string(orig), `"version": "2026.10.20.0"`, `"version": "2026.12.09.1"`, 1)
	if tampered == string(orig) {
		t.Fatal("failed to tamper version in Django copy fixture")
	}
	if err := os.WriteFile(c.django, []byte(tampered), 0o644); err != nil {
		t.Fatal(err)
	}

	out := c.run(t, 1, "check")
	if !strings.Contains(out, "differs from dist/catalog.json") || !strings.Contains(out, "version django=2026.12.09.1 gateway=2026.10.20.0") {
		t.Fatalf("expected structural version drift message in check output, got:\n%s", out)
	}

	// sync must restore byte-for-byte parity from dist/catalog.json.
	syncOut := c.run(t, 0, "sync")
	if !strings.Contains(syncOut, "synced ") {
		t.Fatalf("unexpected sync output: %s", syncOut)
	}
	c.run(t, 0, "check")

	after, err := os.ReadFile(c.django)
	if err != nil {
		t.Fatal(err)
	}
	if string(after) != string(orig) {
		t.Fatal("Django copy after sync does not match gateway bundle byte-for-byte")
	}
}

func TestAuditCommandTextJSONAndStrictBundle(t *testing.T) {
	prevResolver := defaultDNSResolver
	defer func() { defaultDNSResolver = prevResolver }()
	defaultDNSResolver = cliFakeResolver{dead: map[string]bool{}}

	c := newCopy(t)
	c.build(t)

	// Text audit over sources.
	textOut := c.run(t, 0, "audit", "--strict", "--check-dns")
	for _, want := range []string{"apps:", "duplicates: 0", "rest spec issues: 0", "icons:", "liveness:"} {
		if !strings.Contains(textOut, want) {
			t.Errorf("audit output missing %q:\n%s", want, textOut)
		}
	}

	// JSON audit over compiled bundle.
	bundleFile := filepath.Join(c.catalog, bundlePath)
	jsonOut := c.run(t, 0, "audit", "--bundle", bundleFile, "--json", "--strict", "--check-dns")
	var parsed auditOutput
	if err := json.Unmarshal([]byte(jsonOut), &parsed); err != nil {
		t.Fatalf("audit --json output is not valid JSON: %v\n%s", err, jsonOut)
	}
	if parsed.Quality.ActiveApps == 0 {
		t.Fatalf("expected ActiveApps > 0, got %+v", parsed.Quality)
	}
	if parsed.Liveness == nil || parsed.Liveness.CheckedHosts == 0 || len(parsed.Liveness.Findings) != 0 {
		t.Fatalf("unexpected liveness section: %+v", parsed.Liveness)
	}

	// Strict audit fails when a host is dead.
	defaultDNSResolver = cliFakeResolver{dead: map[string]bool{"mcp.linear.app": true}}
	failOut := c.run(t, 1, "audit", "--bundle", bundleFile, "--strict", "--check-dns")
	if !strings.Contains(failOut, "strict audit failed") {
		t.Fatalf("expected strict audit failure, got:\n%s", failOut)
	}
}

// TestAuditStrictCeilings pins the CI ratchet: a strict audit tolerates as
// many known findings as its ceilings allow and fails on one more.
func TestAuditStrictCeilings(t *testing.T) {
	c := newCopy(t)
	generated := "apps/gmail/providers/futureagi-rest/tools.generated.json"

	if out := c.run(t, 0, "audit", "--strict"); !strings.Contains(out, "rest spec issues: 0") {
		t.Fatalf("the clean fixture should have no REST spec issues:\n%s", out)
	}

	c.edit(t, generated, `"title": "Search threads"`, `"title": "Search search threads"`)
	if out := c.run(t, 1, "audit", "--strict"); !strings.Contains(out, "strict audit failed: 1 REST spec hygiene issues") {
		t.Fatalf("a strict audit with no ceiling should fail on one finding:\n%s", out)
	}
	c.run(t, 0, "audit", "--strict", "--max-rest-spec-issues", "1")
	if out := c.run(t, 0, "audit", "--strict", "--max-rest-spec-issues", "3"); !strings.Contains(out, "--max-rest-spec-issues is 3 but only 1 findings remain: lower it to 1") {
		t.Fatalf("a loose ceiling should say how far to lower it:\n%s", out)
	}
	if out := c.run(t, 1, "audit", "--strict", "--max-duplicates", "1"); !strings.Contains(out, "1 REST spec hygiene issues") {
		t.Fatalf("a duplicates ceiling should not admit REST spec issues:\n%s", out)
	}

	c.edit(t, generated, `"title": "Send email"`, `"title": "Send send email"`)
	if out := c.run(t, 1, "audit", "--strict", "--max-rest-spec-issues", "1"); !strings.Contains(out, "strict audit failed: 2 REST spec hygiene issues (ceiling 1)") {
		t.Fatalf("a new finding above the ceiling should fail the strict audit:\n%s", out)
	}

	for _, args := range [][]string{
		{"audit", "--max-rest-spec-issues", "2"},
		{"audit", "--max-duplicates", "1"},
		{"audit", "--strict", "--max-duplicates", "-1"},
	} {
		c.run(t, 2, args...)
	}
}

func TestAuditRecordAndDefaultOfflineBuildPrunesAndReelects(t *testing.T) {
	prevResolver := defaultDNSResolver
	prevResolvers := defaultDNSResolvers
	prevHTTP := defaultHTTPDoer
	defer func() {
		defaultDNSResolver = prevResolver
		defaultDNSResolvers = prevResolvers
		defaultHTTPDoer = prevHTTP
	}()

	// Two resolvers agree gmail.googleapis.com is NXDOMAIN (prunes gmail/futureagi-rest
	// and re-elects gmail.defaultProvider -> relay). Only one resolver reports
	// mcp.close.com dead, so close survives. HTTP server returns 404 for linear's
	// MCP endpoint so linear is pruned with zero surviving providers.
	defaultDNSResolvers = []liveness.DNSResolver{
		cliFakeResolver{dead: map[string]bool{
			"gmail.googleapis.com": true,
			"mcp.close.com":        true,
		}},
		cliFakeResolver{dead: map[string]bool{
			"gmail.googleapis.com": true,
		}},
	}
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if strings.Contains(r.Header.Get("X-Original-Host"), "mcp.linear.app") {
			w.WriteHeader(http.StatusNotFound)
			return
		}
		w.WriteHeader(http.StatusUnauthorized)
	}))
	defer srv.Close()
	defaultHTTPDoer = &http.Client{
		Transport: roundTripFunc(func(req *http.Request) (*http.Response, error) {
			cloned := req.Clone(req.Context())
			cloned.Header.Set("X-Original-Host", req.URL.Host)
			cloned.URL.Scheme = "http"
			cloned.URL.Host = strings.TrimPrefix(srv.URL, "http://")
			return http.DefaultTransport.RoundTrip(cloned)
		}),
	}

	c := newCopy(t)
	c.edit(t, "apps/gmail/providers/futureagi-rest/tools.generated.json", `"additionalProperties": false`, `"additionalProperties": false, "x-origin": "https://gmail.googleapis.com"`)
	recordOut := c.run(t, 0, "audit", "--record")
	if !strings.Contains(recordOut, "recorded ") || !strings.Contains(recordOut, "1 dead host(s), 1 dead endpoint(s)") {
		t.Fatalf("unexpected audit --record output:\n%s", recordOut)
	}

	// Clear live resolvers/HTTP before running offline default build & check.
	defaultDNSResolver = nil
	defaultDNSResolvers = nil
	defaultHTTPDoer = nil

	buildOut := c.build(t)
	if !strings.Contains(buildOut, "pruned 2 provider(s), re-elected 1 defaultProvider(s), marked 1 app(s) coming soon") {
		t.Fatalf("expected offline pruning summary, got:\n%s", buildOut)
	}
	c.run(t, 0, "check")

	// Verify both bundles match and reflect pruned linear, re-elected gmail, and surviving close.
	gwBytes, err := os.ReadFile(filepath.Join(c.catalog, bundlePath))
	if err != nil {
		t.Fatal(err)
	}
	djBytes, err := os.ReadFile(c.django)
	if err != nil {
		t.Fatal(err)
	}
	if string(gwBytes) != string(djBytes) {
		t.Fatal("gateway and Django bundles differ after default dead-hosts filtering")
	}
	b, err := bundle.Decode(gwBytes)
	if err != nil {
		t.Fatal(err)
	}
	cat, err := b.Catalog()
	if err != nil {
		t.Fatal(err)
	}
	if cat.App("linear") != nil {
		t.Fatal("linear should have been removed from compiled bundle")
	}
	if cat.App("close") == nil {
		t.Fatal("close should survive when only one resolver fails")
	}
	gmail := cat.App("gmail")
	if gmail == nil || gmail.DefaultProvider != "relay" || len(gmail.Providers) != 1 {
		t.Fatalf("gmail after pruning = %+v, want DefaultProvider=relay and 1 surviving provider", gmail)
	}
	bundleFile := filepath.Join(c.catalog, bundlePath)
	c.run(t, 0, "audit", "--bundle", bundleFile, "--strict")
}

type roundTripFunc func(*http.Request) (*http.Response, error)

func (fn roundTripFunc) RoundTrip(req *http.Request) (*http.Response, error) {
	return fn(req)
}

func TestRepoCommittedBundleHasZeroDeadHostsAndMatchesDeadHostsJSON(t *testing.T) {
	catalogDir := filepath.Join("..", "..", "catalog", "connectors")
	deadPath := filepath.Join(catalogDir, "dead-hosts.json")
	deadBytes, err := os.ReadFile(deadPath)
	if err != nil {
		t.Fatalf("read %s: %v", deadPath, err)
	}
	df, err := liveness.ParseDeadHostsFile(deadBytes)
	if err != nil {
		t.Fatalf("parse %s: %v", deadPath, err)
	}
	if len(df.Hosts) == 0 || len(df.Endpoints) == 0 {
		t.Fatalf("expected non-empty recorded dead hosts and endpoints in %s", deadPath)
	}

	gwPath := filepath.Join(catalogDir, "dist", "catalog.json.gz")
	djPath := filepath.Join("..", "..", "..", "futureagi", "agentcc", "connector_catalog", "catalog.json.gz")
	gwRaw, err := os.ReadFile(gwPath)
	if err != nil {
		t.Fatalf("read %s: %v", gwPath, err)
	}
	djRaw, err := os.ReadFile(djPath)
	if err != nil {
		t.Fatalf("read %s: %v", djPath, err)
	}
	if string(gwRaw) != string(djRaw) {
		t.Fatal("committed gateway and Django catalog.json.gz bundles differ byte-for-byte")
	}
	plain, err := bundle.MaybeGunzip(gwRaw)
	if err != nil {
		t.Fatal(err)
	}
	b, err := bundle.Decode(plain)
	if err != nil {
		t.Fatal(err)
	}
	cat, err := b.Catalog()
	if err != nil {
		t.Fatal(err)
	}
	rep := liveness.ReportFromDeadHosts(cat, df, true)
	if len(rep.Findings) != 0 {
		t.Fatalf("committed bundle still serves %d recorded dead host/endpoint findings (first: %s)",
			len(rep.Findings), rep.Findings[0].String())
	}
	plainStr := string(plain)
	for _, dead := range append([]string{"mcp.yokoy.io", "mcp.wolframalpha.com", "mcp.dashlane.com", "mcp.bugcrowd.com"}, df.Endpoints...) {
		if strings.Contains(plainStr, dead) {
			t.Errorf("committed bundle still contains dead host/endpoint %q", dead)
		}
	}
}
