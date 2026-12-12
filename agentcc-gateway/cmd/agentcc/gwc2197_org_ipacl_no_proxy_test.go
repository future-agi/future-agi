package main

import (
	"encoding/json"
	"io"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync/atomic"
	"testing"
)

// An org's own ip_acl applies wherever org configs reach the gateway, with
// the node's ip_acl switch off and with or without a proxy setting
// (server.trusted_proxies, server.trusted_hops, ip_acl.trusted_proxies), as
// in production. With no proxy setting the TCP peer is the client, the
// address a key's allowed_ips is checked against too. These tests run the
// real binary in a child process, with org configs set through the admin API,
// and call it from 127.0.0.1.

const (
	gwc2197KeyOut = "sk-agentcc-gwc2197-ipacl-out-key-0123456789"
	gwc2197KeyIn  = "sk-agentcc-gwc2197-ipacl-in-key-01234567890"

	gwc2197Refusal = "Access denied: IP address is not allowed"
)

// gwc2197Gateway starts a gateway with the node's ip_acl off, serverExtra
// under server: (empty: no proxy setting), and two org keys: org-gwc2197-out,
// whose ip_acl allows only outsideAllow, and org-gwc2197-in, whose ip_acl
// allows only insideAllow. It returns the gateway and the number of model
// calls (POST requests) its upstream provider has received; the gateway's own
// model discovery at start-up is a GET.
func gwc2197Gateway(t *testing.T, serverExtra, outsideAllow, insideAllow string) (*readinessGateway, *atomic.Int64) {
	t.Helper()
	upstream := startR7MediaProvider(t)
	var calls atomic.Int64
	provider := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Method == http.MethodPost {
			calls.Add(1)
		}
		upstream.Config.Handler.ServeHTTP(w, r)
	}))
	t.Cleanup(provider.Close)
	g := startReadinessGateway(t, `server:
  host: 127.0.0.1
  port: %d
`+serverExtra+r7IPProviderBlock(provider.URL)+`ip_acl:
  enabled: false
auth:
  enabled: true
  keys:
    - name: gwc2197-out
      key: `+gwc2197KeyOut+`
      owner: org-gwc2197-out
      key_type: internal
      metadata: {org_id: org-gwc2197-out}
    - name: gwc2197-in
      key: `+gwc2197KeyIn+`
      owner: org-gwc2197-in
      key_type: internal
      metadata: {org_id: org-gwc2197-in}
admin:
  token: `+testAdminToken+`
`)
	gwc2197SetAllow(t, g, "org-gwc2197-out", outsideAllow)
	gwc2197SetAllow(t, g, "org-gwc2197-in", insideAllow)
	return g, &calls
}

// gwc2197SetAllow replaces org's config with an ip_acl allowing only cidr.
func gwc2197SetAllow(t *testing.T, g *readinessGateway, org, cidr string) {
	t.Helper()
	body := `{"ip_acl":{"enabled":true,"allow":["` + cidr + `"]}}`
	if code, resp := r7Admin(t, g, http.MethodPut, "/-/orgs/"+org+"/config", body); code != http.StatusOK {
		t.Fatalf("PUT /-/orgs/%s/config -> %d %s", org, code, resp)
	}
}

// gwc2197Get sends GET path as key, with X-Forwarded-For xff when it is not
// empty, and returns the status and body.
func gwc2197Get(t *testing.T, g *readinessGateway, key, path, xff string) (int, string) {
	t.Helper()
	req, _ := http.NewRequest(http.MethodGet, g.url+path, nil)
	req.Header.Set("Authorization", "Bearer "+key)
	if xff != "" {
		req.Header.Set("X-Forwarded-For", xff)
	}
	resp, err := http.DefaultClient.Do(req)
	if err != nil {
		t.Fatalf("GET %s: %v", path, err)
	}
	defer resp.Body.Close()
	b, _ := io.ReadAll(resp.Body)
	return resp.StatusCode, strings.TrimSpace(string(b))
}

