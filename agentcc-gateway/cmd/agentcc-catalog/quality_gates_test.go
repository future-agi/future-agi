package main

import (
	"context"
	"encoding/json"
	"net"
	"os"
	"path/filepath"
	"strings"
	"testing"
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
