package main

import (
	"encoding/json"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/mcp"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

func TestInitMCPFlow(t *testing.T) {
	deps := &mcp.Deps{}
	cfg := &config.Config{MCP: config.MCPConfig{Enabled: true}}
	if err := initMCPFlow(&wiringDeps{cfg: cfg}, deps); err != nil {
		t.Fatalf("initMCPFlow: %v", err)
	}
	if deps.FlowControl == nil {
		t.Fatal("initMCPFlow did not install Deps.FlowControl")
	}

	orgCfg := &tenant.OrgConfig{MCP: &tenant.MCPOrgConfig{
		FlowControl: &tenant.MCPFlowControlConfig{Mode: "enforce", OnEgressAfterTaint: "deny"},
	}}
	readCC := &mcp.CallContext{
		Principal: mcp.Principal{OrgID: "org-1"},
		Upstream:  mcp.UpstreamRef{ServerID: "web"},
		Tool:      mcp.ToolRef{ExposedName: "web__fetch", UpstreamName: "fetch", Annotations: &mcp.ToolAnnotations{OpenWorldHint: boolPtr(true)}},
		Agent:     models.AgentContext{RunID: "run-flow-1"},
		OrgConfig: orgCfg,
	}
	if d := deps.FlowControl.After(readCC, json.RawMessage(`{"content":[{"type":"text","text":"external page"}]}`)); d != nil {
		t.Fatalf("FlowControl.After = %+v, want nil", d)
	}

	sendCC := &mcp.CallContext{
		Principal: mcp.Principal{OrgID: "org-1"},
		Upstream:  mcp.UpstreamRef{ServerID: "gmail"},
		Tool:      mcp.ToolRef{ExposedName: "gmail__send_email", UpstreamName: "send_email"},
		Agent:     models.AgentContext{RunID: "run-flow-1"},
		OrgConfig: orgCfg,
	}
	if d := deps.FlowControl.Before(sendCC); d == nil || d.Code != "tool_denied" {
		t.Fatalf("FlowControl.Before after taint = %+v, want tool_denied", d)
	}
}