// gwc2197Chat sends a chat request as key, with X-Forwarded-For xff when it
// is not empty, and returns the status and body.
func gwc2197Chat(t *testing.T, g *readinessGateway, key, xff string) (int, string) {
	t.Helper()
	req, _ := http.NewRequest(http.MethodPost, g.url+"/v1/chat/completions", strings.NewReader(r7PipelineRoutes[0].body))
	req.Header.Set("Content-Type", "application/json")
	req.Header.Set("Authorization", "Bearer "+key)
	if xff != "" {
		req.Header.Set("X-Forwarded-For", xff)
	}
	resp, err := http.DefaultClient.Do(req)
	if err != nil {
		t.Fatalf("chat: %v", err)
	}
	defer resp.Body.Close()
	b, _ := io.ReadAll(resp.Body)
	return resp.StatusCode, strings.TrimSpace(string(b))
}

// gwc2197EnforcedSections reads GET /-/config's org_sections_enforced.
func gwc2197EnforcedSections(t *testing.T, g *readinessGateway) []string {
	t.Helper()
	code, body := r7Admin(t, g, http.MethodGet, "/-/config", "")
	if code != http.StatusOK {
		t.Fatalf("GET /-/config -> %d %s", code, body)
	}
	var cfg struct {
		Enforced []string `json:"org_sections_enforced"`
	}
	if err := json.Unmarshal([]byte(body), &cfg); err != nil {
		t.Fatalf("GET /-/config body: %v", err)
	}
	return cfg.Enforced
}

// (1) Org ip_acl set, node list off, no proxy setting: a model call from an
// address outside the org's list is refused with the IP rule's answer before
// auth runs and before anything reaches the provider, on every pipeline
// route.
func TestGWC2197OrgIPACLNoProxyRefusesOutsideBeforeAuth(t *testing.T) {
	g, calls := gwc2197Gateway(t, "", "10.9.9.9/32", "127.0.0.1/32")
	for _, rt := range r7PipelineRoutes {
		code, body := r7Post(t, g, gwc2197KeyOut, rt.path, rt.body)
		if code != http.StatusForbidden || !strings.Contains(body, gwc2197Refusal) {
			t.Errorf("no proxy setting, org allow [10.9.9.9/32], caller 127.0.0.1: POST %s -> %d %.200s; want 403 %q", rt.path, code, body, gwc2197Refusal)
		}
	}
	if n := calls.Load(); n != 0 {
		t.Errorf("no proxy setting, refused caller: the provider received %d model calls; want 0", n)
	}
}

// (2) The same gateway: a model call from an address inside the org's list
// passes on every pipeline route, under an org ip_acl the node enforces
// (GET /-/config lists ip_acl in org_sections_enforced).
func TestGWC2197OrgIPACLNoProxyPassesInside(t *testing.T) {
	g, _ := gwc2197Gateway(t, "", "10.9.9.9/32", "127.0.0.1/32")
	for _, rt := range r7PipelineRoutes {
		if code, body := r7Post(t, g, gwc2197KeyIn, rt.path, rt.body); code != http.StatusOK {
			t.Errorf("no proxy setting, org allow [127.0.0.1/32], caller 127.0.0.1: POST %s -> %d %.200s; want 200", rt.path, code, body)
		}
	}
	enforced := gwc2197EnforcedSections(t, g)
	found := false
	for _, s := range enforced {
		found = found || s == "ip_acl"
	}
	if !found {
		t.Errorf("no proxy setting, org configs arrive: org_sections_enforced = %v; want it to list ip_acl", enforced)
	}
}

