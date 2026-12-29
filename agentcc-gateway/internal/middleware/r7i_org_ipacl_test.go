package middleware

import (
	"strings"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/config"
)

// ResolvesClientIP reports a proxy setting. A gateway org configs can reach
// that sets no trusted proxy still enforces an org's ip_acl, on the TCP peer,
// and warns at start-up, naming the fix for a gateway behind a balancer.
func TestR7iResolvesClientIPAndOrgIPACLWarning(t *testing.T) {
	warnsOrg := func(cfg *config.Config) bool {
		for _, w := range TrustedProxyWarnings(cfg) {
			if strings.HasPrefix(w, OrgIPACLPeerWarning) &&
				strings.Contains(w, "server.trusted_proxies") {
				return true
			}
		}
		return false
	}
	cfg := config.DefaultConfig()
	if ResolvesClientIP(cfg.Server) || warnsOrg(cfg) {
		t.Fatal("default config: resolves client IPs, or warns about org ip_acl with no org config source")
	}
	cfg.Admin.Token = "t"
	if !warnsOrg(cfg) {
		t.Fatalf("admin.token set, no trusted proxy: warnings %q, want the org ip_acl warning", TrustedProxyWarnings(cfg))
	}
	cfg.Admin.Token, cfg.ControlPlane.URL = "", "http://backend"
	if !warnsOrg(cfg) {
		t.Fatal("control_plane.url set, no trusted proxy: no org ip_acl warning")
	}
	cfg.IPACL.Enabled = true // the node's switch: node and org rules apply as before
	if warnsOrg(cfg) {
		t.Fatal("ip_acl.enabled: gave the org ip_acl warning")
	}
	cfg.IPACL.Enabled = false
	for name, server := range map[string]config.ServerConfig{
		"trusted_proxies": {TrustedProxies: []string{"10.0.0.0/8"}},
		"trusted_hops":    {TrustedHops: 2},
	} {
		cfg.Server.TrustedProxies, cfg.Server.TrustedHops = server.TrustedProxies, server.TrustedHops
		if !ResolvesClientIP(cfg.Server) || warnsOrg(cfg) {
			t.Errorf("%s set: ResolvesClientIP %v, org warning %v; want true, false", name, ResolvesClientIP(cfg.Server), warnsOrg(cfg))
		}
	}
}
