package policy

import (
	"context"
	"encoding/json"
	"errors"
	"slices"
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

func TestCompileAndEvalExpr(t *testing.T) {
	ctx := EvalContext{
		Args: map[string]any{
			"to":         "external@competitor.com",
			"amount":     json.Number("2500"),
			"tags":       []any{"finance", "urgent"},
			"nested":     map[string]any{"url": "https://api.acme.com/v1/export"},
			"recipients": []any{"alice@acme.com", "bob@outside.org"},
		},
		Tool:   "gmail__send_email",
		Server: "gmail",
		Env:    "prod",
	}

	cases := []struct {
		expr string
		want bool
	}{
		{`!args.to.endsWith("@acme.com")`, true},
		{`args.to.endsWith("@competitor.com") && env == "prod"`, true},
		{`args.amount > 1000 && args.amount <= 5000`, true},
		{`args.amount < 100`, false},
		{`"urgent" in args.tags`, true},
		{`args.tags.includes("finance") && len(args.tags) == 2`, true},
		{`args.nested.url.startsWith("https://api.acme.com/")`, true},
		{`args.recipients[1].endsWith("@outside.org")`, true},
		{`args.to matches "*@competitor.*"`, true},
		{`args.missing == null`, true},
		{`args.to.toLowerCase().contains("competitor")`, true},
	}
	for _, tc := range cases {
		compiled, err := CompileExpr(tc.expr)
		if err != nil {
			t.Fatalf("CompileExpr(%q) error: %v", tc.expr, err)
		}
		got, err := compiled.Eval(ctx)
		if err != nil {
			t.Fatalf("Eval(%q) error: %v", tc.expr, err)
		}
		if got != tc.want {
			t.Errorf("Eval(%q) = %v, want %v", tc.expr, got, tc.want)
		}
	}

	// ReDoS / complexity bounds: deeply nested parens or huge expressions rejected.
	if _, err := CompileExpr(strings.Repeat("(", 64) + "true" + strings.Repeat(")", 64)); err == nil {
		t.Fatal("expected complexity error for deeply nested expression")
	}
	if _, err := CompileExpr(strings.Repeat("a", maxExprLen+1)); err == nil {
		t.Fatal("expected length error for oversized expression")
	}
	// Linear-time glob matching under adversarial stars completes instantly.
	if MatchGlob(strings.Repeat("*a", 40)+"b", strings.Repeat("a", 200)) {
		t.Fatal("adversarial glob should not match")
	}
}

func TestEvaluator_RulesShadowWhenAndDefaultTier(t *testing.T) {
	eval := NewEvaluator(nil)

	orgCfg := &tenant.OrgConfig{
		MCP: &tenant.MCPOrgConfig{
			Policy: &tenant.MCPPolicyConfig{
				Rules: []*tenant.MCPPolicyRule{
					{
						ID:     "shadow-audit-external",
						Match:  &tenant.MCPPolicyMatch{Tools: []string{"gmail/*"}},
						When:   `!args.to.endsWith("@acme.com")`,
						Action: "deny",
						Reason: "audit external recipients",
						Shadow: bptr(true),
					},
					{
						ID:     "deny-external-send",
						Match:  &tenant.MCPPolicyMatch{Tools: []string{"gmail/send_*"}, Env: []string{"prod"}},
						When:   `!args.to.endsWith("@acme.com")`,
						Action: "deny",
						Reason: "cannot email external recipients in prod",
					},
					{
						ID:     "approve-high-transfer",
						Match:  &tenant.MCPPolicyMatch{Tools: []string{"stripe/*"}},
						When:   `args.amount >= 500`,
						Action: "approve",
						Reason: "large transfer requires approval",
					},
					{
						ID:     "allow-internal-email",
						Match:  &tenant.MCPPolicyMatch{Tools: []string{"gmail/send_*"}},
						When:   `args.to.endsWith("@acme.com")`,
						Action: "allow",
						Reason: "internal email allowed",
					},
				},
				DefaultTier: &tenant.MCPPolicyDefaultTier{
					ReadOnly:        "allow",
					Undeclared:      "approve",
					Destructive:     "approve",
					DestructiveProd: "deny",
				},
			},
		},
	}

	// 1. Shadow rule records without blocking, then real deny rule denies in prod.
	cc1 := &mcp.CallContext{
		Principal: mcp.Principal{OrgID: "org-1"},
		Upstream:  mcp.UpstreamRef{ServerID: "gmail"},
		Tool:      mcp.ToolRef{ExposedName: "gmail__send_email", UpstreamName: "send_email"},
		Agent:     models.AgentContext{Env: "prod"},
		Args:      json.RawMessage(`{"to":"bob@outside.example"}`),
		OrgConfig: orgCfg,
	}
	dec := eval.Evaluate(cc1)
	if dec.Effect != mcp.PolicyDeny || dec.RuleID != "deny-external-send" {
		t.Fatalf("cc1 decision = %+v, want deny/deny-external-send", dec)
	}
	if !slices.Contains(cc1.Guardrail.Shadow, "policy:shadow-audit-external") {
		t.Fatalf("expected shadow match recorded, got %v", cc1.Guardrail.Shadow)
	}

	// 2. Internal email passes allow rule.
	cc2 := &mcp.CallContext{
		Principal: mcp.Principal{OrgID: "org-1"},
		Upstream:  mcp.UpstreamRef{ServerID: "gmail"},
		Tool:      mcp.ToolRef{ExposedName: "gmail__send_email", UpstreamName: "send_email"},
		Agent:     models.AgentContext{Env: "prod"},
		Args:      json.RawMessage(`{"to":"alice@acme.com"}`),
		OrgConfig: orgCfg,
	}
	if dec := eval.Evaluate(cc2); dec.Effect != mcp.PolicyAllow || dec.RuleID != "allow-internal-email" {
		t.Fatalf("cc2 decision = %+v, want allow/allow-internal-email", dec)
	}

	// 3. Large Stripe transfer triggers approve.
	cc3 := &mcp.CallContext{
		Principal: mcp.Principal{OrgID: "org-1"},
		Upstream:  mcp.UpstreamRef{ServerID: "stripe"},
		Tool:      mcp.ToolRef{ExposedName: "stripe__transfer", UpstreamName: "transfer"},
		Args:      json.RawMessage(`{"amount":1000}`),
		OrgConfig: orgCfg,
	}
	if dec := eval.Evaluate(cc3); dec.Effect != mcp.PolicyApprove || dec.RuleID != "approve-high-transfer" {
		t.Fatalf("cc3 decision = %+v, want approve/approve-high-transfer", dec)
	}

	// 4. Default tier mapping: readOnly -> allow, undeclared -> approve, destructive -> approve, destructive in prod -> deny.
	readOnlyCC := &mcp.CallContext{
		Principal: mcp.Principal{OrgID: "org-1"},
		Upstream:  mcp.UpstreamRef{ServerID: "docs"},
		Tool:      mcp.ToolRef{ExposedName: "docs__get", UpstreamName: "get", Annotations: &mcp.ToolAnnotations{ReadOnlyHint: bptr(true)}},
		OrgConfig: orgCfg,
	}
	if dec := eval.Evaluate(readOnlyCC); dec.Effect != mcp.PolicyAllow {
		t.Fatalf("readOnly default tier = %+v, want allow", dec)
	}
	undeclaredCC := &mcp.CallContext{
		Principal: mcp.Principal{OrgID: "org-1"},
		Upstream:  mcp.UpstreamRef{ServerID: "docs"},
		Tool:      mcp.ToolRef{ExposedName: "docs__mutate", UpstreamName: "mutate"},
		OrgConfig: orgCfg,
	}
	if dec := eval.Evaluate(undeclaredCC); dec.Effect != mcp.PolicyApprove {
		t.Fatalf("undeclared default tier = %+v, want approve", dec)
	}
	destructiveDevCC := &mcp.CallContext{
		Principal: mcp.Principal{OrgID: "org-1"},
		Upstream:  mcp.UpstreamRef{ServerID: "db"},
		Tool:      mcp.ToolRef{ExposedName: "db__drop", UpstreamName: "drop", Annotations: &mcp.ToolAnnotations{DestructiveHint: bptr(true)}},
		Agent:     models.AgentContext{Env: "dev"},
		OrgConfig: orgCfg,
	}
	if dec := eval.Evaluate(destructiveDevCC); dec.Effect != mcp.PolicyApprove {
		t.Fatalf("destructive dev default tier = %+v, want approve", dec)
	}
	destructiveProdCC := &mcp.CallContext{
		Principal: mcp.Principal{OrgID: "org-1"},
		Upstream:  mcp.UpstreamRef{ServerID: "db"},
		Tool:      mcp.ToolRef{ExposedName: "db__drop", UpstreamName: "drop", Annotations: &mcp.ToolAnnotations{DestructiveHint: bptr(true)}},
		Agent:     models.AgentContext{Env: "prod"},
		OrgConfig: orgCfg,
	}
	if dec := eval.Evaluate(destructiveProdCC); dec.Effect != mcp.PolicyDeny {
		t.Fatalf("destructive prod default tier = %+v, want deny", dec)
	}
}

func TestEvaluator_CombosRedisAndMemoryAndFailClosed(t *testing.T) {
	mr := miniredis.RunT(t)
	rc, err := redisstate.NewClient(redisstate.Config{Address: mr.Addr()})
	if err != nil {
		t.Fatalf("redisstate.Connect: %v", err)
	}
	t.Cleanup(func() { _ = rc.Close() })

	eval := NewEvaluator(NewRedisRunHistoryStore(rc, "test:", time.Hour))
	orgCfg := &tenant.OrgConfig{
		MCP: &tenant.MCPOrgConfig{
			Policy: &tenant.MCPPolicyConfig{
				Combos: []*tenant.MCPPolicyCombo{
					{
						ID:       "exfil-email-to-export",
						Sequence: []string{"gmail/fetch_*", "hubspot/export_*"},
						Within:   "run",
						Action:   "deny",
					},
				},
			},
		},
	}

	// Exporting alone in a clean run is allowed.
	cleanExport := &mcp.CallContext{
		Principal: mcp.Principal{OrgID: "org-1"},
		Upstream:  mcp.UpstreamRef{ServerID: "hubspot"},
		Tool:      mcp.ToolRef{ExposedName: "hubspot__export_contacts", UpstreamName: "export_contacts"},
		Agent:     models.AgentContext{RunID: "run-clean"},
		OrgConfig: orgCfg,
	}
	if dec := eval.Evaluate(cleanExport); dec.Effect != mcp.PolicyAllow {
		t.Fatalf("cleanExport = %+v, want allow", dec)
	}

	// Fetching emails then exporting in the same run triggers combo deny!
	fetch := &mcp.CallContext{
		Principal: mcp.Principal{OrgID: "org-1"},
		Upstream:  mcp.UpstreamRef{ServerID: "gmail"},
		Tool:      mcp.ToolRef{ExposedName: "gmail__fetch_emails", UpstreamName: "fetch_emails"},
		Agent:     models.AgentContext{RunID: "run-1"},
		OrgConfig: orgCfg,
	}
	if dec := eval.Evaluate(fetch); dec.Effect != mcp.PolicyAllow {
		t.Fatalf("fetch = %+v, want allow", dec)
	}
	exfil := &mcp.CallContext{
		Principal: mcp.Principal{OrgID: "org-1"},
		Upstream:  mcp.UpstreamRef{ServerID: "hubspot"},
		Tool:      mcp.ToolRef{ExposedName: "hubspot__export_contacts", UpstreamName: "export_contacts"},
		Agent:     models.AgentContext{RunID: "run-1"},
		OrgConfig: orgCfg,
	}
	if dec := eval.Evaluate(exfil); dec.Effect != mcp.PolicyDeny || dec.RuleID != "exfil-email-to-export" {
		t.Fatalf("exfil combo = %+v, want deny/exfil-email-to-export", dec)
	}

	// Fail closed when history store errors on a combo sink.
	errEval := NewEvaluator(failingHistoryStore{})
	if dec := errEval.Evaluate(exfil); dec.Effect != mcp.PolicyDeny {
		t.Fatalf("store error on combo sink = %+v, want fail-closed deny", dec)
	}
}

type failingHistoryStore struct{}

func (failingHistoryStore) Seen(context.Context, string, string) ([]string, error) {
	return nil, errors.New("redis down")
}
func (failingHistoryStore) Record(context.Context, string, string, []string) error {
	return errors.New("redis down")
}

func TestEvaluator_ConcurrentRace(t *testing.T) {
	eval := NewEvaluator(nil)
	orgCfg := &tenant.OrgConfig{
		MCP: &tenant.MCPOrgConfig{
			Policy: &tenant.MCPPolicyConfig{
				Rules: []*tenant.MCPPolicyRule{
					{
						ID:     "r1",
						Match:  &tenant.MCPPolicyMatch{Tools: []string{"gmail/*"}},
						When:   `!args.to.endsWith("@acme.com")`,
						Action: "approve",
						Reason: "external",
					},
				},
				Combos: []*tenant.MCPPolicyCombo{
					{ID: "c1", Sequence: []string{"gmail/read", "gmail/send"}, Within: "run", Action: "deny"},
				},
			},
		},
	}
	var wg sync.WaitGroup
	for i := 0; i < 16; i++ {
		wg.Add(1)
		go func() {
			defer wg.Done()
			cc := &mcp.CallContext{
				Principal: mcp.Principal{OrgID: "org-race"},
				Upstream:  mcp.UpstreamRef{ServerID: "gmail"},
				Tool:      mcp.ToolRef{ExposedName: "gmail__send", UpstreamName: "send"},
				Agent:     models.AgentContext{RunID: "run-race"},
				Args:      json.RawMessage(`{"to":"x@ext.com"}`),
				OrgConfig: orgCfg,
			}
			_ = eval.Evaluate(cc)
		}()
	}
	wg.Wait()
}
