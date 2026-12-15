package mcp

import (
	"log/slog"
	"net/http"
	"strings"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/mcp/credtemplate"
)

// A provider whose record declares a customer-set header beside its key
// (Axiom's organization ID) is listed by the probe with that header, whose
// value comes from the request's part_values, checked against the
// provider's own record.

const (
	probeOrgValue = "acme-org-7f3a"
	probeOrgRef   = "orgish/api-key@1.0.0"
)

func probeCustomerCatalog() probeConstCatalog {
	hdr := credtemplate.InHeader
	c := probeConstants()
	c["orgish/api-key"] = []credtemplate.Declared{
		{In: hdr, Name: "X-SF-TOKEN", Secret: true},
		{In: hdr, Name: "X-Org-Id", Customer: true},
	}
	c["prefixcust/api-key"] = []credtemplate.Declared{
		{In: hdr, Name: "X-SF-TOKEN", Secret: true},
		{In: hdr, Name: "X-Org-Id", Prefix: "Org ", Customer: true},
	}
	c["twocust/api-key"] = []credtemplate.Declared{
		{In: hdr, Name: "X-SF-TOKEN", Secret: true},
		{In: hdr, Name: "X-Prod-Id", Customer: true},
		{In: hdr, Name: "X-Dev-Id", Customer: true},
	}
	c["querycust/api-key"] = []credtemplate.Declared{
		{In: hdr, Name: "X-SF-TOKEN", Secret: true},
		{In: credtemplate.InQuery, Name: "workspace", Customer: true},
	}
	return c
}

func probeCustomerServer(t *testing.T, host string) *Server {
	t.Helper()
	s := probeServer(t, host)
	s.SetProbeCatalog(probeCustomerCatalog())
	return s
}

// TestProbeSendsTheCustomerPartsWithTheKey: every request of the listing
// carries the key and each customer part's value, once, and neither the
// result nor the gateway log holds either value.
func TestProbeSendsTheCustomerPartsWithTheKey(t *testing.T) {
	logs := &lockedBuffer{}
	old := slog.Default()
	slog.SetDefault(slog.New(slog.NewTextHandler(logs, &slog.HandlerOptions{Level: slog.LevelDebug})))
	defer slog.SetDefault(old)
	seen := &probeConstSeen{}
	srv := probeConstUpstream(t, seen)
	s := probeCustomerServer(t, hostOf(t, srv.URL))
	body := constBody(srv.URL+"/mcp", probeOrgRef, map[string]any{"part_values": map[string]string{"X-Org-Id": probeOrgValue}})
	code, raw, res := probe(t, s, body)
	if code != http.StatusOK || !res.OK || res.ToolCount == nil || *res.ToolCount == 0 {
		t.Fatalf("status %d, body %s; want the listing", code, raw)
	}
	if len(seen.reqs) < 2 {
		t.Fatalf("the upstream saw %d requests", len(seen.reqs))
	}
	for i, h := range seen.reqs {
		if got := h.Values("X-Org-Id"); len(got) != 1 || got[0] != probeOrgValue {
			t.Errorf("request %d: X-Org-Id has %d value(s)", i, len(got))
		}
		if got := h.Values("X-Sf-Token"); len(got) != 1 || got[0] != probeConstKey {
			t.Errorf("request %d: X-SF-TOKEN has %d value(s)", i, len(got))
		}
	}
	for _, v := range []string{probeConstKey, probeOrgValue} {
		if strings.Contains(raw, v) || strings.Contains(logs.String(), v) {
			t.Fatal("the result or the gateway log carries a value")
		}
	}
}

// TestProbeRefusesCustomerPartsItCannotSend: a missing, unknown or
// malformed customer part, or part_values with no catalog_ref, is a 400
// invalid_probe_request that names no value, and nothing reaches the
// upstream.
func TestProbeRefusesCustomerPartsItCannotSend(t *testing.T) {
	seen := &probeConstSeen{}
	srv := probeConstUpstream(t, seen)
	s := probeCustomerServer(t, hostOf(t, srv.URL))
	target := srv.URL + "/mcp"
	pv := func(m map[string]string) map[string]any { return map[string]any{"part_values": m} }
	for name, body := range map[string]string{
		"no part_values":         constBody(target, probeOrgRef, nil),
		"an empty part_values":   constBody(target, probeOrgRef, pv(map[string]string{})),
		"another name":           constBody(target, probeOrgRef, pv(map[string]string{"X-Other": probeOrgValue})),
		"an extra name":          constBody(target, probeOrgRef, pv(map[string]string{"X-Org-Id": probeOrgValue, "X-Extra": "extra-test-value"})),
		"the key's own header":   constBody(target, probeOrgRef, pv(map[string]string{"X-Org-Id": probeOrgValue, "X-SF-TOKEN": "forged-test-value"})),
		"a value with a space":   constBody(target, probeOrgRef, pv(map[string]string{"X-Org-Id": "acme org"})),
		"a control character":    constBody(target, probeOrgRef, pv(map[string]string{"X-Org-Id": "acme\r\nX-Evil: 1"})),
		"an empty value":         constBody(target, probeOrgRef, pv(map[string]string{"X-Org-Id": ""})),
		"a value over 253":       constBody(target, probeOrgRef, pv(map[string]string{"X-Org-Id": strings.Repeat("a", 254)})),
		"one of two left out":    constBody(target, "twocust/api-key@1.0.0", pv(map[string]string{"X-Prod-Id": "1001"})),
		"a query customer part":  constBody(target, "querycust/api-key@1.0.0", pv(map[string]string{"workspace": "ws-1"})),
		"a declared prefix":      constBody(target, "prefixcust/api-key@1.0.0", pv(map[string]string{"X-Org-Id": probeOrgValue})),
		"values, no catalog_ref": constBody(target, "", pv(map[string]string{"X-Org-Id": probeOrgValue})),
		"values for no customer": constBody(target, probeConstRef, pv(map[string]string{"X-Org-Id": probeOrgValue})),
	} {
		code, raw, _ := probe(t, s, body)
		if code != http.StatusBadRequest || !strings.Contains(raw, "invalid_probe_request") {
			t.Errorf("%s: status %d (%s), want 400 invalid_probe_request", name, code, raw)
		}
		for _, v := range []string{probeConstKey, probeOrgValue, "extra-test-value", "forged-test-value", "acme org", "X-Evil"} {
			if strings.Contains(raw, v) {
				t.Errorf("%s: the refusal carries a value (%s)", name, raw)
			}
		}
	}
	if n := len(seen.reqs); n != 0 {
		t.Fatalf("%d refused probes reached the upstream", n)
	}
}
