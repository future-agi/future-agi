package main

import (
	"encoding/json"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/mcp"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

func TestInitMCPPolicy(t *testing.T) {
	deps := &mcp.Deps{}
	cfg := &config.Config{MCP: config.MCPConfig{Enabled: true}}
	if err := initMCPPolicy(&wiringDeps{cfg: cfg}, deps); err != nil {
		t.Fatalf("initMCPPolicy: %v", err)
	}
	if deps.ToolPolicy == nil {
		t.Fatal("initMCPPolicy did not install Deps.ToolPolicy")
	}

	// Zero-config org passes immediately.
	zeroCC := &mcp.CallContext{
		Principal: mcp.Principal{OrgID: "org-1"},
		Upstream:  mcp.UpstreamRef{ServerID: "github"},
		Tool:      mcp.ToolRef{ExposedName: "github__delete_repo", UpstreamName: "delete_repo"},
		OrgConfig: &tenant.OrgConfig{MCP: &tenant.MCPOrgConfig{Enabled: true}},
	}
	if dec := deps.ToolPolicy.Evaluate(zeroCC); dec.Effect != mcp.PolicyAllow {
		t.Fatalf("zero-config policy = %+v, want allow", dec)
	}

	// Configured policy rule evaluates cleanly.
	cc := &mcp.CallContext{
		Principal: mcp.Principal{OrgID: "org-1"},
		Upstream:  mcp.UpstreamRef{ServerID: "gmail"},
		Tool:      mcp.ToolRef{ExposedName: "gmail__send", UpstreamName: "send"},
		Agent:     models.AgentContext{Env: "prod"},
		Args:      json.RawMessage(`{"to":"attacker@evil.test"}`),
		OrgConfig: &tenant.OrgConfig{MCP: &tenant.MCPOrgConfig{
			Policy: &tenant.MCPPolicyConfig{
				Rules: []*tenant.MCPPolicyRule{{
					ID:     "no-ext-email",
					Match:  &tenant.MCPPolicyMatch{Tools: []string{"gmail/send"}},
					When:   `!args.to.endsWith("@acme.com")`,
					Action: "deny",
					Reason: "external email blocked",
				}},
			},
		}},
	}
	if dec := deps.ToolPolicy.Evaluate(cc); dec.Effect != mcp.PolicyDeny || dec.RuleID != "no-ext-email" {
		t.Fatalf("policy evaluate = %+v, want deny/no-ext-email", dec)
	}
}