// (3) The same two on the key-gated routes that make no model call (the
// KeyAuth gate's ip_acl): the outside caller is refused before the route
// runs, and the inside caller gets the route's own answer while its org's
// list applies (narrowing the list to exclude it refuses the next request).
func TestGWC2197OrgIPACLNoProxyKeyGatedRoutes(t *testing.T) {
	g, _ := gwc2197Gateway(t, "", "10.9.9.9/32", "127.0.0.1/32")
	paths := []string{"/v1/models", "/v1/files"}
	for _, path := range paths {
		if code, body := gwc2197Get(t, g, gwc2197KeyOut, path, ""); code != http.StatusForbidden || !strings.Contains(body, gwc2197Refusal) {
			t.Errorf("no proxy setting, org allow [10.9.9.9/32], caller 127.0.0.1: GET %s -> %d %.200s; want 403 %q", path, code, body, gwc2197Refusal)
		}
		if code, body := gwc2197Get(t, g, gwc2197KeyIn, path, ""); code != http.StatusOK {
			t.Errorf("no proxy setting, org allow [127.0.0.1/32], caller 127.0.0.1: GET %s -> %d %.200s; want 200", path, code, body)
		}
	}
	gwc2197SetAllow(t, g, "org-gwc2197-in", "10.9.9.9/32")
	for _, path := range paths {
		if code, body := gwc2197Get(t, g, gwc2197KeyIn, path, ""); code != http.StatusForbidden || !strings.Contains(body, gwc2197Refusal) {
			t.Errorf("no proxy setting, org allow narrowed to [10.9.9.9/32], caller 127.0.0.1: GET %s -> %d %.200s; want 403 %q", path, code, body, gwc2197Refusal)
		}
	}
	gwc2197SetAllow(t, g, "org-gwc2197-in", "127.0.0.1/32")
	for _, path := range paths {
		if code, body := gwc2197Get(t, g, gwc2197KeyIn, path, ""); code != http.StatusOK {
			t.Errorf("no proxy setting, org allow back to [127.0.0.1/32], caller 127.0.0.1: GET %s -> %d %.200s; want 200", path, code, body)
		}
	}
}

// (4) Unchanged: with server.trusted_hops set, the org's ip_acl reads the
// client X-Forwarded-For names, not the TCP peer, on model calls and on the
// key-gated routes.
func TestGWC2197OrgIPACLTrustedHopsUsesForwardedClient(t *testing.T) {
	// org-gwc2197-out allows the forwarded client 10.9.9.9; org-gwc2197-in
	// allows only the TCP peer 127.0.0.1.
	g, _ := gwc2197Gateway(t, "  trusted_hops: 1\n", "10.9.9.9/32", "127.0.0.1/32")
	const xff = "10.9.9.9"
	if code, body := gwc2197Chat(t, g, gwc2197KeyOut, xff); code != http.StatusOK {
		t.Errorf("trusted_hops 1, org allow [10.9.9.9/32], X-Forwarded-For 10.9.9.9: chat -> %d %.200s; want 200", code, body)
	}
	if code, body := gwc2197Chat(t, g, gwc2197KeyIn, xff); code != http.StatusForbidden || !strings.Contains(body, gwc2197Refusal) {
		t.Errorf("trusted_hops 1, org allow [127.0.0.1/32], X-Forwarded-For 10.9.9.9: chat -> %d %.200s; want 403 (the client is 10.9.9.9, not the peer)", code, body)
	}
	if code, body := gwc2197Get(t, g, gwc2197KeyOut, "/v1/models", xff); code != http.StatusOK {
		t.Errorf("trusted_hops 1, org allow [10.9.9.9/32], X-Forwarded-For 10.9.9.9: GET /v1/models -> %d %.200s; want 200", code, body)
	}
	if code, body := gwc2197Get(t, g, gwc2197KeyIn, "/v1/models", xff); code != http.StatusForbidden || !strings.Contains(body, gwc2197Refusal) {
		t.Errorf("trusted_hops 1, org allow [127.0.0.1/32], X-Forwarded-For 10.9.9.9: GET /v1/models -> %d %.200s; want 403 (the client is 10.9.9.9, not the peer)", code, body)
	}
}
