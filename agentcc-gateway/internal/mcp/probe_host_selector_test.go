package mcp

import (
	"net/http"
	"strings"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/mcp/credtemplate"
)

// The probe holds a host selector's value to the same rules as the pool: a
// value off the vendor's domains is refused before anything is sent.

func TestProbeHoldsAHostSelectorToItsDomains(t *testing.T) {
	hdr := credtemplate.InHeader
	cat := probeConstants()
	cat["hostish/api-key"] = []credtemplate.Declared{
		{In: hdr, Name: "X-SF-TOKEN", Secret: true},
		{In: hdr, Name: "X-Cluster-Url", Customer: true, Host: &credtemplate.HostRule{Hosts: []string{"vendor.example.com"}}},
	}
	seen := &probeConstSeen{}
	srv := probeConstUpstream(t, seen)
	s := probeServer(t, hostOf(t, srv.URL))
	s.SetProbeCatalog(cat)
	target := srv.URL + "/mcp"
	body := func(v string) string {
		return constBody(target, "hostish/api-key@1.0.0", map[string]any{"part_values": map[string]string{"X-Cluster-Url": v}})
	}

	for name, v := range map[string]string{
		"another domain": "https://abc.evil.example.net",
		"http":           "http://abc.vendor.example.com",
		"an IP literal":  "https://10.0.0.1",
		"user info":      "https://vendor.example.com@evil.example.net",
		"a port":         "https://abc.vendor.example.com:8443",
	} {
		code, raw, _ := probe(t, s, body(v))
		if code != http.StatusBadRequest || !strings.Contains(raw, "invalid_probe_request") || strings.Contains(raw, "evil") || strings.Contains(raw, "10.0.0.1") {
			t.Errorf("%s: status %d (%s), want 400 invalid_probe_request without the value", name, code, raw)
		}
	}
	if len(seen.reqs) != 0 {
		t.Fatalf("%d refused probes reached the upstream", len(seen.reqs))
	}

	code, raw, res := probe(t, s, body("https://abc.vendor.example.com"))
	if code != http.StatusOK || !res.OK {
		t.Fatalf("status %d, body %s; want the listing", code, raw)
	}
	for i, h := range seen.reqs {
		if got := h.Values("X-Cluster-Url"); len(got) != 1 || got[0] != "https://abc.vendor.example.com" {
			t.Errorf("request %d: X-Cluster-Url %v", i, got)
		}
	}
}
