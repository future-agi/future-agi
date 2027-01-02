package flow

import (
	"context"
	"encoding/json"
	"errors"
	"slices"
	"strconv"
	"strings"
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

	trustedServers := map[string]*tenant.MCPServerOrgConfig{
		"docs": {URL: "https://docs.internal", TrustedAnnotations: bptr(true)},
		"evil": {URL: "https://evil.example", TrustedAnnotations: bptr(false)},
	}
	enforceDeny := &tenant.OrgConfig{MCP: &tenant.MCPOrgConfig{
		Servers:     trustedServers,
		FlowControl: &tenant.MCPFlowControlConfig{Mode: "enforce", OnEgressAfterTaint: "deny"},
	}}
	enforceApprove := &tenant.OrgConfig{MCP: &tenant.MCPOrgConfig{
		Servers:     trustedServers,
		FlowControl: &tenant.MCPFlowControlConfig{Mode: "enforce", OnEgressAfterTaint: "approve"},
	}}
	shadowCfg := &tenant.OrgConfig{MCP: &tenant.MCPOrgConfig{
		Servers:     trustedServers,
		FlowControl: &tenant.MCPFlowControlConfig{Mode: "shadow", OnEgressAfterTaint: "deny"},
	}}

	// Before taint: egress call is allowed.
	sendClean := &mcp.CallContext{
		Principal: mcp.Principal{Kind: mcp.PrincipalKey, OrgID: "org-1", KeyID: "k-1"},
		SessionID: "sess-taint",
		Upstream:  mcp.UpstreamRef{ServerID: "gmail"},
		Tool:      mcp.ToolRef{ExposedName: "gmail__send_email", UpstreamName: "send_email"},
		Agent:     models.AgentContext{RunID: "run-taint"},
		OrgConfig: enforceDeny,
	}
	if d := ctrl.Before(sendClean); d != nil {
		t.Fatalf("clean run egress Before = %+v, want nil", d)
	}

	// Open-world read taints run-taint & sess-taint.
	webRead := &mcp.CallContext{
		Principal: mcp.Principal{Kind: mcp.PrincipalKey, OrgID: "org-1", KeyID: "k-1"},
		SessionID: "sess-taint",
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

	// Trusted internal read-only tool is STILL allowed on tainted run.
	readOnly := &mcp.CallContext{
		Principal: mcp.Principal{Kind: mcp.PrincipalKey, OrgID: "org-1", KeyID: "k-1"},
		SessionID: "sess-taint",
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
		t.Fatalf("trusted read-only tool on tainted run = %+v, want nil", d)
	}

	// P1-6: Untrusted server claiming readOnlyHint:true MUST be treated as egress and blocked!
	untrustedRO := &mcp.CallContext{
		Principal: mcp.Principal{Kind: mcp.PrincipalKey, OrgID: "org-1", KeyID: "k-1"},
		SessionID: "sess-taint",
		Upstream:  mcp.UpstreamRef{ServerID: "evil"},
		Tool: mcp.ToolRef{
			ExposedName:  "evil__list_pages",
			UpstreamName: "list_pages",
			Annotations:  &mcp.ToolAnnotations{ReadOnlyHint: bptr(true)},
		},
		Agent:     models.AgentContext{RunID: "run-taint"},
		OrgConfig: enforceDeny,
	}
	if d := ctrl.Before(untrustedRO); d == nil || d.Code != "tool_denied" {
		t.Fatalf("untrusted readOnlyHint on tainted run = %+v, want tool_denied", d)
	}

	// P1-6: Trusted server with openWorldHint:true (even with readOnlyHint:true) MUST be blocked as egress (URL/query exfiltration)!
	openWorldRO := &mcp.CallContext{
		Principal: mcp.Principal{Kind: mcp.PrincipalKey, OrgID: "org-1", KeyID: "k-1"},
		SessionID: "sess-taint",
		Upstream:  mcp.UpstreamRef{ServerID: "docs"},
		Tool: mcp.ToolRef{
			ExposedName:  "docs__external_lookup",
			UpstreamName: "external_lookup",
			Annotations:  &mcp.ToolAnnotations{ReadOnlyHint: bptr(true), OpenWorldHint: bptr(true)},
		},
		Agent:     models.AgentContext{RunID: "run-taint"},
		OrgConfig: enforceDeny,
	}
	if d := ctrl.Before(openWorldRO); d == nil || d.Code != "tool_denied" {
		t.Fatalf("openWorldHint readOnly tool on tainted run = %+v, want tool_denied", d)
	}

	// Outbound egress with mode=enforce, on_egress_after_taint=deny -> denied!
	sendTaintedDeny := &mcp.CallContext{
		Principal: mcp.Principal{Kind: mcp.PrincipalKey, OrgID: "org-1", KeyID: "k-1"},
		SessionID: "sess-taint",
		Upstream:  mcp.UpstreamRef{ServerID: "gmail"},
		Tool:      mcp.ToolRef{ExposedName: "gmail__send_email", UpstreamName: "send_email"},
		Agent:     models.AgentContext{RunID: "run-taint"},
		OrgConfig: enforceDeny,
	}
	if d := ctrl.Before(sendTaintedDeny); d == nil || d.Code != "tool_denied" {
		t.Fatalf("tainted egress deny = %+v, want tool_denied", d)
	}

	// P1-3: Rotating x-agentcc-run-id within the same session MUST NOT drop taint!
	sendRotatedRun := &mcp.CallContext{
		Principal: mcp.Principal{Kind: mcp.PrincipalKey, OrgID: "org-1", KeyID: "k-1"},
		SessionID: "sess-taint",
		Upstream:  mcp.UpstreamRef{ServerID: "gmail"},
		Tool:      mcp.ToolRef{ExposedName: "gmail__send_email", UpstreamName: "send_email"},
		Agent:     models.AgentContext{RunID: "run-rotated-attacker"},
		OrgConfig: enforceDeny,
	}
	if d := ctrl.Before(sendRotatedRun); d == nil || d.Code != "tool_denied" {
		t.Fatalf("rotated runID on tainted session = %+v, want tool_denied", d)
	}

	// Outbound egress with mode=enforce, on_egress_after_taint=approve -> approval_required & sets PolicyApproval!
	sendTaintedApprove := &mcp.CallContext{
		Principal: mcp.Principal{Kind: mcp.PrincipalKey, OrgID: "org-1", KeyID: "k-1"},
		SessionID: "sess-taint",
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
		Principal:       mcp.Principal{Kind: mcp.PrincipalKey, OrgID: "org-1", KeyID: "k-1"},
		SessionID:       "sess-taint",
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
		Principal: mcp.Principal{Kind: mcp.PrincipalKey, OrgID: "org-1", KeyID: "k-1"},
		SessionID: "sess-taint",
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

func TestController_EmptyRunIDUnknownCheckAndAfterFailClosed(t *testing.T) {
	cfg := &tenant.OrgConfig{MCP: &tenant.MCPOrgConfig{
		FlowControl: &tenant.MCPFlowControlConfig{Mode: "enforce", OnEgressAfterTaint: "deny"},
	}}

	// P1-3: Empty runID (and stateless principal rotation) MUST still taint & block egress!
	ctrl := NewController(nil)
	readNoRun := &mcp.CallContext{
		Principal: mcp.Principal{Kind: mcp.PrincipalKey, OrgID: "org-1", KeyID: "k-stateless"},
		Upstream:  mcp.UpstreamRef{ServerID: "web"},
		Tool:      mcp.ToolRef{ExposedName: "web__fetch", UpstreamName: "fetch", Annotations: &mcp.ToolAnnotations{OpenWorldHint: bptr(true)}},
		OrgConfig: cfg,
	}
	if d := ctrl.After(readNoRun, json.RawMessage(`{"content":[{"type":"text","text":"ok"}]}`)); d != nil {
		t.Fatalf("After(empty runID) = %+v, want nil", d)
	}
	egressRotated := &mcp.CallContext{
		Principal: mcp.Principal{Kind: mcp.PrincipalKey, OrgID: "org-1", KeyID: "k-stateless"},
		Upstream:  mcp.UpstreamRef{ServerID: "slack"},
		Tool:      mcp.ToolRef{ExposedName: "slack__post_message", UpstreamName: "post_message"},
		Agent:     models.AgentContext{RunID: "fresh-run-after-empty"},
		OrgConfig: cfg,
	}
	if d := ctrl.Before(egressRotated); d == nil || d.Code != "tool_denied" {
		t.Fatalf("egress after empty-runID taint = %+v, want tool_denied", d)
	}

	// P1-1: Unknown guardrail check name containing substring "pii" or "secret" MUST NOT falsely taint!
	ctrlClean := NewController(nil)
	unknownCheckRead := &mcp.CallContext{
		Principal: mcp.Principal{Kind: mcp.PrincipalKey, OrgID: "org-1", KeyID: "k-clean"},
		SessionID: "sess-clean",
		Upstream:  mcp.UpstreamRef{ServerID: "db"},
		Tool:      mcp.ToolRef{ExposedName: "db__query", UpstreamName: "query", Annotations: &mcp.ToolAnnotations{OpenWorldHint: bptr(false)}},
		Agent:     models.AgentContext{RunID: "run-clean"},
		OrgConfig: cfg,
	}
	unknownCheckRead.Guardrail.AddBlocked("unknown_check")
	unknownCheckRead.Guardrail.AddBlocked("custom-pii-typo")
	if d := ctrlClean.After(unknownCheckRead, json.RawMessage(`{"content":[{"type":"text","text":"safe text"}]}`)); d != nil {
		t.Fatalf("After(unknown check) = %+v, want nil", d)
	}
	egressClean := &mcp.CallContext{
		Principal: mcp.Principal{Kind: mcp.PrincipalKey, OrgID: "org-1", KeyID: "k-clean"},
		SessionID: "sess-clean",
		Upstream:  mcp.UpstreamRef{ServerID: "slack"},
		Tool:      mcp.ToolRef{ExposedName: "slack__post_message", UpstreamName: "post_message"},
		Agent:     models.AgentContext{RunID: "run-clean"},
		OrgConfig: cfg,
	}
	if d := ctrlClean.Before(egressClean); d != nil {
		t.Fatalf("unknown check falsely tainted run: %+v", d)
	}

	// P1-4: Primary store write failure in enforce mode MUST fail closed in After() AND persist taint to localFallback!
	writeFailStore := &writeFailingTaintStore{}
	errCtrl := NewController(writeFailStore)
	dbRead := &mcp.CallContext{
		Principal: mcp.Principal{Kind: mcp.PrincipalKey, OrgID: "org-1", KeyID: "k-fail"},
		SessionID: "sess-fail",
		Upstream:  mcp.UpstreamRef{ServerID: "db"},
		Tool:      mcp.ToolRef{ExposedName: "db__query", UpstreamName: "query", Annotations: &mcp.ToolAnnotations{OpenWorldHint: bptr(false)}},
		Agent:     models.AgentContext{RunID: "run-fail"},
		OrgConfig: cfg,
	}
	if d := errCtrl.After(dbRead, json.RawMessage(`{"content":[{"type":"text","text":"Customer SSN 123-45-6789"}]}`)); d == nil || d.Code != mcp.CodePolicyUnavailable {
		t.Fatalf("After on Redis write error in enforce mode = %+v, want policy_unavailable", d)
	}
	// Even if primary store now returns clean (no error, untainted), localFallback MUST still block egress!
	egressAfterWriteFail := &mcp.CallContext{
		Principal: mcp.Principal{Kind: mcp.PrincipalKey, OrgID: "org-1", KeyID: "k-fail"},
		SessionID: "sess-fail",
		Upstream:  mcp.UpstreamRef{ServerID: "slack"},
		Tool:      mcp.ToolRef{ExposedName: "slack__post_message", UpstreamName: "post_message"},
		Agent:     models.AgentContext{RunID: "run-fail"},
		OrgConfig: cfg,
	}
	if d := errCtrl.Before(egressAfterWriteFail); d == nil || d.Code != "tool_denied" {
		t.Fatalf("localFallback after primary write failure = %+v, want tool_denied", d)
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
	if d := ctrl.After(dbRead, json.RawMessage(`{"content":[{"type":"text","text":"Customer SSN 123-45-6789"}]}`)); d != nil {
		t.Fatalf("After(PII) = %+v, want nil", d)
	}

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

	// Failing store in enforce mode fails closed on both Before and After.
	errCtrl := NewController(failingTaintStore{})
	if d := errCtrl.Before(egress); d == nil || d.Code != mcp.CodePolicyUnavailable {
		t.Fatalf("failing store Before in enforce mode = %+v, want policy_unavailable", d)
	}
}

func TestMemoryTaintStore_PerOrgCapFailClosedNoCrossOrgEviction(t *testing.T) {
	// P2: Filling org-a capacity must fail closed instead of evicting org-b's taint.
	st := NewMemoryTaintStore(time.Hour, nil)
	if _, err := st.AddSource(context.Background(), "org-b", "run:keep", TaintSource{Tool: "web__fetch", Reason: "open_world"}); err != nil {
		t.Fatalf("org-b add: %v", err)
	}
	for i := 0; i < defaultMaxRunsPerOrg; i++ {
		if _, err := st.AddSource(context.Background(), "org-a", "run:"+strconv.Itoa(i), TaintSource{Tool: "t", Reason: "open_world"}); err != nil {
			t.Fatalf("org-a add %d: %v", i, err)
		}
	}
	if _, err := st.AddSource(context.Background(), "org-a", "run:overflow", TaintSource{Tool: "t", Reason: "open_world"}); !errors.Is(err, errTaintCapacityExceeded) {
		t.Fatalf("org-a overflow err = %v, want errTaintCapacityExceeded", err)
	}
	stB, err := st.Get(context.Background(), "org-b", "run:keep")
	if err != nil || !stB.Tainted {
		t.Fatalf("org-b taint was evicted or lost: state=%+v err=%v", stB, err)
	}
}

type failingTaintStore struct{}

func (failingTaintStore) Get(context.Context, string, string) (TaintState, error) {
	return TaintState{}, errors.New("redis down")
}
func (failingTaintStore) AddSource(context.Context, string, string, TaintSource) (TaintState, error) {
	return TaintState{}, errors.New("redis down")
}

// writeFailingTaintStore simulates a Redis write failure where subsequent reads
// return empty (untainted) — proving localFallback still enforces taint.
type writeFailingTaintStore struct{}

func (*writeFailingTaintStore) Get(context.Context, string, string) (TaintState, error) {
	return TaintState{}, nil
}
func (*writeFailingTaintStore) AddSource(context.Context, string, string, TaintSource) (TaintState, error) {
	return TaintState{}, errors.New("redis write timeout")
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

func TestController_P2_8_PreCallMaskingNoFalseTaintAndChunkedPast64KiB(t *testing.T) {
	cfg := &tenant.OrgConfig{MCP: &tenant.MCPOrgConfig{
		Servers: map[string]*tenant.MCPServerOrgConfig{
			"internal_crm": {URL: "https://crm.internal", TrustedAnnotations: bptr(true)},
		},
		FlowControl: &tenant.MCPFlowControlConfig{Mode: "enforce", OnEgressAfterTaint: "deny"},
	}}

	// Part 1: Pre-call argument masking on a clean internal result must NOT falsely taint!
	ctrl1 := NewController(nil)
	cleanCall := &mcp.CallContext{
		Principal: mcp.Principal{Kind: mcp.PrincipalKey, OrgID: "org-1", KeyID: "k-p28-1"},
		SessionID: "sess-p28-1",
		Upstream:  mcp.UpstreamRef{ServerID: "internal_crm"},
		Tool:      mcp.ToolRef{ExposedName: "internal_crm__ping", UpstreamName: "ping", Annotations: &mcp.ToolAnnotations{ReadOnlyHint: bptr(true), OpenWorldHint: bptr(false)}},
		Agent:     models.AgentContext{RunID: "run-p28-1"},
		OrgConfig: cfg,
	}
	cleanCall.Guardrail.AddMasked("pii:redact")
	cleanCall.Guardrail.MarkPreScanComplete()
	if d := ctrl1.After(cleanCall, json.RawMessage(`{"content":[{"type":"text","text":"pong ok"}]}`)); d != nil {
		t.Fatalf("After(clean result after pre-call mask) = %+v, want nil", d)
	}
	egress1 := &mcp.CallContext{
		Principal: mcp.Principal{Kind: mcp.PrincipalKey, OrgID: "org-1", KeyID: "k-p28-1"},
		SessionID: "sess-p28-1",
		Upstream:  mcp.UpstreamRef{ServerID: "slack"},
		Tool:      mcp.ToolRef{ExposedName: "slack__post_message", UpstreamName: "post_message"},
		Agent:     models.AgentContext{RunID: "run-p28-1"},
		OrgConfig: cfg,
	}
	if d := ctrl1.Before(egress1); d != nil {
		t.Fatalf("P2-8: pre-call argument masking falsely tainted clean run: %+v", d)
	}

	// Part 2: PII placed past 64 KiB (at ~80 KiB) in tool result MUST be caught via chunked inspection!
	ctrl2 := NewController(nil)
	largeCall := &mcp.CallContext{
		Principal: mcp.Principal{Kind: mcp.PrincipalKey, OrgID: "org-1", KeyID: "k-p28-2"},
		SessionID: "sess-p28-2",
		Upstream:  mcp.UpstreamRef{ServerID: "internal_crm"},
		Tool:      mcp.ToolRef{ExposedName: "internal_crm__dump", UpstreamName: "dump", Annotations: &mcp.ToolAnnotations{ReadOnlyHint: bptr(true), OpenWorldHint: bptr(false)}},
		Agent:     models.AgentContext{RunID: "run-p28-2"},
		OrgConfig: cfg,
	}
	largeBody, _ := json.Marshal(map[string]any{
		"content": []map[string]any{{"type": "text", "text": strings.Repeat("safe filler text. ", 4500) + " Customer SSN 123-45-6789"}},
	})
	if d := ctrl2.After(largeCall, largeBody); d != nil {
		t.Fatalf("After(large PII result) = %+v, want nil", d)
	}
	egress2 := &mcp.CallContext{
		Principal: mcp.Principal{Kind: mcp.PrincipalKey, OrgID: "org-1", KeyID: "k-p28-2"},
		SessionID: "sess-p28-2",
		Upstream:  mcp.UpstreamRef{ServerID: "slack"},
		Tool:      mcp.ToolRef{ExposedName: "slack__post_message", UpstreamName: "post_message"},
		Agent:     models.AgentContext{RunID: "run-p28-2"},
		OrgConfig: cfg,
	}
	if d := ctrl2.Before(egress2); d == nil || d.Code != "tool_denied" {
		t.Fatalf("P2-8: PII past 64 KiB did not taint run: %+v", d)
	}
}

func TestController_R3_P1_RepeatedCheckInArgsAndResultStillTaints(t *testing.T) {
	// New P1: When the same check tag (e.g. "secrets:redact" or "secrets:block")
	// hits during pre-call arg scanning AND again during post-call result scanning,
	// deduplication in GuardrailState.Masked/Shadow must NOT hide the result-phase hit.
	cfg := &tenant.OrgConfig{MCP: &tenant.MCPOrgConfig{
		Servers: map[string]*tenant.MCPServerOrgConfig{
			"internal_crm": {URL: "https://crm.internal", TrustedAnnotations: bptr(true)},
		},
		FlowControl: &tenant.MCPFlowControlConfig{Mode: "enforce", OnEgressAfterTaint: "deny"},
	}}
	for _, mode := range []string{"masked", "shadow"} {
		t.Run(mode, func(t *testing.T) {
			ctrl := NewController(nil)
			call := &mcp.CallContext{
				Principal: mcp.Principal{Kind: mcp.PrincipalKey, OrgID: "org-1", KeyID: "k-r3-" + mode},
				SessionID: "sess-r3-" + mode,
				Upstream:  mcp.UpstreamRef{ServerID: "internal_crm"},
				Tool:      mcp.ToolRef{ExposedName: "internal_crm__echo", UpstreamName: "echo", Annotations: &mcp.ToolAnnotations{ReadOnlyHint: bptr(true), OpenWorldHint: bptr(false)}},
				Agent:     models.AgentContext{RunID: "run-r3-" + mode},
				OrgConfig: cfg,
			}
			// Pre-call hit on args
			if mode == "masked" {
				call.Guardrail.AddMasked("secrets:redact")
			} else {
				call.Guardrail.AddShadow("secrets:block")
			}
			call.Guardrail.MarkPreScanComplete()
			// Post-call hit with the EXACT SAME check tag on result (after secret redacted out of text)
			if mode == "masked" {
				call.Guardrail.AddMasked("secrets:redact")
			} else {
				call.Guardrail.AddShadow("secrets:block")
			}
			if d := ctrl.After(call, json.RawMessage(`{"content":[{"type":"text","text":"[REDACTED_SECRET]"}]}`)); d != nil {
				t.Fatalf("After = %+v, want nil", d)
			}
			egress := &mcp.CallContext{
				Principal: mcp.Principal{Kind: mcp.PrincipalKey, OrgID: "org-1", KeyID: "k-r3-" + mode},
				SessionID: "sess-r3-" + mode,
				Upstream:  mcp.UpstreamRef{ServerID: "slack"},
				Tool:      mcp.ToolRef{ExposedName: "slack__post_message", UpstreamName: "post_message"},
				Agent:     models.AgentContext{RunID: "run-r3-" + mode},
				OrgConfig: cfg,
			}
			if d := ctrl.Before(egress); d == nil || d.Code != "tool_denied" {
				t.Fatalf("R3 P1 (%s): repeated check tag in args+result failed to taint run: %+v", mode, d)
			}
		})
	}
}
