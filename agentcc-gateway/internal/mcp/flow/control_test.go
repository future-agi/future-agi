package flow

import (
	"context"
	"encoding/json"
	"errors"
	"slices"
	"sync"
	"testing"
	"time"

	"github.com/alicebob/miniredis/v2"
	"github.com/futureagi/agentcc-gateway/internal/mcp"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/redisstate"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

func bptr(b bool) *bool { return &b }

func TestController_ZeroConfigAndOff(t *testing.T) {
	ctrl := NewController(nil)
	cc := &mcp.CallContext{
		Principal: mcp.Principal{OrgID: "org-1"},
		Tool:      mcp.ToolRef{ExposedName: "gmail__send_email", UpstreamName: "send_email"},
		Agent:     models.AgentContext{RunID: "run-1"},
		OrgConfig: &tenant.OrgConfig{MCP: &tenant.MCPOrgConfig{Enabled: true}},
	}
	if d := ctrl.Before(cc); d != nil {
		t.Fatalf("zero-config Before = %+v, want nil", d)
	}
	if d := ctrl.After(cc, json.RawMessage(`{"content":[{"type":"text","text":"123-45-6789"}]}`)); d != nil {
		t.Fatalf("zero-config After = %+v, want nil", d)
	}

	ccOff := &mcp.CallContext{
		Principal: mcp.Principal{OrgID: "org-1"},
		Tool:      mcp.ToolRef{ExposedName: "gmail__send_email", UpstreamName: "send_email"},
		Agent:     models.AgentContext{RunID: "run-1"},
		OrgConfig: &tenant.OrgConfig{MCP: &tenant.MCPOrgConfig{
			FlowControl: &tenant.MCPFlowControlConfig{Mode: "off"},
		}},
	}
	if d := ctrl.Before(ccOff); d != nil {
		t.Fatalf("off mode Before = %+v, want nil", d)
	}
}

func TestController_OpenWorldTaintAndEgressEnforcement(t *testing.T) {
	mr := miniredis.RunT(t)
	rc, err := redisstate.NewClient(redisstate.Config{Address: mr.Addr()})
	if err != nil {
		t.Fatalf("redisstate.NewClient: %v", err)
	}
	t.Cleanup(func() { _ = rc.Close() })

	ctrl := NewController(NewRedisTaintStore(rc, "test:", time.Hour))

	enforceDeny := &tenant.OrgConfig{MCP: &tenant.MCPOrgConfig{
		FlowControl: &tenant.MCPFlowControlConfig{Mode: "enforce", OnEgressAfterTaint: "deny"},
	}}
	enforceApprove := &tenant.OrgConfig{MCP: &tenant.MCPOrgConfig{
		FlowControl: &tenant.MCPFlowControlConfig{Mode: "enforce", OnEgressAfterTaint: "approve"},
	}}
	shadowCfg := &tenant.OrgConfig{MCP: &tenant.MCPOrgConfig{
		FlowControl: &tenant.MCPFlowControlConfig{Mode: "shadow", OnEgressAfterTaint: "deny"},
	}}

	// Before taint: egress call is allowed.
	sendClean := &mcp.CallContext{
		Principal: mcp.Principal{OrgID: "org-1"},
		Upstream:  mcp.UpstreamRef{ServerID: "gmail"},
		Tool:      mcp.ToolRef{ExposedName: "gmail__send_email", UpstreamName: "send_email"},
		Agent:     models.AgentContext{RunID: "run-taint"},
		OrgConfig: enforceDeny,
	}
	if d := ctrl.Before(sendClean); d != nil {
		t.Fatalf("clean run egress Before = %+v, want nil", d)
	}

	// Open-world read taints run-taint.
	webRead := &mcp.CallContext{
		Principal: mcp.Principal{OrgID: "org-1"},
		Upstream:  mcp.UpstreamRef{ServerID: "web"},
		Tool: mcp.ToolRef{
			ExposedName:  "web__get_page",
			UpstreamName: "get_page",
			Annotations:  &mcp.ToolAnnotations{ReadOnlyHint: bptr(true), OpenWorldHint: bptr(true)},
		},
		Agent:     models.AgentContext{RunID: "run-taint"},
		OrgConfig: enforceDeny,
	}
	if d := ctrl.After(webRead, json.RawMessage(`{"content":[{"type":"text","text":"hello world"}]}`)); d != nil {
		t.Fatalf("After = %+v, want nil", d)
	}

	// Read-only internal tool is STILL allowed on tainted run.
	readOnly := &mcp.CallContext{
		Principal: mcp.Principal{OrgID: "org-1"},
		Upstream:  mcp.UpstreamRef{ServerID: "docs"},
		Tool: mcp.ToolRef{
			ExposedName:  "docs__list_pages",
			UpstreamName: "list_pages",
			Annotations:  &mcp.ToolAnnotations{ReadOnlyHint: bptr(true)},
		},
		Agent:     models.AgentContext{RunID: "run-taint"},
		OrgConfig: enforceDeny,
	}
	if d := ctrl.Before(readOnly); d != nil {
		t.Fatalf("read-only tool on tainted run = %+v, want nil", d)
	}

	// Outbound egress with mode=enforce, on_egress_after_taint=deny -> denied!
	sendTaintedDeny := &mcp.CallContext{
		Principal: mcp.Principal{OrgID: "org-1"},
		Upstream:  mcp.UpstreamRef{ServerID: "gmail"},
		Tool:      mcp.ToolRef{ExposedName: "gmail__send_email", UpstreamName: "send_email"},
		Agent:     models.AgentContext{RunID: "run-taint"},
		OrgConfig: enforceDeny,
	}
	if d := ctrl.Before(sendTaintedDeny); d == nil || d.Code != "tool_denied" {
		t.Fatalf("tainted egress deny = %+v, want tool_denied", d)
	}

	// Outbound egress with mode=enforce, on_egress_after_taint=approve -> approval_required & sets PolicyApproval!
	sendTaintedApprove := &mcp.CallContext{
		Principal: mcp.Principal{OrgID: "org-1"},
		Upstream:  mcp.UpstreamRef{ServerID: "gmail"},
		Tool:      mcp.ToolRef{ExposedName: "gmail__send_email", UpstreamName: "send_email"},
		Agent:     models.AgentContext{RunID: "run-taint"},
		OrgConfig: enforceApprove,
	}
	if d := ctrl.Before(sendTaintedApprove); d == nil || d.Code != "approval_required" || sendTaintedApprove.PolicyApproval == "" {
		t.Fatalf("tainted egress approve = %+v (PolicyApproval=%q), want approval_required", d, sendTaintedApprove.PolicyApproval)
	}

	// Once ApprovalGranted=true, egress is permitted.
	sendApproved := &mcp.CallContext{
		Principal:       mcp.Principal{OrgID: "org-1"},
		Upstream:        mcp.UpstreamRef{ServerID: "gmail"},
		Tool:            mcp.ToolRef{ExposedName: "gmail__send_email", UpstreamName: "send_email"},
		Agent:           models.AgentContext{RunID: "run-taint"},
		OrgConfig:       enforceApprove,
		ApprovalGranted: true,
	}
	if d := ctrl.Before(sendApproved); d != nil {
		t.Fatalf("approved tainted egress = %+v, want nil", d)
	}

	// Shadow mode allows and records shadow guardrail state.
	sendShadow := &mcp.CallContext{
		Principal: mcp.Principal{OrgID: "org-1"},
		Upstream:  mcp.UpstreamRef{ServerID: "gmail"},
		Tool:      mcp.ToolRef{ExposedName: "gmail__send_email", UpstreamName: "send_email"},
		Agent:     models.AgentContext{RunID: "run-taint"},
		OrgConfig: shadowCfg,
	}
	if d := ctrl.Before(sendShadow); d != nil {
		t.Fatalf("shadow mode blocked: %+v", d)
	}
	if !slices.Contains(sendShadow.Guardrail.Shadow, "flow_control") {
		t.Fatalf("shadow mode missing flow_control in Guardrail.Shadow: %v", sendShadow.Guardrail.Shadow)
	}
}

func TestController_PIITaintAndFailClosedOnStoreError(t *testing.T) {
	ctrl := NewController(nil)
	cfg := &tenant.OrgConfig{MCP: &tenant.MCPOrgConfig{
		FlowControl: &tenant.MCPFlowControlConfig{Mode: "enforce", OnEgressAfterTaint: "deny"},
	}}
	// Internal DB read returning PII taints the run even without OpenWorldHint.
	dbRead := &mcp.CallContext{
		Principal: mcp.Principal{OrgID: "org-1"},
		Upstream:  mcp.UpstreamRef{ServerID: "db"},
		Tool:      mcp.ToolRef{ExposedName: "db__query", UpstreamName: "query", Annotations: &mcp.ToolAnnotations{ReadOnlyHint: bptr(true), OpenWorldHint: bptr(false)}},
		Agent:     models.AgentContext{RunID: "run-pii"},
		OrgConfig: cfg,
	}
	_ = ctrl.After(dbRead, json.RawMessage(`{"content":[{"type":"text","text":"Customer SSN 123-45-6789"}]}`))

	egress := &mcp.CallContext{
		Principal: mcp.Principal{OrgID: "org-1"},
		Upstream:  mcp.UpstreamRef{ServerID: "slack"},
		Tool:      mcp.ToolRef{ExposedName: "slack__post_message", UpstreamName: "post_message"},
		Agent:     models.AgentContext{RunID: "run-pii"},
		OrgConfig: cfg,
	}
	if d := ctrl.Before(egress); d == nil || d.Code != "tool_denied" {
		t.Fatalf("egress after PII read = %+v, want tool_denied", d)
	}

	// Failing store in enforce mode fails closed.
	errCtrl := NewController(failingTaintStore{})
	if d := errCtrl.Before(egress); d == nil || d.Code != mcp.CodePolicyUnavailable {
		t.Fatalf("failing store in enforce mode = %+v, want policy_unavailable", d)
	}
}

type failingTaintStore struct{}

func (failingTaintStore) Get(context.Context, string, string) (TaintState, error) {
	return TaintState{}, errors.New("redis down")
}
func (failingTaintStore) AddSource(context.Context, string, string, TaintSource) (TaintState, error) {
	return TaintState{}, errors.New("redis down")
}

func TestController_ConcurrentRace(t *testing.T) {
	ctrl := NewController(nil)
	cfg := &tenant.OrgConfig{MCP: &tenant.MCPOrgConfig{
		FlowControl: &tenant.MCPFlowControlConfig{Mode: "enforce", OnEgressAfterTaint: "deny"},
	}}
	var wg sync.WaitGroup
	for i := 0; i < 16; i++ {
		wg.Add(1)
		go func() {
			defer wg.Done()
			cc := &mcp.CallContext{
				Principal: mcp.Principal{OrgID: "org-race"},
				Upstream:  mcp.UpstreamRef{ServerID: "web"},
				Tool:      mcp.ToolRef{ExposedName: "web__fetch", UpstreamName: "fetch", Annotations: &mcp.ToolAnnotations{OpenWorldHint: bptr(true)}},
				Agent:     models.AgentContext{RunID: "run-race"},
				OrgConfig: cfg,
			}
			_ = ctrl.After(cc, json.RawMessage(`{"content":[{"type":"text","text":"data"}]}`))
			_ = ctrl.Before(cc)
		}()
	}
	wg.Wait()
}
