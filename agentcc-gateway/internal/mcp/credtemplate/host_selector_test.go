package credtemplate_test

import (
	"errors"
	"net/http"
	"strings"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/mcp/credtemplate"
)

// hostCatalog holds providers whose record declares a host selector: a
// customer-set part whose value names the customer's own host (a Weaviate
// cluster, a Saleor store), which must be on the vendor's domains.
var hostCatalog = fakeCatalog{
	"weav/api-key": {"1.0.0", []credtemplate.Declared{
		{In: credtemplate.InHeader, Name: "Authorization", Prefix: "Bearer ", Secret: true},
		{In: credtemplate.InHeader, Name: "X-Weav-Cluster-Url", Customer: true, Host: &credtemplate.HostRule{Hosts: []string{"weav.cloud"}}},
	}},
	"ported/api-key": {"1.0.0", []credtemplate.Declared{
		{In: credtemplate.InHeader, Name: "Authorization", Prefix: "Bearer ", Secret: true},
		{In: credtemplate.InHeader, Name: "X-Url", Customer: true, Host: &credtemplate.HostRule{Hosts: []string{"weav.cloud"}, Ports: []int{8443}}},
	}},
	// A host selector that names no vendor domain: nothing could match, so
	// the record is refused, not read as "any host".
	"nohosts/api-key": {"1.0.0", []credtemplate.Declared{
		{In: credtemplate.InHeader, Name: "Authorization", Prefix: "Bearer ", Secret: true},
		{In: credtemplate.InHeader, Name: "X-Url", Customer: true, Host: &credtemplate.HostRule{}},
	}},
	// A host selector that is not customer-set.
	"notcust/api-key": {"1.0.0", []credtemplate.Declared{
		{In: credtemplate.InHeader, Name: "Authorization", Prefix: "Bearer ", Secret: true},
		{In: credtemplate.InHeader, Name: "X-Url", Host: &credtemplate.HostRule{Hosts: []string{"weav.cloud"}}},
	}},
}

// TestHostSelectorSentOnlyOnTheVendorsDomains: the cluster URL goes out as
// the customer wrote it, header and all, only when its host is the vendor's.
func TestHostSelectorSentOnlyOnTheVendorsDomains(t *testing.T) {
	const cluster = "https://Abc123.c0.weav.cloud"
	srv, rec := serve(t, http.HandlerFunc(func(http.ResponseWriter, *http.Request) {}))
	tpl, err := credtemplate.ForCatalogServer(srv.URL+"/mcp", axiomBearer, hostCatalog, "weav/api-key@1.0.0",
		map[string]string{"X-Weav-Cluster-Url": cluster})
	if err != nil {
		t.Fatal(err)
	}
	get(t, tpl.RoundTripper(http.DefaultTransport), srv.URL+"/mcp")
	if got := rec.all()[0].header.Get("X-Weav-Cluster-Url"); got != cluster {
		t.Fatalf("the upstream saw cluster %q", got)
	}
	if got := tpl.Scrub("at " + cluster); strings.Contains(got, "weav.cloud") {
		t.Fatalf("Scrub left the cluster URL: %q", got)
	}
}

// TestHostSelectorRefusals: a value off the allowlist, a scheme, user info,
// an IP literal or a port the record does not list is refused as a
// part_values error naming the part; the error carries no value.
func TestHostSelectorRefusals(t *testing.T) {
	for name, value := range map[string]string{
		"another domain":         "https://abc123.evil.example.com",
		"a look-alike domain":    "https://notweav.cloud",
		"the vendor in the path": "https://evil.example.com/weav.cloud",
		"user info":              "https://weav.cloud@evil.example.com",
		"http":                   "http://abc123.weav.cloud",
		"an IPv4 literal":        "https://10.1.2.3",
		"an IPv6 literal":        "https://[::1]",
		"an unlisted port":       "https://abc123.weav.cloud:8443",
		"a trailing dot":         "https://abc123.weav.cloud.",
		"a query":                "https://abc123.weav.cloud/?x=secret-query",
		"a non-ASCII host":       "https://abcé.weav.cloud",
		"an upper-case scheme":   "HTTPS://abc123.weav.cloud",
		"a percent escape":       "https://abc123%2eweav.cloud",
		"a dot-dot path segment": "https://abc123.weav.cloud/../x",
	} {
		t.Run(name, func(t *testing.T) {
			_, err := credtemplate.ForCatalogServer("https://h.example.com/mcp", axiomBearer, hostCatalog, "weav/api-key@1.0.0",
				map[string]string{"X-Weav-Cluster-Url": value})
			var ce *credtemplate.Error
			if !errors.As(err, &ce) || ce.Field != "part_values" || !strings.Contains(ce.Reason, "X-Weav-Cluster-Url") {
				t.Fatalf("err %v, want a part_values refusal naming X-Weav-Cluster-Url", err)
			}
			for _, leak := range []string{"evil", "10.1.2.3", "secret-query", "abc123", "::1"} {
				if strings.Contains(err.Error(), leak) {
					t.Fatalf("the refusal carries part of the value (%s): %v", leak, err)
				}
			}
		})
	}

	t.Run("a signed or padded port is not the listed one", func(t *testing.T) {
		for _, port := range []string{"+8443", "-8443", "08443", " 8443", "8443 ", "0x20fb"} {
			if _, err := credtemplate.ForCatalogServer("https://h.example.com/mcp", axiomBearer, hostCatalog, "ported/api-key@1.0.0",
				map[string]string{"X-Url": "https://abc123.weav.cloud:" + port}); err == nil {
				t.Errorf("port %q was accepted", port)
			}
		}
	})

	t.Run("a listed port is accepted", func(t *testing.T) {
		if _, err := credtemplate.ForCatalogServer("https://h.example.com/mcp", axiomBearer, hostCatalog, "ported/api-key@1.0.0",
			map[string]string{"X-Url": "https://abc123.weav.cloud:8443"}); err != nil {
			t.Fatal(err)
		}
	})

	t.Run("a host selector that names no domain, or is not customer-set, is refused", func(t *testing.T) {
		for _, ref := range []string{"nohosts/api-key@1.0.0", "notcust/api-key@1.0.0"} {
			_, err := credtemplate.ForCatalogServer("https://h.example.com/mcp", axiomBearer, hostCatalog, ref,
				map[string]string{"X-Url": "https://abc123.weav.cloud"})
			var ce *credtemplate.Error
			if !errors.As(err, &ce) || ce.Field != "catalog_ref" {
				t.Errorf("%s: err %v, want a refusal on catalog_ref", ref, err)
			}
		}
	})
}

func TestSelfHostedBlockedProjectHosts(t *testing.T) {
	rule := credtemplate.HostRule{SelfHosted: true}
	for _, host := range []string{
		"ci.jenkins.io",
		"meta.discourse.org",
		"dev.coder.com",
		"codeberg.org",
		"try.access.worldpay.com",
		"ci.woodpecker-ci.org",
		"gerrit-review.googlesource.com",
	} {
		reason := credtemplate.CheckHostSelectorRule("https://"+host, rule)
		if reason == "" || !strings.Contains(reason, "public demo, sandbox, or placeholder host") {
			t.Errorf("%s: got reason=%q, want blocked public/project host refusal", host, reason)
		}
	}
	if reason := credtemplate.CheckHostSelectorRule("https://ci.acme-corp.test", rule); reason != "" {
		t.Errorf("customer self-hosted FQDN refused: %q", reason)
	}
}
