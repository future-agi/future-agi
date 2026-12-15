package main

import (
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/middleware"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

// The pipeline's ip_acl follows the rule the KeyAuth gate follows (server
// keyGateIPACL): the node's rules with ip_acl.enabled, otherwise orgs' rules
// where middleware.OrgIPACLWithoutNodeSwitch holds, which is wherever org
// configs arrive, whatever the proxy setting.
func TestR7fPipelineIPACLFollowsTheSharedRule(t *testing.T) {
	store := tenant.NewStore()
	for _, src := range []string{"none", "control_plane", "admin_token"} {
		for _, proxy := range []string{"none", "trusted_proxies", "trusted_hops"} {
			for _, node := range []bool{false, true} {
				cfg := &config.Config{}
				switch src {
				case "control_plane":
					cfg.ControlPlane.URL = "http://control-plane.test"
				case "admin_token":
					cfg.Admin.Token = "r7f-admin-token"
				}
				switch proxy {
				case "trusted_proxies":
					cfg.Server.TrustedProxies = []string{"10.0.0.0/8"}
				case "trusted_hops":
					cfg.Server.TrustedHops = 1
				}
				cfg.IPACL.Enabled = node
				rule := middleware.OrgIPACLWithoutNodeSwitch(cfg)
				if rule != cfg.OrgConfigsArrive() {
					t.Errorf("%s/%s ip_acl.enabled=%v: org ip_acl rule = %v, want %v (org configs arrive)", src, proxy, node, rule, cfg.OrgConfigsArrive())
				}
				if got, want := buildIPACLPlugin(cfg, store) != nil, node || rule; got != want {
					t.Errorf("%s/%s ip_acl.enabled=%v: pipeline ip_acl built = %v, want %v", src, proxy, node, got, want)
				}
			}
		}
	}
}
